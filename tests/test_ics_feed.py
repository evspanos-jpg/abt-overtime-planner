"""Calendar feed parsing and the /gcal/ics-pull endpoint."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as planner  # noqa: E402
from ics_feed import parse_feed  # noqa: E402

FEB = ("2027-02-01T05:00:00.000Z", "2027-03-01T05:00:00.000Z")  # Feb 2027, New York
SECRET = "https://calendar.google.com/calendar/ical/x/private-SECRET/basic.ics"


def cal(*events, head=""):
    body = "".join(f"BEGIN:VEVENT\n{e}\nEND:VEVENT\n" for e in events)
    return f"BEGIN:VCALENDAR\n{head}{body}END:VCALENDAR\n"


def starts(events):
    return sorted(e["start"]["dateTime"] for e in events)


def test_evening_event_on_last_day_is_kept_and_first_of_next_month_is_not():
    # 8 PM on Feb 28 in New York is already March 1 in UTC.
    late = "UID:a\nDTSTART:20270301T010000Z\nDTEND:20270301T020000Z\nSUMMARY:Late"
    march = "UID:b\nDTSTART:20270301T150000Z\nDTEND:20270301T160000Z\nSUMMARY:March"
    assert [e["summary"] for e in parse_feed(cal(late, march), *FEB)] == ["Late"]


def test_weekly_series_with_exception_and_moved_occurrence():
    series = (
        "UID:s\nDTSTART;TZID=America/New_York:20270201T110000\n"
        "DTEND;TZID=America/New_York:20270201T120000\nRRULE:FREQ=WEEKLY;UNTIL=20270222T160000Z\n"
        "EXDATE;TZID=America/New_York:20270208T110000\nSUMMARY:Swan Lake"
    )
    moved = (
        "UID:s\nRECURRENCE-ID;TZID=America/New_York:20270215T110000\n"
        "DTSTART;TZID=America/New_York:20270215T140000\n"
        "DTEND;TZID=America/New_York:20270215T150000\nSUMMARY:Swan Lake"
    )
    events = parse_feed(cal(series, moved), *FEB)
    assert starts(events) == [
        "2027-02-01T16:00:00Z", "2027-02-15T19:00:00Z", "2027-02-22T16:00:00Z"]
    assert len({e["id"] for e in events}) == 3


def test_series_keeps_local_time_across_dst():
    series = (
        "UID:s\nDTSTART;TZID=Eastern Standard Time:20270308T110000\n"
        "DTEND;TZID=Eastern Standard Time:20270308T120000\nRRULE:FREQ=WEEKLY;COUNT=2\nSUMMARY:X"
    )
    assert starts(parse_feed(cal(series))) == ["2027-03-08T16:00:00Z", "2027-03-15T15:00:00Z"]


def test_cancelled_event_is_dropped():
    assert parse_feed(cal("UID:c\nSTATUS:CANCELLED\nDTSTART:20270210T150000Z\nSUMMARY:X"), *FEB) == []


def test_reminder_does_not_replace_description_and_duration_is_used():
    event = (
        "UID:r\nDTSTART:20270210T150000Z\nDURATION:PT1H30M\nSUMMARY:Copp\u00e9lia\\, Act I\n"
        "DESCRIPTION:Pianist: Spanos\nBEGIN:VALARM\nTRIGGER:-PT10M\n"
        "DESCRIPTION:This is an event reminder\nEND:VALARM"
    )
    [result] = parse_feed(cal(event), *FEB)
    assert result["description"] == "Pianist: Spanos"
    assert result["summary"] == "Copp\u00e9lia, Act I"
    assert result["end"]["dateTime"] == "2027-02-10T16:30:00Z"


def test_all_day_events_are_skipped():
    assert parse_feed(cal("UID:d\nDTSTART;VALUE=DATE:20270210\nSUMMARY:Tour"), *FEB) == []


class FakeResponse:
    def __init__(self, body=b"", location=None, error=None):
        self.body, self.error = body, error
        self.is_redirect = bool(location)
        self.headers = {"Location": location} if location else {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.error:
            raise self.error

    def iter_content(self, size):
        yield self.body


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(planner, "PASSWORD", "")
    return planner.app.test_client()


def test_secret_url_is_refused_in_query_string(client):
    assert client.get("/gcal/ics-pull", query_string={"url": SECRET}).status_code == 405


def test_pull_decodes_utf8_without_charset(client, monkeypatch):
    body = cal("UID:u\nDTSTART:20270210T150000Z\nSUMMARY:La Bayad\u00e8re", head="X-WR-CALNAME:Spanos Rehea\r\n rsal schedule \r\n").encode()
    monkeypatch.setattr(planner.http_requests, "get", lambda *a, **k: FakeResponse(body))
    data = client.post("/gcal/ics-pull", json={"url": SECRET, "start": FEB[0], "end": FEB[1]}).json
    assert data["events"][0]["summary"] == "La Bayad\u00e8re"
    assert data["calendar"] == "Spanos Rehearsal schedule"


def test_redirect_to_unlisted_host_is_blocked(client, monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResponse(location="http://169.254.169.254/latest")

    monkeypatch.setattr(planner.http_requests, "get", fake_get)
    assert client.post("/gcal/ics-pull", json={"url": SECRET}).status_code == 400
    assert calls == [SECRET]


def test_failed_pull_does_not_log_the_secret(client, monkeypatch, caplog):
    error = planner.http_requests.exceptions.HTTPError(f"404 for url: {SECRET}")
    monkeypatch.setattr(planner.http_requests, "get", lambda *a, **k: FakeResponse(error=error))
    assert client.post("/gcal/ics-pull", json={"url": SECRET}).status_code == 502
    assert "SECRET" not in caplog.text


def test_non_calendar_response_and_bad_body(client, monkeypatch):
    monkeypatch.setattr(planner.http_requests, "get", lambda *a, **k: FakeResponse(b"<html>"))
    assert client.post("/gcal/ics-pull", json={"url": SECRET}).status_code == 502
    assert client.post("/gcal/ics-pull", data="nope").status_code == 400
