"""Calendar cache: collector, readable colours, day filtering, snapshot and agent tools."""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from cybernet.agents.tools import ToolKit
from cybernet.collectors import calendar as cache
from cybernet.collectors.calendar import CalendarCollector, contrast, readable
from cybernet.gateway import Gateway
from cybernet.integrations.icloud import ICloudCalendar
from cybernet.snapshot import build

from .conftest import set_cfg

LOCAL = ZoneInfo("America/New_York")


def ev(subject, day, start="09:00", **extra):
	return {
		"account": "icloud",
		"calendar": "Family",
		"color": "#1D3B8F",
		"subject": subject,
		"date": day.isoformat(),
		"end_date": None,
		"start": start,
		"end": "",
		"all_day": False,
		"location": None,
		"uid": subject,
		"start_ts": None,
		"travel_min": None,
		"leave_by": None,
		"leave_ts": None,
	} | extra


class FakeICloud:
	"""Stands in for ICloudCalendar: configured, returns canned events or raises."""

	configured = True

	def __init__(self, events=None, error=None):
		self.events, self.error, self.calls = events or [], error, []

	async def upcoming(self, days=30):
		self.calls.append(days)
		if self.error:
			raise self.error
		return [dict(e) for e in self.events]


def today():
	return datetime.now(LOCAL).date()


def connect(app):
	set_cfg(app, "general", timezone="America/New_York")
	set_cfg(app, "icloud", enabled=True, username="me@icloud.com")
	app.vault.set("icloud_app_password", "abcd-efgh-ijkl-mnop", actor="test")


# ---- colour ----


def test_readable_lightens_dark_colours_and_keeps_hue():
	navy = "#1D3B8F"  # dark blue: unreadable on the HUD as-is
	assert contrast(navy, cache.HUD_BACKGROUND) < cache.READABLE
	out = readable(navy)
	assert contrast(out, cache.HUD_BACKGROUND) >= cache.READABLE
	r, g, b = (int(out[i : i + 2], 16) for i in (1, 3, 5))
	assert b > r and b > g  # still blue, not grey


def test_readable_leaves_bright_colours_alone_and_rejects_junk():
	assert readable("#63DA38") == "#63DA38"
	assert readable("#000000") is not None
	assert readable(None) is None and readable("blue") is None and readable("#GGGGGG") is None


# ---- day filtering ----


def test_on_day_and_between_handle_multi_day_all_day():
	d = date(2026, 11, 6)
	trip = ev("Camping", d, all_day=True, end_date="2026-11-08", start="")
	assert cache.on_day(trip, date(2026, 11, 7)) and not cache.on_day(trip, date(2026, 11, 9))
	evs = [trip, ev("Later", date(2026, 11, 20))]
	assert [e["subject"] for e in cache.between(evs, date(2026, 11, 8), date(2026, 11, 10))] == [
		"Camping"
	]


# ---- collector ----


async def test_collector_fills_cache_with_hud_colours(app):
	connect(app)
	fake = FakeICloud([ev("Dentist", today())])
	col = CalendarCollector(app, fake)
	assert col.enabled and col.interval == 300
	assert await col.run_once()
	c = cache.cached(app)
	assert fake.calls == [30] and c["ok"] and c["days"] == 30
	assert c["events"][0]["hud_color"] == readable("#1D3B8F")


async def test_failed_refresh_keeps_last_good_copy(app):
	connect(app)
	await CalendarCollector(app, FakeICloud([ev("Dentist", today())])).run_once()
	assert not await CalendarCollector(app, FakeICloud(error=ConnectionError("down"))).run_once()
	c = cache.cached(app)
	assert [e["subject"] for e in c["events"]] == ["Dentist"]
	assert c["ok"] is False and "down" in c["error"]


async def test_collector_disabled_without_icloud(app):
	assert not CalendarCollector(app, ICloudCalendar(app)).enabled


# ---- snapshot ----


async def test_snapshot_has_today_and_tomorrow_only(app):
	connect(app)
	t = today()
	evs = [ev("Now", t), ev("Tmrw", t + timedelta(days=1)), ev("Week", t + timedelta(days=7))]
	await CalendarCollector(app, FakeICloud(evs)).run_once()
	snap = build(app)["calendar"]
	assert [e["subject"] for e in snap["today"]] == ["Now"]
	assert [e["subject"] for e in snap["tomorrow"]] == ["Tmrw"]
	assert snap["ok"] is True and snap["age_s"] >= 0
	assert snap["remind_min"] == 15
	set_cfg(app, "icloud", remind_minutes=30)
	assert build(app)["calendar"]["remind_min"] == 30


async def test_snapshot_calendar_none_when_icloud_off(app):
	assert build(app)["calendar"] is None


# ---- agent tools ----


def body(text):
	"""The JSON inside the tool's data fence."""
	return json.loads(text[text.index("{") : text.rindex("}") + 1])


async def test_calendar_upcoming_reads_window_from_cache(app):
	connect(app)
	t = today()
	evs = [
		ev("VA", t + timedelta(days=2), travel_min=70, leave_by="08:50", hud_color="#ABCDEF"),
		ev("Far", t + timedelta(days=20)),
	]
	await CalendarCollector(app, FakeICloud(evs)).run_once()
	kit = ToolKit(app, Gateway(app), "chief", icloud=ICloudCalendar(app))

	week = body(await kit("calendar_upcoming", {"days": 7}))
	assert [e["subject"] for e in week["events"]] == ["VA"]
	va = week["events"][0]
	assert va["travel_min"] == 70 and va["leave_by"] == "08:50"
	assert "hud_color" not in va and "start_ts" not in va  # HUD plumbing stays out
	month = body(await kit("calendar_upcoming", {"days": 99}))  # clamped to the cache window
	assert month["days"] == 30 and len(month["events"]) == 2


async def test_calendar_upcoming_before_first_fill(app):
	connect(app)
	kit = ToolKit(app, Gateway(app), "chief", icloud=ICloudCalendar(app))
	assert "not filled yet" in await kit("calendar_upcoming", {})


async def test_calendar_today_prefers_cache(app, monkeypatch):
	connect(app)
	await CalendarCollector(app, FakeICloud([ev("Cached", today())])).run_once()
	icloud = ICloudCalendar(app)

	async def live():
		raise AssertionError("should not hit CalDAV when the cache is filled")

	monkeypatch.setattr(icloud, "today", live)
	kit = ToolKit(app, Gateway(app), "chief", icloud=icloud)
	assert "Cached" in await kit("calendar_today", {"account": "icloud"})
