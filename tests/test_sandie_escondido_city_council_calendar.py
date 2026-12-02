"""
Tests of the City Council meetings' end times and sources, which come from the
calendar event at the same start
"""

from datetime import datetime
from os.path import dirname, join
from unittest.mock import Mock

import pytest
from city_scrapers_core.items import Meeting
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy.http import HtmlResponse

from city_scrapers.spiders.sandie_escondido_city import (
    SandieEscondidoCityCityCouncilSpider,
)

BASE_URL = "https://escondido-ca.municodemeetings.com"
CALENDAR_URL = "https://ca-escondido.civicplus.com"

# City Meetings from 09/01/2026 to 12/31/2026, with past events
calendar_response = file_response(
    join(dirname(__file__), "files", "sandie_escondido_city_council_calendar.html"),
    url=(
        f"{CALENDAR_URL}/calendar.aspx?Keywords=&startDate=09%2F01%2F2026"
        "&enddate=12%2F31%2F2026&CID=30&showPastEvents=true"
    ),
)


@pytest.fixture
def spider():
    """A spider that has parsed the calendar"""
    spider = SandieEscondidoCityCityCouncilSpider()
    with freeze_time("2026-12-02 12:00"):
        (spider.portal_request,) = list(
            spider._parse_calendar_events(calendar_response)
        )
    return spider


def _parse_row(spider, title, date, href="/bc-citycouncil/page/council-meeting-1"):
    body = f"""
    <table><tbody><tr>
      <td><span class="date-display-single" content="{date}"></span></td>
      <td class="views-field views-field-title">{title}</td>
      <td class="views-field views-field-view-node"><a href="{href}">View</a></td>
    </tr></tbody></table>
    """
    response = HtmlResponse(url=f"{BASE_URL}/", body=body, encoding="utf-8")
    with freeze_time("2026-12-02 12:00"):
        return [item for item in spider.parse(response) if isinstance(item, Meeting)]


@freeze_time("2026-12-02 12:00")
def test_calendar_requested_first():
    """The calendar is requested before the portal, from the start of the lookback"""
    spider = SandieEscondidoCityCityCouncilSpider()
    (request,) = list(spider.start_requests())
    assert request.url == (
        f"{CALENDAR_URL}/calendar.aspx?Keywords="
        "&startDate=12%2F03%2F2023&enddate=12%2F02%2F2027&CID=30"
        "&showPastEvents=true"
    )
    assert request.callback == spider._parse_calendar_events
    assert request.headers["User-Agent"] == spider.calendar_user_agent.encode()


def test_portal_requested_after_calendar(spider):
    assert spider.portal_request.url.startswith(f"{BASE_URL}/?field_microsite_tid=2&")
    assert spider.portal_request.callback is None


@freeze_time("2026-12-02 12:00")
def test_portal_requested_if_calendar_fails():
    spider = SandieEscondidoCityCityCouncilSpider()
    (calendar_request,) = list(spider.start_requests())
    failure = Mock(request=calendar_request, value=Exception("timeout"))
    (request,) = list(spider._handle_calendar_error(failure))
    assert request.url.startswith(f"{BASE_URL}/?field_microsite_tid=2&")
    assert spider.calendar_events == {}


def test_calendar_events(spider):
    # 11 City Council meetings, not the "Community Public Forum - Councilmember"
    assert len(spider.calendar_events) == 11
    assert spider.calendar_events[datetime(2026, 12, 16, 17, 0)] == {
        "source": f"{CALENDAR_URL}/Calendar.aspx?EID=1055",
        "end": datetime(2026, 12, 16, 20, 0),
    }
    # "Special City Council Meeting" from 3:00 PM to 4:00 PM
    assert spider.calendar_events[datetime(2026, 9, 10, 15, 0)] == {
        "source": f"{CALENDAR_URL}/Calendar.aspx?EID=1096",
        "end": datetime(2026, 9, 10, 16, 0),
    }


def test_meeting_and_closed_session_use_calendar(spider):
    regular, closed = _parse_row(
        spider, "Council Meeting (Closed Session 4:00 PM)", "2026-12-16T17:00:00-08:00"
    )
    source = f"{CALENDAR_URL}/Calendar.aspx?EID=1055"
    assert (regular["start"], regular["end"], regular["source"]) == (
        datetime(2026, 12, 16, 17, 0),
        datetime(2026, 12, 16, 20, 0),
        source,
    )
    # The calendar event's details list the closed session at 4:00 PM, and it
    # ends when the regular meeting starts
    assert (closed["start"], closed["end"], closed["source"]) == (
        datetime(2026, 12, 16, 16, 0),
        datetime(2026, 12, 16, 17, 0),
        source,
    )


def test_ids_unchanged(spider):
    regular, closed = _parse_row(
        spider, "Council Meeting (Closed Session 4:00 PM)", "2026-12-16T17:00:00-08:00"
    )
    assert regular["id"] == (
        "sandie_escondido_city_council/202612161700/x/council_meeting"
    )
    assert closed["id"] == (
        "sandie_escondido_city_council/202612161600/x/council_meeting_closed_session_"
    )


def test_meeting_not_in_calendar(spider):
    """A meeting without a calendar event keeps its portal source and no end"""
    regular, closed = _parse_row(
        spider,
        "Council Meeting (Closed Session 4:00 PM)",
        "2026-10-21T17:00:00-07:00",
        href="/bc-citycouncil/page/council-meeting-2",
    )
    assert regular["end"] is None
    assert regular["source"] == f"{BASE_URL}/bc-citycouncil/page/council-meeting-2"
    assert closed["end"] == datetime(2026, 10, 21, 17, 0)
    assert closed["source"] == f"{BASE_URL}/bc-citycouncil/page/council-meeting-2"


def test_closed_session_only_row_ignores_calendar(spider):
    """
    A row that's only a closed session doesn't use a calendar event at its
    start, as the calendar lists the regular meeting at the closed session's
    start on some days, e.g. 04/10/2024 at 4:00 PM
    """
    (meeting,) = _parse_row(
        spider, "Closed Session Council Meeting", "2026-12-16T17:00:00-08:00"
    )
    assert meeting["end"] is None
    assert meeting["source"].startswith(BASE_URL)


def _calendar_event(date_text, start="2024-04-10T16:00:00"):
    body = f"""
    <div id="CID30"><ol><li>
      <h3><a href="/Calendar.aspx?EID=1&amp;month=4">City Council Meeting</a></h3>
      <div class="subHeader"><div class="date">{date_text}</div></div>
      <div itemscope><span itemprop="name">City Council Meeting</span>
      <span itemprop="startDate">{start}</span></div>
    </li></ol></div>
    """
    response = HtmlResponse(url=f"{CALENDAR_URL}/calendar.aspx", body=body.encode())
    spider = SandieEscondidoCityCityCouncilSpider()
    with freeze_time("2026-12-02"):
        list(spider._parse_calendar_events(response))
    return spider.calendar_events[datetime.fromisoformat(start)]


@pytest.mark.parametrize(
    "date_text,end",
    [
        ("April&nbsp;10,&nbsp;2024,&nbsp;4:00 PM", None),
        (
            "May&nbsp;15,&nbsp;2024,&nbsp;4:00 PM&thinsp;-&thinsp;8:00 PM",
            datetime(2024, 4, 10, 20, 0),
        ),
        # An end before the start isn't used
        ("April 10, 2024, 4:00 PM - 1:00 AM", None),
    ],
)
def test_calendar_end(date_text, end):
    event = _calendar_event(date_text)
    assert event["end"] == end
    assert event["source"] == f"{CALENDAR_URL}/Calendar.aspx?EID=1"
