"""
City of Oceanside - Boards, Commissions & Committees
https://www.ci.oceanside.ca.us/government/about-us/city-calendar

The city calendar is a monthly grid that mixes public meetings with community
events. We fetch meeting types listed in MEETING_PATTERNS, and follow each meeting
to its detail page for the time range and location.
The calendar sometimes lists the same meeting more than once under different event IDs,
so only the latest posting for each body and start time is kept (see _dedupe_details).

The city site sits behind Akamai bot protection, so its pages are fetched with
curl_cffi (browser TLS impersonation). Detail pages also serve Akamai's
interstitial challenge, which we solve once per session (see _solve_challenge).

City Council agendas, minutes and videos come from Legistar
(https://oceanside.legistar.com/Calendar.aspx). Legistar is scraped first with
the core LegistarSpider flow; the city calendar is fetched once it finishes,
so each meeting can be matched to its Legistar links when it's built.
The calendar request is yielded from the callback that finishes the last
Legistar/records request (see _source_done), not from a spider_idle handler:
the diff pipeline also runs on spider_idle and would mark every upcoming
calendar meeting as cancelled before the calendar was scraped.

Police and Fire Commission,Citizen Investment Oversight Committee, Utilities Commission,
and UC Water/Sewer agendas and minutes come from the city records archive
(https://records.ci.oceanside.ca.us/gov/council/agenda.asp). They're fetched
alongside Legistar and matched to meetings by date (see ARCHIVE_RECORDS_SOURCES).
"""

