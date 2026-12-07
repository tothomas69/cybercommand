from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import icalendar

from cybernet.agents.tools import ToolKit
from cybernet.gateway import Gateway
from cybernet.integrations import icloud as icloud_mod
from cybernet.integrations.icloud import ICloudCalendar, _color, _event

from .conftest import set_cfg

LOCAL = ZoneInfo("America/New_York")


def vevent(summary, start, end=None, location=None, travel=None, uid=None):
	ev = icalendar.Event()
	ev.add("summary", summary)
	ev.add("dtstart", start)
	if end is not None:
		ev.add("dtend", end)
	if location:
		ev.add("location", location)
	if travel:  # raw text, as icalendar returns it when VALUE=DURATION is missing
		ev.add("X-APPLE-TRAVEL-DURATION", travel)
	if uid:
		ev.add("uid", uid)
	return ev


def test_timed_event_converts_to_local_time():
	start = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
	out = _event(vevent("Dentist", start, start + timedelta(minutes=45), "Main St"), "Home", LOCAL)
	assert out == {
		"account": "icloud",
		"calendar": "Home",
		"color": None,
		"subject": "Dentist",
		"date": "2026-11-03",
		"end_date": None,
		"start": "09:00",
		"end": "09:45",
		"all_day": False,
		"location": "Main St",
		"uid": None,
		"start_ts": start.timestamp(),
		"end_ts": (start + timedelta(minutes=45)).timestamp(),
		"travel_min": None,
		"leave_by": None,
		"leave_ts": None,
	}


def test_travel_time_gives_leave_by_raw_text():
	start = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)  # 10:00 New York
	out = _event(vevent("Dentist appointment", start, travel="PT45M"), "Alex", LOCAL, "#1BADF8")
	assert out["travel_min"] == 45 and out["leave_by"] == "09:15"
	assert out["leave_ts"] == (start - timedelta(minutes=45)).timestamp()
	assert out["color"] == "#1BADF8"


def test_travel_time_parsed_from_real_apple_ics():
	# Exactly how Calendar.app writes it: VALUE=DURATION makes icalendar return a timedelta.
	ics = (
		"BEGIN:VEVENT\r\nUID:va-1\r\nSUMMARY:VA\r\nDTSTART:20261110T150000Z\r\n"
		"X-APPLE-TRAVEL-DURATION;VALUE=DURATION:PT1H10M\r\nEND:VEVENT\r\n"
	)
	out = _event(icalendar.Event.from_ical(ics), "Alex", LOCAL)
	assert out["travel_min"] == 70 and out["leave_by"] == "08:50" and out["uid"] == "va-1"


def test_duration_instead_of_dtend():
	start = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
	ev = vevent("Call", start)
	ev.add("duration", timedelta(minutes=30))
	out = _event(ev, None, LOCAL)
	assert out["end"] == "10:30" and out["end_ts"] == (start + timedelta(minutes=30)).timestamp()


def test_bad_or_zero_travel_is_ignored():
	start = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)
	assert _event(vevent("x", start, travel="soon"), None, LOCAL)["travel_min"] is None
	assert _event(vevent("x", start, travel="PT0M"), None, LOCAL)["leave_by"] is None


def test_multi_day_all_day_has_end_date():
	trip = _event(vevent("Camping", date(2026, 11, 6), date(2026, 11, 9)), "Family", LOCAL)
	assert trip["date"] == "2026-11-06" and trip["end_date"] == "2026-11-08"
	one = _event(vevent("Birthday", date(2026, 11, 3), date(2026, 11, 4)), "Family", LOCAL)
	assert one["end_date"] is None and one["travel_min"] is None


def test_color_normalised_from_apple_rgba():
	class C:
		def __init__(self, v):
			self.v = v

		def get_property(self, prop):
			if isinstance(self.v, Exception):
				raise self.v
			return self.v

	assert _color(C("#1badf8ff")) == "#1BADF8"
	assert _color(C("#63DA38")) == "#63DA38"
	assert _color(C("blue")) is None and _color(C(None)) is None
	assert _color(C(RuntimeError("403"))) is None


def test_all_day_and_floating_events():
	all_day = _event(vevent("Birthday", date(2026, 11, 3), date(2026, 11, 4)), "Family", LOCAL)
	assert all_day["all_day"] is True and all_day["start"] == "" and all_day["end"] == ""
	floating = _event(vevent("Call", datetime(2026, 11, 3, 16, 30)), None, LOCAL)
	assert floating["start"] == "16:30" and floating["end"] == ""


