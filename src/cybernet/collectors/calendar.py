"""iCloud calendar cache: the next N days of events, refreshed on an interval.

Everything that reads the calendar (the HUD's calendar screen, the agents'
calendar tools, reminders) reads this cache instead of calling CalDAV, so:
  * the HUD never waits on Apple, and
  * when iCloud is down the last good copy keeps serving (Store.source_error
    keeps `data`), with its age so the HUD can show it as stale.
"""

from datetime import date, datetime, timedelta
from typing import Any

from .. import spend
from ..core import App
from ..integrations.icloud import ICloudCalendar
from ..store import now
from .base import Collector

NAME = "calendar"

# The HUD paints panels over #02060B with a faint cyan wash; this is roughly the
# colour text actually lands on. Calendar colours are lightened until they reach
# READABLE contrast against it (WCAG AA for normal text is 4.5:1).
HUD_BACKGROUND = "#08131D"
READABLE = 4.5


class CalendarCollector(Collector):
	name = NAME
	# Read-only and harmless, like weather: keep the family calendar live in demo mode too.
	runs_in_demo = True

	def __init__(self, app: App, icloud: ICloudCalendar):
		super().__init__(app)
		self.icloud = icloud

	@property
	def interval(self) -> int:
		return self.app.config.icloud.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.icloud.configured

	async def collect(self) -> dict[str, Any]:
		days = self.app.config.icloud.days_ahead
		# Raises on failure: the base loop records the error and the last good data stays.
		events = await self.icloud.upcoming(days)
		for e in events:
			e["hud_color"] = readable(e.get("color"))
		return {"days": days, "events": events}


# ---- reading the cache ----


def cached(app: App) -> dict[str, Any] | None:
	"""The cache row as {events, days, age_s, ok, error}, or None if never filled."""
	row = app.store.source(NAME)
	if not row or not row.get("data"):
		return None
	data = row["data"]
	return {
		"events": data.get("events") or [],
		"days": data.get("days"),
		"age_s": int(now() - (row["last_ok"] or row["ts"])),
		"ok": bool(row["ok"]),
		"error": row["error"],
	}


def on_day(event: dict, day: date) -> bool:
	"""True if the event falls on `day` (multi-day all-day events count on every day)."""
	first = event.get("date") or ""
	last = event.get("end_date") or first
	return first <= day.isoformat() <= last


def between(events: list[dict], first: date, last: date) -> list[dict]:
	"""Events touching any day in [first, last], in cache order (already sorted)."""
	lo, hi = first.isoformat(), last.isoformat()
	return [
		e
		for e in events
		if (e.get("date") or "") <= hi and (e.get("end_date") or e.get("date") or "") >= lo
	]


def local_today(app: App) -> date:
	return datetime.now(spend.tz(app)).date()


def hud_days(app: App) -> dict[str, Any] | None:
	"""Today and tomorrow for the HUD's calendar screen, or None if not set up."""
	c = cached(app)
	if c is None:
		return None
	today = local_today(app)
	tomorrow = today + timedelta(days=1)
	return {
		"today": [e for e in c["events"] if on_day(e, today)],
		"tomorrow": [e for e in c["events"] if on_day(e, tomorrow)],
		"age_s": c["age_s"],
		"ok": c["ok"],
		"error": c["error"],
		"remind_min": app.config.icloud.remind_minutes,
	}


# ---- colour ----


def _rgb(hex_color: str) -> tuple[int, int, int]:
	h = hex_color.lstrip("#")
	return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _luminance(rgb: tuple[int, int, int]) -> float:
	"""WCAG relative luminance (0 = black, 1 = white)."""

	def lin(c: int) -> float:
		s = c / 255
		return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

	r, g, b = (lin(c) for c in rgb)
	return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
	la, lb = sorted((_luminance(_rgb(a)), _luminance(_rgb(b))), reverse=True)
	return (la + 0.05) / (lb + 0.05)


def readable(color: str | None, background: str = HUD_BACKGROUND) -> str | None:
	"""The calendar colour, mixed toward white just enough to read on the HUD.

	Mixing keeps the hue (a dark purple becomes a lighter purple, not grey), and
	colours that already pass come back unchanged.
	"""
	if not color or len(color) != 7 or not color.startswith("#"):
		return None
	try:
		rgb = _rgb(color)
	except ValueError:
		return None
	for step in range(0, 101, 5):  # 0%, 5%, ... 100% toward white
		t = step / 100
		mixed = tuple(round(c + (255 - c) * t) for c in rgb)
		out = "#{:02X}{:02X}{:02X}".format(*mixed)
		if contrast(out, background) >= READABLE:
			return out
	return "#FFFFFF"