import re
import time
from collections import defaultdict
from datetime import datetime
from datetime import time as dt_time
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import (
    CITY_COUNCIL,
    COMMISSION,
    COMMITTEE,
    NOT_CLASSIFIED,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import LegistarSpider
from curl_cffi import requests as curl_requests
from dateutil.relativedelta import relativedelta
from parsel import Selector


class SandieOceansideSpider(LegistarSpider):
    name = "sandie_oceanside"
    agency = "City of Oceanside- Boards, Commissions & Committees"
    timezone = "America/Los_Angeles"
    base_url = "https://www.ci.oceanside.ca.us"
    calendar_url = (
        base_url + "/government/about-us/city-calendar/-curm-{month}/-cury-{year}"
    )
    start_urls = ["https://oceanside.legistar.com/Calendar.aspx"]
    link_types = ["Español"]
    records_url = (
        "https://records.ci.oceanside.ca.us/custom/filebank/"
        "archive-search-details.asp?{}&Search=Search"
    )

    ARCHIVE_RECORDS_SOURCES = {
        r"police and fire commission": {
            "document_types": [16, 11],
            "date_from_title": False,
        },
        r"citizen investment oversight committee": {
            "document_types": [172, 173],
            "date_from_title": True,
        },
        r"water[\s/-]*sewer": {
            "document_types": [184, 185],
            "date_from_title": True,
        },
        r"utilities commission": {
            "document_types": [69, 116],
            "date_from_title": True,
        },
    }

    tz = ZoneInfo(timezone)

    months_back = 24
    months_ahead = 6
    # Seconds to wait between curl_cffi requests to the city site
    request_delay = 0.5
    # Seconds to wait before each retry of a calendar month or detail page
    # that failed to load
    retry_delays = [5, 15, 30]
    # Seconds to wait before a second pass over the calendar months that
    # failed every retry. Akamai blocks come in bursts of a few minutes that
    # outlast the retries above, so a month that failed early usually loads
    # once the other months have been fetched.
    second_pass_delay = 60

    custom_settings = {
        "DOWNLOAD_DELAY": 1,
        "ROBOTSTXT_OBEY": False,
        "FEED_EXPORT_ENCODING": "utf-8",
    }

    # Matched against the lowercased calendar title with "&" replaced by "and".
    # Calendar titles vary ("Police & Fire Commission Meeting", "Police and Fire
    # Commission Meeting", "Joint City Council/CDC/Harbor/OPFA Regular Meeting").
    # Order matters: the first match is the meeting's body, so the Water/Sewer
    # Committee ("Utilities Commission Water-Sewer Committee Meeting") comes
    # before the Utilities Commission.
    MEETING_PATTERNS = [
        r"police and fire commission",
        r"water[\s/-]*sewer",
        r"utilities commission",
        r"economic development commission",
        r"planning commission",
        r"city council",
        r"^council\b",
        r"community relations commission",
        r"housing commission",
        r"citizen investment oversight committee",
    ]
    # Other bodies whose titles match a pattern above, e.g. "Utilities
    # Commission Budget Committee Meeting" (a separate committee).
    EXCLUDED_PATTERNS = [
        r"budget committee",
    ]

    joint_regular_re = re.compile(r"joint city council.*regular", re.IGNORECASE)
    closed_session_start = dt_time(15, 30)
    open_session_start = dt_time(17, 0)

    default_location = {
        "name": "TBD",
        "address": "",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.since_year = self._first_month().year
        self._legistar_links = defaultdict(list)
        self._records_links = defaultdict(list)
        # Legistar and records requests that haven't finished yet
        self._pending_sources = 0

    def start_requests(self):
        # Legistar and the records archive are fetched first; the city
        # calendar is requested in _source_done once all of them finish.
        yield self._track(scrapy.Request(self.start_urls[0], callback=self.parse))
        for body, source in self.ARCHIVE_RECORDS_SOURCES.items():
            query = "&".join(f"DocumentTypeID={t}" for t in source["document_types"])
            yield self._track(
                scrapy.Request(
                    self.records_url.format(query),
                    callback=self.parse_records,
                    cb_kwargs={"body": body},
                )
            )

    def _track(self, request):
        """Count a Legistar or records request as outstanding."""
        self._pending_sources += 1
        return request.replace(errback=self._source_failed)

    def _source_done(self):
        """Mark one Legistar or records request finished. After the last one,
        request the city calendar (its pages are fetched with curl_cffi in
        parse_calendar_pages)."""
        self._pending_sources -= 1
        if self._pending_sources == 0:
            yield scrapy.Request(
                "data:,", callback=self.parse_calendar_pages, dont_filter=True
            )

    def _source_failed(self, failure):
        self.logger.warning(f"Request failed: {failure.request.url}: {failure.value}")
        yield from self._source_done()

    # Every source callback calls _source_done in a finally block, so a
    # parsing error can't keep the calendar from being requested. Follow-up
    # requests are tracked before the current one is marked done.

    def parse(self, response):
        try:
            for request in super().parse(response):
                yield self._track(request)
        finally:
            yield from self._source_done()

    def _parse_legistar_events_page(self, response):
        try:
            yield from self.parse_legistar(self._parse_legistar_events(response))
            for request in self._parse_next_page(response):
                yield self._track(request)
        finally:
            yield from self._source_done()

    def _calendar_urls(self):
        first_month = self._first_month()
        for offset in range(self.months_back + self.months_ahead + 1):
            month = first_month + relativedelta(months=offset)
            yield self.calendar_url.format(month=month.month, year=month.year)

    def _first_month(self):
        return datetime.now(self.tz).replace(day=1) - relativedelta(
            months=self.months_back
        )

    # LEGISTAR

    def parse_legistar(self, events):
        """Store City Council Legistar links by meeting date for matching in
        _parse_detail."""
        for event in events:
            # A linked meeting name is parsed as {"label": ..., "url": ...}
            name = event.get("Name")
            if isinstance(name, dict):
                name = name.get("label")
            if "city council" not in (name or "").lower():
                continue
            start = self.legistar_start(event)
            links = self.legistar_links(event)
            if start and links:
                self._legistar_links[start.date()].append((start, links))
        return []

    def _parse_legistar_events(self, response):
        """
        Copy of LegistarSpider._parse_legistar_events from the core with two fixes for
        Legistar page:
        - Use the gridCalendar table. The first rgMasterTable on the page is
          an empty "upcoming meetings" grid.
        - Detect the iCal link by URL only.
        """
        tables = response.css("table[id$='gridCalendar_ctl00']")
        if not tables:
            return []
        events_table = tables[0]

        headers = []
        for header in events_table.css("th[class^='rgHeader']"):
            header_text = (
                " ".join(header.css("*::text").extract()).replace("&nbsp;", " ").strip()
            )
            header_inputs = header.css("input")
            if header_text:
                headers.append(header_text)
            elif len(header_inputs) > 0:
                headers.append(header_inputs[0].attrib["value"])
            else:
                headers.append(header.css("img")[0].attrib["alt"])

        events = []
        for row in events_table.css("tr.rgRow, tr.rgAltRow"):
            try:
                data = defaultdict(lambda: None)
                for header, field in zip(headers, row.css("td")):
                    field_text = (
                        " ".join(field.css("*::text").extract())
                        .replace("&nbsp;", " ")
                        .strip()
                    )
                    url = None
                    if len(field.css("a")) > 0:
                        link_el = field.css("a")[0]
                        if "onclick" in link_el.attrib and link_el.attrib[
                            "onclick"
                        ].startswith(("radopen('", "window.open", "OpenTelerikWindow")):
                            url = response.urljoin(
                                link_el.attrib["onclick"].split("'")[1]
                            )
                        elif "href" in link_el.attrib:
                            url = response.urljoin(link_el.attrib["href"])
                    if url:
                        if "View.ashx?M=IC" in url:
                            header = "iCalendar"
                            value = {"url": url}
                        else:
                            value = {"label": field_text, "url": url}
                    else:
                        value = field_text

                    data[header] = value

                ical_url = data.get("iCalendar", {}).get("url")
                if ical_url is None or ical_url in self._scraped_urls:
                    continue
                else:
                    self._scraped_urls.add(ical_url)
                events.append(dict(data))
            except Exception as e:
                self.logger.warning(f"Failed to parse event from row: {row}: {e}")

        return events

    def _get_legistar_links(self, start, classification):
        """Find Legistar links for a City Council meeting: same start time, or
        the only Legistar meeting that day."""
        if classification != CITY_COUNCIL or not start:
            return []
        same_day = self._legistar_links.get(start.date(), [])
        for legistar_start, links in same_day:
            if legistar_start == start:
                return links
        if len(same_day) == 1:
            return same_day[0][1]
        return []

    # RECORDS ARCHIVE

    def parse_records(self, response, body):
        try:
            self._store_records(response, body)
        finally:
            yield from self._source_done()

    def _store_records(self, response, body):
        """Store agenda and minutes links from the records archive by body and
        meeting date for matching in _parse_detail."""
        date_from_title = self.ARCHIVE_RECORDS_SOURCES[body]["date_from_title"]
        for row in response.css("tr"):
            cells = row.css("td")
            link = row.css("a")
            if len(cells) != 2 or not link:
                continue
            title = self._clean_text(cells[0].css("::text").get())
            title = title.split("|", 1)[-1].strip()
            href = link.attrib.get("href", "")
            if not re.search(r"agenda|minutes", title, flags=re.IGNORECASE):
                continue
            # Some rows have no file ("blobdload.asp?blobid=")
            if not re.search(r"blobid=\d+", href):
                continue
            if date_from_title:
                date = self._parse_title_date(title)
            else:
                date = self._parse_date(link.css("::text").get())
            if not date:
                continue
            link_item = {"href": response.urljoin(href), "title": title}
            # The same file is often listed under more than one document type
            if link_item not in self._records_links[(body, date)]:
                self._records_links[(body, date)].append(link_item)

    def _get_records_links(self, start, title):
        """Find records archive links for a meeting of the same body on the
        same date."""
        if not start:
            return []
        return self._records_links.get((self._meeting_body(title), start.date()), [])

    def _parse_date(self, text):
        try:
            return datetime.strptime(self._clean_text(text), "%m/%d/%Y").date()
        except ValueError:
            self.logger.warning(f"Failed to parse date from {text}")
            return None

    def _parse_title_date(self, title):
        """Parse a date from a file title, e.g. "CIOC Minutes - May 12,2026",
        "Minutes February 9th, 2021", "SR CIOC Minutes 11/18/25" or
        "01 SR CIOC Minutes 05.28.25". Returns None if there isn't one."""
        match = re.search(
            r"\b([A-Z][a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})\b", title
        )
        if match:
            try:
                return datetime.strptime(" ".join(match.groups()), "%B %d %Y").date()
            except ValueError:
                self.logger.warning(f"Failed to parse date from {title}")
                return None
        match = re.search(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b", title)
        if match:
            month, day, year = (int(part) for part in match.groups())
            try:
                return datetime(year if year > 99 else 2000 + year, month, day).date()
            except ValueError:
                self.logger.warning(f"Failed to parse date from {title}")
                return None
        return None

    # CITY CALENDAR REQUESTS (curl_cffi)

    def parse_calendar_pages(self, response):
        """Fetch each calendar month and the detail page of every matching
        meeting, and yield Meetings."""
        self.session = curl_requests.Session(impersonate="chrome110")
        details = []
        failed_months = []
        for url in self._calendar_urls():
            html = self._fetch_calendar_month(url)
            if html:
                details.extend(self._parse_calendar(Selector(text=html)))
            else:
                failed_months.append(url)
        if failed_months:
            self.logger.info(
                f"Retrying {len(failed_months)} failed calendar month(s) in "
                f"{self.second_pass_delay}s"
            )
            time.sleep(self.second_pass_delay)
            still_failed = []
            for url in failed_months:
                html = self._fetch_calendar_month(url)
                if html:
                    details.extend(self._parse_calendar(Selector(text=html)))
                else:
                    still_failed.append(url)
            failed_months = still_failed
        self._record_failed_months(failed_months)
        failed_meetings = []
        for candidates in self._dedupe_details(details):
            # Use the most recent posting whose detail page can be parsed
            for detail in candidates:
                start = detail["start"]
                referer = self.calendar_url.format(month=start.month, year=start.year)
                meeting = self._fetch_meeting(detail, referer=referer)
                if meeting:
                    yield from self._split_closed_session(meeting)
                    break
            else:
                failed_meetings.append([detail["source"] for detail in candidates])
        self._record_failed_meetings(failed_meetings)

    def _fetch_calendar_month(self, url):
        """Fetch a calendar month page, retrying after each delay in
        retry_delays if it fails. Returns the HTML or None."""
        html = self._fetch_html(url, referer=self.base_url + "/")
        for attempt, delay in enumerate(self.retry_delays, start=1):
            if html:
                break
            self._wait_to_retry(url, attempt, delay)
            html = self._fetch_html(url, referer=self.base_url + "/")
        if not html:
            self.logger.warning(
                f"Calendar month {url} could not be read after "
                f"{len(self.retry_delays)} retries"
            )
        return html

    def _wait_to_retry(self, url, attempt, delay):
        self.logger.info(
            f"Retrying {url} in {delay}s (retry {attempt}/{len(self.retry_delays)})"
        )
        time.sleep(delay)

    def _record_failed_months(self, failed_months):
        """Record how many calendar months couldn't be read, so a partial
        scrape shows up in the run stats, and log them.

        Meetings in those months are missing from the output. The diff
        pipeline marks a missing upcoming meeting cancelled, so a failed
        current or future month is an error. It keeps missing past meetings
        as they were in the previous feed, so failed past months alone are
        only a warning."""
        current_month = datetime.now(self.tz).date().replace(day=1)
        upcoming = [
            url for url in failed_months if self._month_of(url) >= current_month
        ]
        crawler = getattr(self, "crawler", None)
        if crawler is not None:
            crawler.stats.set_value(
                "oceanside/calendar_months_failed", len(failed_months)
            )
            crawler.stats.set_value(
                "oceanside/upcoming_calendar_months_failed", len(upcoming)
            )
        if not failed_months:
            return
        message = (
            f"{len(failed_months)} calendar month(s) could not be read; "
            "meetings in them are missing from this run: " + ", ".join(failed_months)
        )
        if upcoming:
            self.logger.error(message)
        else:
            self.logger.warning(
                message + " (past months only; their meetings are kept from the "
                "previous feed)"
            )

    def _month_of(self, url):
        """First day of the calendar month a calendar URL is for."""
        match = re.search(r"-curm-(\d+)/-cury-(\d+)", url)
        if not match:
            # Unknown month: treat it as upcoming, so the failure is an error
            return datetime.max.date()
        return datetime(int(match.group(2)), int(match.group(1)), 1).date()

    def _record_failed_meetings(self, failed_meetings):
        """Record how many meetings had no detail page that could be read
        (counting each meeting once, however many postings it has), so a
        partial scrape shows up in the run stats. failed_meetings holds the
        posting URLs of each such meeting."""
        crawler = getattr(self, "crawler", None)
        if crawler is not None:
            crawler.stats.set_value(
                "oceanside/detail_pages_failed", len(failed_meetings)
            )
        for urls in failed_meetings:
            self.logger.error(
                "Meeting is missing from this run: no detail page could be "
                "read from " + ", ".join(urls)
            )

    def _dedupe_details(self, details):
        """Group repeated calendar entries. The same meeting can be linked from
        more than one month page, and can also be posted several times under
        different event IDs, sometimes with a slightly different title (e.g.
        "Planning Commission Workshop" and "Planning Commission Interview
        Workshop" at the same time). Returns the postings for each body and
        start time, one per event page, highest event ID (most recent) first."""
        groups = defaultdict(dict)
        for detail in details:
            key = (self._meeting_body(detail["title"]), detail["start"])
            groups[key].setdefault(detail["source"], detail)
        return [
            sorted(group.values(), key=self._event_id, reverse=True)
            for group in groups.values()
        ]

    def _event_id(self, detail):
        match = re.search(r"/Event/(\d+)", detail["source"])
        return int(match.group(1)) if match else 0

    def _fetch_meeting(self, detail, referer):
        """Fetch and parse a detail page, retrying after each delay in
        retry_delays if it fails: the site occasionally returns an error or a
        page without the event details. Returns the Meeting or None."""
        url = detail["source"]
        for attempt, delay in enumerate([0] + self.retry_delays):
            if attempt:
                self._wait_to_retry(url, attempt, delay)
            html = self._fetch_html(url, referer=referer)
            if html:
                meeting = self._parse_detail(Selector(text=html), **detail)
                if meeting:
                    return meeting
        self.logger.warning(
            f"Detail page {url} could not be read after "
            f"{len(self.retry_delays)} retries"
        )
        return None

    def _fetch_html(self, url, referer):
        """Fetch a page with curl_cffi, solving the Akamai challenge if served.
        Returns the HTML, or None if the page couldn't be fetched."""
        time.sleep(self.request_delay)
        response = self._get_response(url, referer)
        if response is not None and self._solve_challenge(url, response.text):
            response = self._get_response(url, referer)
        if response is None:
            self.logger.warning(f"Failed to fetch {url}: no response")
            return None
        if response.status_code != 200:
            self.logger.warning(f"Failed to fetch {url}: status {response.status_code}")
            return None
        if "/_sec/verify" in response.text:
            self.logger.warning(f"Akamai challenge not solved for {url}")
            return None
        return response.text

    def _get_response(self, url, referer):
        try:
            return self.session.get(
                url,
                headers={
                    "Referer": referer,
                    "Upgrade-Insecure-Requests": "1",
                },
                timeout=30,
            )
        except curl_requests.RequestsError as e:
            self.logger.warning(f"Error fetching {url}: {e}")
            return None

    def _solve_challenge(self, url, html):
        """
        Akamai's interstitial challenge page computes a "pow" value from two
        inline numbers and POSTs it with a "bm-verify" token. We do the same so
        the session gets a verified cookie, which then lets later pages load
        directly. Returns True if a solution was submitted.
        """
        challenge = self._parse_challenge(html)
        if not challenge:
            return False
        try:
            self.session.post(
                urljoin(url, "/_sec/verify?provider=interstitial"),
                json=challenge,
                timeout=30,
            )
        except curl_requests.RequestsError as e:
            self.logger.warning(f"Error solving Akamai challenge for {url}: {e}")
            return False
        return True

    def _parse_challenge(self, html):
        """Extract the challenge payload, e.g. from
        'var i = 1792696350; var j = i + Number("8912" + "10911");'"""
        if "/_sec/verify" not in html:
            return None
        i_match = re.search(r"var i = (\d+);", html)
        j_match = re.search(r'var j = i \+ Number\("(\d+)" \+ "(\d+)"\);', html)
        token_match = re.search(r'"bm-verify":\s*"([^"]+)"', html)
        if not (i_match and j_match and token_match):
            return None
        return {
            "bm-verify": token_match.group(1),
            "pow": int(i_match.group(1)) + int("".join(j_match.groups())),
        }

    # CITY CALENDAR PARSING

    def _parse_calendar(self, selector):
        """Find matching meetings on a calendar month page. Returns the title,
        start and detail page URL for each."""
        details = []
        for day in selector.css("td.calendar_day_with_items"):
            date = self._parse_day_date(day)
            if not date:
                continue
            for item in day.css(".calendar_item"):
                link = item.css("a.calendar_eventlink")
                title = self._clean_text(
                    link.attrib.get("title") or " ".join(link.css("::text").getall())
                )
                href = link.attrib.get("href")
                if not href or not self._is_relevant(title):
                    continue
                details.append(
                    {
                        "title": title,
                        "start": self._combine_date_time(
                            date, item.css(".calendar_eventtime::text").get()
                        ),
                        "source": self._clean_detail_url(href),
                    }
                )
        return details

    def _parse_detail(self, selector, title, start, source):
        """Build a Meeting from a calendar event detail page."""
        if not selector.css("ul.detail-list"):
            self.logger.warning(f"No event details found at {source}")
            return None
        title = (
            self._clean_text(selector.css(".detail-title span::text").get()) or title
        )
        detail_start, detail_end = self._parse_detail_times(selector)
        start = detail_start or start
        classification = self._parse_classification(title)
        meeting = Meeting(
            title=title,
            description="",
            classification=classification,
            start=start,
            end=detail_end,
            all_day=False,
            time_notes="",
            location=self._parse_location(selector),
            links=self._get_legistar_links(start, classification)
            + self._get_records_links(start, title),
            source=source,
        )
        meeting["status"] = self._get_status(meeting)
        meeting["id"] = self._get_id(meeting)
        return meeting

    def _split_closed_session(self, meeting):
        """Split a 3:30 PM joint regular meeting into its closed session and the
        5:00 PM public meeting. Only the agendas show the 5:00 PM start."""
        start = meeting["start"]
        if not (
            self.joint_regular_re.search(meeting["title"])
            and start.time() == self.closed_session_start
        ):
            return [meeting]
        open_start = datetime.combine(start.date(), self.open_session_start)
        closed = meeting.copy()
        closed["title"] = f"{meeting['title']} (Closed Session)"
        closed["end"] = open_start
        closed["closed_to_public"] = True
        closed["status"] = self._get_status(closed)
        closed["id"] = self._get_id(closed)
        # Keeps the 3:30 PM id, so already imported meetings move in place
        public = meeting.copy()
        public["start"] = open_start
        public["status"] = self._get_status(public)
        return [closed, public]

    def _is_relevant(self, title):
        return self._meeting_body(title) is not None

    def _meeting_body(self, title):
        """Return the first MEETING_PATTERNS entry the title matches, or None
        (also for titles matching EXCLUDED_PATTERNS)."""
        normalized = title.lower().replace("&", "and")
        if any(re.search(pattern, normalized) for pattern in self.EXCLUDED_PATTERNS):
            return None
        for pattern in self.MEETING_PATTERNS:
            if re.search(pattern, normalized):
                return pattern
        return None

    def _parse_classification(self, title):
        title_lower = title.lower()
        if "council" in title_lower:
            return CITY_COUNCIL
        if "committee" in title_lower:
            return COMMITTEE
        if "commission" in title_lower:
            return COMMISSION
        return NOT_CLASSIFIED

    def _parse_day_date(self, day):
        """Parse the date from a day cell's aria-label, e.g.
        "Scheduled events, Tuesday, October 13, 2026"."""
        label = day.attrib.get("aria-label", "")
        match = re.search(r"([A-Za-z]+ \d{1,2}, \d{4})", label)
        if not match:
            return None
        return datetime.strptime(match.group(1), "%B %d, %Y").date()

    def _combine_date_time(self, date, time_str):
        time_str = self._clean_text(time_str)
        if time_str:
            try:
                time = datetime.strptime(time_str, "%I:%M %p").time()
                return datetime.combine(date, time)
            except ValueError:
                self.logger.warning(f"Failed to parse time from {time_str}")
        return datetime.combine(date, datetime.min.time())

    def _parse_detail_times(self, selector):
        """Parse the start and end from the detail page's date field, e.g.
        "10/13/2026 5:00 PM - 7:00 PM"."""
        value = self._detail_value(selector, "Date")
        text = self._clean_text(" ".join(value.xpath("./text()").getall()))
        match = re.search(
            r"(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}:\d{2}\s*[AP]M)"
            r"(?:\s*-\s*(?:(\d{1,2}/\d{1,2}/\d{4})\s+)?(\d{1,2}:\d{2}\s*[AP]M))?",
            text,
            flags=re.IGNORECASE,
        )
        if not match:
            return None, None
        start_date, start_time, end_date, end_time = match.groups()
        start = self._parse_datetime(start_date, start_time)
        end = self._parse_datetime(end_date or start_date, end_time)
        return start, end

    def _parse_datetime(self, date_str, time_str):
        if not date_str or not time_str:
            return None
        try:
            return datetime.strptime(
                f"{date_str} {time_str.upper().replace(' ', '')}", "%m/%d/%Y %I:%M%p"
            )
        except ValueError:
            self.logger.warning(f"Failed to parse datetime from {date_str} {time_str}")
            return None

    def _parse_location(self, selector):
        value = self._detail_value(selector, "Location")
        if not value:
            return self.default_location
        name = self._clean_text(value.css("[itemprop='name']::text").get())
        street = self._clean_text(value.css("[itemprop='street-address']::text").get())
        locality = self._clean_text(value.css("[itemprop='locality']::text").get())
        region = self._clean_text(value.css("[itemprop='region']::text").get())
        address_text = self._clean_text(
            " ".join(value.css("[itemprop='address'] ::text").getall())
        )
        zip_match = re.search(r"\b\d{5}\b", address_text)

        address = ", ".join(part for part in [street, locality, region] if part)
        if address and zip_match:
            address = f"{address} {zip_match.group(0)}"
        if not address:
            address = address_text
        if not name and not address:
            # Location without itemprop markup (e.g. plain text)
            text = self._clean_text(" ".join(value.css("::text").getall()))
            return {"name": text, "address": ""} if text else self.default_location
        return {"name": name, "address": address}

    def _detail_value(self, selector, label):
        return selector.xpath(
            "//ul[contains(@class, 'detail-list')]/li"
            "[span[contains(@class, 'detail-list-label') and "
            f"contains(normalize-space(.), '{label}')]]"
            "/span[contains(@class, 'detail-list-value')]"
        )

    def _clean_detail_url(self, href):
        url = urljoin(self.base_url, href)
        return urlparse(url)._replace(query="", fragment="").geturl()

    def _clean_text(self, text):
        return re.sub(r"\s+", " ", text or "").strip()