class FakeCal:
	def __init__(self, name, events, color="#FF2968FF"):
		self.name, self.events, self.searches, self.color = name, events, [], color

	def get_display_name(self):
		return self.name

	def get_property(self, prop):
		return self.color

	def search(self, **kw):
		self.searches.append(kw)
		return [type("Obj", (), {"icalendar_component": e})() for e in self.events]


def fake_server(monkeypatch, cals):
	class Principal:
		def calendars(self):
			return cals

	class Client:
		def __init__(self, **kw):
			self.kw = kw

		def principal(self):
			return Principal()

	monkeypatch.setattr(icloud_mod.caldav, "DAVClient", Client)


def connect(app, **cfg):
	set_cfg(app, "icloud", enabled=True, username="me@icloud.com", **cfg)
	app.vault.set("icloud_app_password", "abcd-efgh-ijkl-mnop", actor="test")


async def test_today_reads_chosen_calendars_sorted(app, monkeypatch):
	set_cfg(app, "general", timezone="America/New_York")
	now = datetime.now(LOCAL).replace(minute=0, second=0, microsecond=0)
	home = FakeCal(
		"Home", [vevent("Late", now.replace(hour=18)), vevent("Early", now.replace(hour=8))]
	)
	work = FakeCal("Work", [vevent("Hidden", now.replace(hour=9))])
	fake_server(monkeypatch, [home, work])
	connect(app, calendars=["home"])

	events = await ICloudCalendar(app).today()
	assert [e["subject"] for e in events] == ["Early", "Late"]
	assert home.searches[0]["expand"] is True and home.searches[0]["event"] is True
	assert work.searches == []


async def test_upcoming_spans_30_days_sorted_with_colors(app, monkeypatch):
	set_cfg(app, "general", timezone="America/New_York")
	today = datetime.now(LOCAL).replace(hour=9, minute=0, second=0, microsecond=0)
	home = FakeCal(
		"Home",
		[vevent("Later", today + timedelta(days=3)), vevent("Soon", today)],
		color="#63da38ff",
	)
	fake_server(monkeypatch, [home])
	connect(app)

	events = await ICloudCalendar(app).upcoming(30)
	assert [e["subject"] for e in events] == ["Soon", "Later"]
	assert all(e["color"] == "#63DA38" for e in events)
	q = home.searches[0]
	assert q["end"] - q["start"] == timedelta(days=30) and q["start"].hour == 0


async def test_upcoming_raises_so_collector_keeps_cache(app, monkeypatch):
	class Boom:
		def __init__(self, **kw):
			raise ConnectionError("no route")

	monkeypatch.setattr(icloud_mod.caldav, "DAVClient", Boom)
	connect(app)
	try:
		await ICloudCalendar(app).upcoming()
	except ConnectionError:
		pass
	else:
		raise AssertionError("upcoming() must raise")


async def test_today_failure_is_reported_not_raised(app, monkeypatch):
	class Boom:
		def __init__(self, **kw):
			raise ConnectionError("no route")

	monkeypatch.setattr(icloud_mod.caldav, "DAVClient", Boom)
	connect(app)
	events = await ICloudCalendar(app).today()
	assert events == [{"account": "icloud", "error": "ConnectionError: no route"}]


async def test_configured_needs_apple_id_and_password(app):
	cal = ICloudCalendar(app)
	assert not cal.configured
	set_cfg(app, "icloud", enabled=True, username="me@icloud.com")
	assert not cal.configured
	app.vault.set("icloud_app_password", "x", actor="test")
	assert cal.configured


async def test_calendar_tool_merges_and_filters(app, monkeypatch):
	now = datetime.now(LOCAL)
	fake_server(monkeypatch, [FakeCal("Home", [vevent("Groceries", now)])])
	connect(app)

	class Graph:
		async def today(self, label=None):
			return [{"account": "example.com", "subject": "Standup"}]

	set_cfg(app, "graph", enabled=True)
	kit = ToolKit(app, Gateway(app), "chief", graph=Graph(), icloud=ICloudCalendar(app))
	both = await kit("calendar_today", {})
	assert "Standup" in both and "Groceries" in both
	only_icloud = await kit("calendar_today", {"account": "icloud"})
	assert "Groceries" in only_icloud and "Standup" not in only_icloud
	only_work = await kit("calendar_today", {"account": "example.com"})
	assert "Standup" in only_work and "Groceries" not in only_work


async def test_calendar_tool_without_any_calendar(app):
	set_cfg(app, "general", demo_mode=False)
	kit = ToolKit(app, Gateway(app), "chief", icloud=ICloudCalendar(app))
	assert await kit("calendar_today", {}) == "Calendar is not connected."
