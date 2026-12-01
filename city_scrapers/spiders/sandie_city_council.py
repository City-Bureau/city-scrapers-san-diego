import re
from datetime import datetime
from urllib.parse import urlencode, urljoin

import pytz
from city_scrapers_core.constants import (
    CANCELLED,
    CITY_COUNCIL,
    COMMITTEE,
    NOT_CLASSIFIED,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.relativedelta import relativedelta
from scrapy import Request, Selector

ADJOURNED_RE = re.compile(r"\badjourned\b", re.IGNORECASE)
# Words that name each document button's document in a row name, e.g. "Results
# Summary" or "Meeting Results" for Summary. Actions opens the minutes.
DOCUMENT_WORDS = {
    "agenda": r"\bagenda\b",
    "summary": r"\b(summary|results)\b",
    "actions": r"\bminutes\b",
}
ANY_DOCUMENT_WORD = r"\b(agenda|summary|results|minutes|memo|comments?)\b"


class SandieCityCouncilSpider(CityScrapersSpider):
    name = "sandie_city_council"
    agency = "City of San Diego- City Council Committees"
    timezone = "America/Los_Angeles"
    location = {
        "address": "202 C Street, San Diego, CA  92101",
        "name": "San Diego City Administration Center",
    }
    base_url = "https://www.sandiego.gov/city-clerk/officialdocs/meetings-calendar"
    ajax_url = (
        "https://www.sandiego.gov/views/ajax?_wrapper_format=drupal_ajax"
        "&view_name=legis_calendar&view_display_id=default"
        "&view_args=&view_path=%2Fnode%2F226394"
    )
    video_base_url = "https://sandiego.granicus.com/"
    # Granicus archived video view_ids for the City Council and its committees,
    # from the Active Meetings table at
    # https://www.sandiego.gov/city-clerk/officialdocs/webcasts
    # Keys are lowercase with "&" spelled out, to match against meeting titles.
    video_view_ids = {
        "city council": 3,
        "active transportation and infrastructure committee": 47,
        "ad hoc committee on the recruitment of the executive director of the commission on police practices": 67,  # noqa: E501
        "audit committee": 24,
        "budget and government efficiency committee": 53,
        "budget review committee": 54,
        "community and neighborhood services committee": 64,
        "economic development and intergovernmental relations committee": 49,
        "environment committee": 51,
        "land use and housing committee": 12,
        "public safety committee": 52,
        "rules committee": 11,
    }
    # Bodies on the calendar and documents search that have no archived videos
    other_bodies = [
        "closed session",
        "housing authority",
        "public facilities financing authority",
    ]
    documents_url = (
        "https://sandiego.hylandcloud.com/211agendaonlinecomm/Meetings/Search"
    )
    # Meeting type ids for the City Council committees on the documents search
    documents_mtids = (
        "131,135,114,119,102,116,115,127,133,122,120,121,132,123,117,134,118"
    )
    council_documents_url = (
        "https://sandiego.hylandcloud.com/211agendaonlinecouncil/Meetings/Search"
    )
    # Meeting type ids for City Council, Closed Session, Housing Authority and
    # the other bodies on the City Council documents search
    council_documents_mtids = "101,103,106,105,107,108,109,110,113,129,130"
    months_back = 24
    months_ahead = 6
    # From this date ids ignore "Adjourned" and "&"/"and", so a renamed meeting
    # updates instead of adding a copy; earlier ids stay as already imported
    stable_id_start = datetime(2027, 1, 1)

    # sandiego.granicus.com/robots.txt disallows all paths for generic crawlers
    custom_settings = {
        "ROBOTSTXT_OBEY": False,
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # (view_id, date, is_special) -> MediaPlayer URL
        self.video_links = {}
        # (body, date, is_special) -> list of agenda, actions, summary and
        # comment links
        self.document_links = {}
        # Ids of meetings already yielded, since the calendar can list the same
        # meeting twice on a day, e.g. Special City Council on Jul 13 2026
        self.meeting_ids = set()

    def start_requests(self):
        """
        Fetch each body's archived videos page one after another, then the
        committee and City Council documents, then the calendar months, so
        video and document links are known when meetings are built.
        """
        yield self._video_request(list(self.video_view_ids.values()))

    def _video_request(self, view_ids):
        return Request(
            url=f"{self.video_base_url}ViewPublisher.php?view_id={view_ids[0]}",
            callback=self.parse_videos,
            errback=self._video_errback,
            cb_kwargs={"view_id": view_ids[0], "remaining": view_ids[1:]},
            dont_filter=True,
        )

    def _video_errback(self, failure):
        """Keep going without this body's videos if its page fails."""
        self.logger.warning(f"Failed to fetch videos: {failure.request.url}")
        yield from self._next_requests(failure.request.cb_kwargs["remaining"])

    def _next_requests(self, remaining):
        if remaining:
            yield self._video_request(remaining)
        else:
            # One search per month: a long range returns only its newest meetings
            yield self._documents_request(
                [
                    (url, mtids, month)
                    for url, mtids in [
                        (self.documents_url, self.documents_mtids),
                        (self.council_documents_url, self.council_documents_mtids),
                    ]
                    for month in self._months()
                ]
            )

    def _documents_request(self, searches):
        """Search documents over one of the calendar's months."""
        url, mtids, start = searches[0]
        end = start + relativedelta(months=1)
        params = {
            "dropid": 11,
            "mtids": mtids,
            "dropsv": start.strftime("%m/%d/%Y %H:%M:%S"),
            "dropev": end.strftime("%m/%d/%Y %H:%M:%S"),
        }
        return Request(
            url=f"{url}?{urlencode(params)}",
            callback=self.parse_documents,
            errback=self._documents_errback,
            cb_kwargs={"remaining": searches[1:]},
            dont_filter=True,
        )

    def _documents_errback(self, failure):
        """Keep going without these documents if the search fails."""
        self.logger.warning(f"Failed to fetch documents: {failure.request.url}")
        yield from self._next_documents_requests(failure.request.cb_kwargs["remaining"])

    def _next_documents_requests(self, remaining):
        if remaining:
            yield self._documents_request(remaining)
        else:
            yield from self._calendar_requests()

    def parse_documents(self, response, remaining=()):
        """
        Collect agenda, actions, summary and public comment links from a
        documents search. Public comments are listed as their own meeting, so
        links are grouped by body and date.
        """
        links_found = response.css("#meetings-list a[href][title]")
        if not links_found and "No meetings found" not in response.text:
            self.logger.warning(f"No documents found, check the page: {response.url}")
        for link in links_found:
            # The title names the body and date, e.g. "View Agenda for ...
            # Land Use and Housing Committee on 10/16/2026 1:00:00 PM". Only the
            # first meeting on a date has a visible date, so use the title's.
            title = link.attrib["title"]
            date_match = re.search(r" on (\d{1,2}/\d{1,2}/\d{4}) ", title)
            if not date_match:
                self.logger.warning(f"Skipping document with no date: {title}")
                continue
            body = self._parse_body(title)
            if body is None:
                # A body missing from video_view_ids or other_bodies
                self.logger.warning(f"Skipping document for unknown body: {title}")
                continue
            date_obj = datetime.strptime(date_match.group(1), "%m/%d/%Y").date()
            # Documents with "special" in the title belong to the special meeting
            key = (body, date_obj, self._is_special_meeting(title))
            links = self.document_links.setdefault(key, [])
            href = response.urljoin(link.attrib["href"])
            # Meetings can be listed under both the upcoming and recent tabs
            if href in [existing["href"] for existing in links]:
                continue
            links.append({"href": href, "title": self._parse_document_title(link)})
        yield from self._next_documents_requests(list(remaining))

    def _parse_document_title(self, link):
        """
        Title a document link by the name listed in its row, e.g. "Tuesday Agenda
        Revised Added S500-S506". Names that don't say what the document is, like
        "Closed Session", get the button name added: "Closed Session Agenda".
        """
        button = " ".join(link.css("::text").get("").split())
        row = link.xpath(
            "ancestor::div[contains(concat(' ', normalize-space(@class), ' '),"
            " ' row ')][1]"
        )
        name = " ".join(" ".join(row.xpath("./div[1]//p//text()").getall()).split())
        if not name:
            return button
        # The Actions button opens the minutes ("View Minutes for ..." in its
        # link title), so it's titled as minutes
        is_minutes = button.lower() == "actions"
        # "Tuesday Agenda, Results Summary, and Minutes" names every document in
        # the row, so each button gets its own part: "Tuesday Agenda", "Results
        # Summary", "Minutes". Names like "Land Use and Housing Committee" aren't
        # split, since not every part names a document.
        parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", name)
        button_doc = DOCUMENT_WORDS.get(button.lower())
        # Names of more than 3 parts can list things that aren't documents, like
        # "Special Agenda, Results Summary, Minutes, and Revision", so a button
        # that no part names is a "Meeting Attachment"
        document_parts = [p for p in parts if re.search(ANY_DOCUMENT_WORD, p, re.I)]
        if len(parts) > 3 and len(document_parts) > 1:
            for part in parts:
                if button_doc and re.search(button_doc, part, re.I):
                    return part
            return "Meeting Attachment"
        if (
            len(parts) > 1
            and button_doc
            and all(re.search(ANY_DOCUMENT_WORD, part, re.I) for part in parts)
        ):
            for part in parts:
                if re.search(button_doc, part, re.I):
                    return part
        # Committee rows are named "Audit Committee Meeting Minutes" but have an
        # Agenda button too, titled "Audit Committee Meeting Agenda"
        if is_minutes and re.search(r"\bminutes\b", name, re.I):
            return name
        if button.lower() == "agenda" and re.search(r"\bminutes\b", name, re.I):
            return re.sub(r"\bminutes\b", "Agenda", name, flags=re.I)
        if not re.search(r"memo|agenda|public comment", name, re.IGNORECASE):
            return f"{name} {'Minutes' if is_minutes else button}"
        # "Special Agenda" names the agenda, so its Summary button is just
        # "Summary"
        if button.lower() == "summary" and "summary" not in name.lower():
            return button
        return name

    def _months(self):
        """First of each month, from months_back ago to months_ahead ahead."""
        now = datetime.now(pytz.timezone(self.timezone))
        this_month = datetime(now.year, now.month, 1)
        first = this_month - relativedelta(months=self.months_back)
        return [
            first + relativedelta(months=offset)
            for offset in range(self.months_back + self.months_ahead + 1)
        ]

    def parse_videos(self, response, view_id, remaining):
        """
        Collect clip links from a Granicus archived videos page. Clips only list
        a date, so they're keyed by body, date and whether it's a special meeting.
        """
        rows = response.css("table#nosearch tbody tr")
        if not rows:
            self.logger.warning(f"No videos found, check the page: {response.url}")
        for row in rows:
            cells = row.css("td")
            onclick = row.css("a::attr(onclick)").get() or ""
            clip = re.search(r"MediaPlayer\.php\?view_id=\d+&clip_id=\d+", onclick)
            if len(cells) < 2 or not clip:
                continue
            title = " ".join(cells[0].xpath("string()").get().split())
            date_str = " ".join(cells[1].xpath("string()").get().split())
            try:
                date_obj = datetime.strptime(date_str, "%b %d, %Y").date()
            except ValueError:
                self.logger.warning(
                    f"Skipping video with unparsable date {date_str!r}: {title}"
                )
                continue
            key = (view_id, date_obj, self._is_special_meeting(title))
            # Rows are newest first; keep the first clip for a key
            self.video_links.setdefault(key, urljoin(self.video_base_url, clip.group()))
        yield from self._next_requests(remaining)

    def _calendar_requests(self):
        """
        Yield a request for each month's calendar, timestamped 1am on the first
        of the month in Los Angeles time.
        """
        tz = pytz.timezone(self.timezone)
        for month in self._months():
            # Generate timestamp for URL. The calendar page itself now redirects
            # away any calendar_timestamp param, so request the month through
            # the Drupal Views AJAX endpoint that the page's prev/next links use.
            month_ts = int(tz.localize(month.replace(hour=1)).timestamp())
            url = f"{self.ajax_url}&calendar_timestamp={month_ts}"
            # Without this header Drupal wraps the JSON in a <textarea>
            yield Request(
                url=url,
                headers={"Accept": "application/json"},
                callback=self.parse_ajax_calendar,
            )

    def parse_ajax_calendar(self, response):
        """
        Pull the calendar HTML out of the Views AJAX JSON response and parse it.
        """
        try:
            commands = response.json()
        except ValueError:
            self.logger.warning(f"Calendar response is not JSON: {response.url}")
            return
        found = False
        for command in commands:
            html = command.get("data")
            if isinstance(html, str) and "calendar-view-month" in html:
                found = True
                yield from self._parse_calendar(Selector(text=html), self.base_url)
        if not found:
            self.logger.warning(f"No calendar found in response: {response.url}")

    def parse(self, response):
        """
        Parse a calendar HTML page.
        """
        yield from self._parse_calendar(response, self._parse_source(response))

    def _parse_calendar(self, selector, source):
        """
        Parse the calendar and extract the events if there are any for a given day.
        """
        calendar = selector.css(".calendar-view-table.calendar-view-month")
        if not calendar:
            self.logger.warning(f"No calendar table found, check the page: {source}")
        for day in calendar.css("tbody tr td.current-month"):
            # skip if no events
            events = day.css("ul li")
            if len(events) == 0:
                continue

            # get date
            date_obj = self._parse_date(day)
            if date_obj is None:
                self.logger.warning(
                    f"Skipping {len(events)} meeting(s) on a day with no date: {source}"
                )
                continue

            # Bodies with a special meeting listed on this day
            special_bodies = {
                self._parse_body(title)
                for title in day.css("ul li a::text").getall()
                if self._is_special_meeting(title)
            }

            # Meetings of the day, and the document keys their links came from
            day_meetings = []
            used_keys = set()
            for event in events:
                title = " ".join((event.css("a::text").get() or "").split())
                if not title:
                    self.logger.warning(f"Skipping meeting with no title on {date_obj}")
                    continue
                if "legislative recess" in title.lower():
                    continue
                start = self._parse_start(date_obj, event)
                if start is None:
                    self.logger.warning(
                        f"Skipping meeting with no start time: {title} on {date_obj}"
                    )
                    continue
                meeting = Meeting(
                    title=title,
                    description="",
                    classification=self._parse_classification(title),
                    start=start,
                    end=None,
                    all_day=False,
                    closed_to_public="closed session" in title.lower(),
                    time_notes="",
                    location=self.location,
                    links=self._parse_links(date_obj, title, special_bodies),
                    source=source,
                )
                meeting["status"] = self._parse_status(meeting)
                meeting["id"] = self._parse_id(meeting)
                if meeting["id"] in self.meeting_ids:
                    self.logger.info(f"Skipping duplicate meeting: {meeting['id']}")
                    continue
                self.meeting_ids.add(meeting["id"])
                used_keys.update(
                    self._document_keys(
                        date_obj,
                        self._parse_body(title),
                        self._is_special_meeting(title),
                        special_bodies,
                    )
                )
                day_meetings.append(meeting)
            self._attach_leftover_documents(date_obj, day_meetings, used_keys)
            yield from day_meetings

    def _attach_leftover_documents(self, date_obj, meetings, used_keys):
        """
        Attach City Council search documents that no meeting on the calendar
        took, e.g. "Public Comments for Monday Meeting" and "Special Housing
        Authority and Memo" on Jul 13 2026, when only Special City Council met.
        Special documents go to the special City Council meeting and the others
        to the regular one. Without that meeting, they go to the regular
        meeting, or to the special one if it's the only one that day. Closed
        Session documents aren't attached to City Council meetings.
        """
        council = [
            m for m in meetings if self._parse_body(m["title"]) == "city council"
        ]
        regular = [m for m in council if not self._is_special_meeting(m["title"])]
        special = [m for m in council if self._is_special_meeting(m["title"])]
        council_bodies = [
            "city council",
            "housing authority",
            "public facilities financing authority",
        ]
        for key, links in self.document_links.items():
            body, key_date, is_special = key
            if key_date != date_obj or key in used_keys or body not in council_bodies:
                continue
            targets = (special if is_special else regular) or regular or special
            for meeting in targets:
                # Keep the video link last
                videos = [link for link in meeting["links"] if link["title"] == "Video"]
                others = [link for link in meeting["links"] if link["title"] != "Video"]
                meeting["links"] = others + links + videos

    def _parse_status(self, meeting):
        """
        "Adjourned" in a calendar title means the meeting was called off, with an
        adjournment memo in place of an agenda, so it's cancelled.
        """
        if ADJOURNED_RE.search(meeting["title"]):
            return CANCELLED
        return self._get_status(meeting)

    def _parse_id(self, meeting):
        if meeting["start"] < self.stable_id_start:
            return self._get_id(meeting)
        title = ADJOURNED_RE.sub(" ", self._normalize_title(meeting["title"]))
        return self._get_id({"title": title, "start": meeting["start"]})

    def _parse_date(self, day):
        """Parse the calendar date from the day element, or None if it's missing."""
        date_str = day.css(".calendar-view-day__number::attr('datetime')").get("")
        try:
            return datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            self.logger.warning(f"Failed to parse date: {date_str}")
            return None

    def _parse_classification(self, title):
        """Parse classification from title."""
        clean_title = title.lower()
        if "council" in clean_title:
            return CITY_COUNCIL
        if "committee" in clean_title or "authority" in clean_title:
            return COMMITTEE
        return NOT_CLASSIFIED

    def _parse_start(self, date_obj, event):
        """Parse start datetime as a naive datetime object, or None if the time is
        missing."""
        time_str = event.css("span.fine-print::text").get("").strip()
        try:
            time_obj = datetime.strptime(time_str, "%I:%M %p").time()
        except ValueError:
            return None
        return datetime.combine(date_obj, time_obj)

    def _normalize_title(self, title):
        return " ".join(title.lower().replace("&", "and").split())

    def _is_special_meeting(self, title):
        return "special" in title.lower()

    def _parse_body(self, title):
        """Find the body a meeting or document title belongs to."""
        clean_title = self._normalize_title(title)
        bodies = list(self.video_view_ids) + self.other_bodies
        matches = [name for name in bodies if name in clean_title]
        if not matches:
            return None
        # Prefer the most specific body, e.g. a committee over "city council".
        # City Council documents name every body as "... City Council", e.g.
        # "Housing Authority City Council".
        return max(matches, key=len)

    def _parse_view_id(self, title):
        """Find the Granicus view_id of the body a meeting title belongs to."""
        return self.video_view_ids.get(self._parse_body(title))

    def _document_keys(self, date_obj, body, is_special, special_bodies=()):
        """
        Keys of the document links a meeting gets. A special meeting can be
        listed on the calendar under the body's regular name, e.g. "City
        Council" on Nov 9 2026, so special documents and video go to the
        regular meeting when no special one is listed that day.
        """
        keys = [(body, date_obj, is_special)]
        if not is_special and body not in special_bodies:
            keys.append((body, date_obj, True))
        return keys

    def _parse_links(self, date_obj, title, special_bodies=()):
        """
        Parse document and video links. The calendar's own links aren't used:
        they're mostly general pages, like the OnBase home page, and the ones
        to a single meeting are also found by the documents search.
        special_bodies are the bodies with a special meeting listed that day.
        """
        body = self._parse_body(title)
        view_id = self._parse_view_id(title)
        is_special = self._is_special_meeting(title)
        links = []
        for key in self._document_keys(date_obj, body, is_special, special_bodies):
            links += self.document_links.get(key, [])
        use_special = not is_special and body not in special_bodies
        # City Council can meet twice on the same day under one clip, so all
        # meetings of a body on a date share it
        video_keys = [(view_id, date_obj, is_special)]
        if use_special:
            video_keys.append((view_id, date_obj, True))
        for key in video_keys:
            video_link = self.video_links.get(key)
            if video_link:
                links.append({"href": video_link, "title": "Video"})
        return links

    def _parse_source(self, response):
        """Parse or generate source."""
        return response.url
