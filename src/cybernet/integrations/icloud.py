"""iCloud Calendar over CalDAV: events for a date range, read-only.

Apple has no REST calendar API, so this signs in to caldav.icloud.com with the
Apple ID and an app-specific password (account.apple.com > Sign-In and Security >
App-Specific Passwords). The password is stored encrypted as `icloud_app_password`
and can be revoked at Apple without touching the Apple ID password. Nothing here
writes to the calendar.

Beyond the standard iCalendar fields, two Apple extras are read:
  * calendar colour  - the CalDAV property {http://apple.com/ns/ical/}calendar-color,
                       set per calendar in Calendar.app ("#RRGGBBAA").
  * travel time      - X-APPLE-TRAVEL-DURATION on the event (Calendar.app's
                       "Travel Time" pop-up), e.g. PT45M. From it we derive
                       `leave_by`: the moment you need to be out the door.
"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any

import caldav
from caldav.elements import ical
from icalendar import vDuration

from .. import spend
from ..core import App

log = logging.getLogger(__name__)

LABEL = "icloud"


class ICloudCalendar:
	def __init__(self, app: App):
		self.app = app

	@property
	def configured(self) -> bool:
		cfg = self.app.config.icloud
		return cfg.enabled and bool(cfg.username) and bool(self.app.secret("icloud_app_password"))

	def _calendars(self) -> list[Any]:
		cfg = self.app.config.icloud
		password = self.app.secret("icloud_app_password")
		if not cfg.username or not password:
			raise RuntimeError("iCloud Apple ID or app-specific password is not set")
		client = caldav.DAVClient(url=cfg.url, username=cfg.username, password=password, timeout=20)
		cals = client.principal().calendars()
		if cfg.calendars:
			wanted = {c.strip().lower() for c in cfg.calendars}
			cals = [c for c in cals if (_name(c) or "").lower() in wanted]
		return cals

	def _events_sync(self, start: datetime, end: datetime) -> list[dict]:
		"""Every event overlapping [start, end), recurring ones expanded, sorted by time."""
		tz = spend.tz(self.app)
		out = []
		for cal in self._calendars():
			# One PROPFIND per calendar for its colour; cheap next to the REPORT below.
			name, color = _name(cal), _color(cal)
			for ev in cal.search(start=start, end=end, event=True, expand=True):
				out.append(_event(ev.icalendar_component, name, tz, color))
		# All-day first within a day, then by start time.
		out.sort(key=lambda e: (e["date"], not e["all_day"], e["start"]))
		return out

	def _names_sync(self) -> list[str]:
		return [_name(c) or "?" for c in self._calendars()]

	def _day_start(self, offset_days: int = 0) -> datetime:
		"""Local midnight `offset_days` from today, in the configured timezone."""
		tz = spend.tz(self.app)
		today = datetime.now(tz).date() + timedelta(days=offset_days)
		return datetime.combine(today, time.min, tzinfo=tz)

	async def events(self, start: datetime, end: datetime) -> list[dict]:
		"""Raw range read. Raises on failure, so a collector can keep its last good cache."""
		return await asyncio.to_thread(self._events_sync, start, end)

	async def upcoming(self, days: int = 30) -> list[dict]:
		"""Today through `days` days ahead (the collector's cache window). Raises on failure."""
		start = self._day_start()
		return await self.events(start, start + timedelta(days=days))

	async def today(self) -> list[dict]:
		"""Today's events, never raising: errors come back as one {"error": ...} row."""
		if self.app.demo and not self.app.config.icloud.enabled:
			return [
				{
					"account": LABEL,
					"calendar": "Home",
					"color": "#63DA38",
					"subject": "Pick up grocery order",
					"date": self._day_start().date().isoformat(),
					"end_date": None,
					"start": "17:30",
					"end": "18:00",
					"all_day": False,
					"location": None,
					"uid": "demo-grocery",
					"start_ts": None,
					"travel_min": None,
					"leave_by": None,
					"leave_ts": None,
				}
			]
		start = self._day_start()
		try:
			return await self.events(start, start + timedelta(days=1))
		except Exception as exc:  # noqa: BLE001 - a failed iCloud read must not hide the other calendars
			log.warning("iCloud calendar read failed: %s", exc)
			return [{"account": LABEL, "error": f"{type(exc).__name__}: {exc}"}]

	async def test(self) -> dict:
		"""Sign in, list the calendars and count today's events (for the console's Test button)."""
		start = self._day_start()
		try:
			names = await asyncio.to_thread(self._names_sync)
			events = await self.events(start, start + timedelta(days=1))
		except KeyError as exc:  # the test route treats KeyError as "no such target"
			raise RuntimeError(f"unexpected CalDAV response: {exc}") from exc
		return {"calendars": names, "events_today": len(events)}


def _name(cal: Any) -> str | None:
	try:
		return cal.get_display_name()
	except Exception:  # noqa: BLE001 - some calendars have no display name
		return getattr(cal, "name", None)


def _color(cal: Any) -> str | None:
	"""Calendar.app colour as "#RRGGBB" (Apple stores "#RRGGBBAA"; alpha is always FF)."""
	try:
		raw = cal.get_property(ical.CalendarColor())
	except Exception:  # noqa: BLE001 - shared/subscribed calendars may not expose a colour
		return None
	raw = (raw or "").strip()
	if len(raw) in (7, 9) and raw.startswith("#"):
		return raw[:7].upper()
	return None


def _travel(vevent: Any) -> timedelta | None:
	"""X-APPLE-TRAVEL-DURATION as a timedelta, or None.

	icalendar hands it back two ways: parsed (vDDDTypes with .dt) when Apple wrote
	VALUE=DURATION, or as raw text ("PT45M") otherwise. Accept both.
	"""
	prop = vevent.get("X-APPLE-TRAVEL-DURATION")
	if prop is None:
		return None
	value = getattr(prop, "dt", None)
	if not isinstance(value, timedelta):
		try:
			value = vDuration.from_ical(str(prop).strip())
		except Exception:  # noqa: BLE001 - malformed extension: ignore travel, keep the event
			return None
	return value if value > timedelta(0) else None


def _event(vevent: Any, calendar: str | None, tz, color: str | None = None) -> dict:
	"""One expanded VEVENT as a flat dict.

	`start`/`end` stay "HH:MM" local strings (the shape GraphClient.today() also
	returns, which the agent's calendar_today tool merges). The extra keys support
	the 30-day cache and reminders:
	  date / end_date   local day(s) the event falls on (end_date only for multi-day all-day)
	  start_ts/end_ts   epoch seconds of start and end (None for all-day; end_ts None if open)
	  travel_min        Calendar.app travel time in minutes (None if not set)
	  leave_by/leave_ts start minus travel; None when there is no travel time
	  uid               iCalendar UID; with start_ts it identifies one occurrence
	"""
	start = vevent.get("dtstart").dt if vevent.get("dtstart") else None
	end = vevent.get("dtend").dt if vevent.get("dtend") else None
	if end is None and start is not None and vevent.get("duration"):
		# RFC 5545 allows DURATION instead of DTEND; some clients write it that way.
		end = start + vevent.get("duration").dt
	all_day = isinstance(start, date) and not isinstance(start, datetime)

	start_local, end_local = _local(start, tz), _local(end, tz)
	travel = None if all_day else _travel(vevent)
	leave = start_local - travel if (start_local and travel) else None

	if all_day:
		day = start
		# DTEND is exclusive for all-day events: a one-day event ends the next day.
		last = (end - timedelta(days=1)) if isinstance(end, date) and end > start else start
		end_date = last.isoformat() if last != start else None
	else:
		day = start_local.date() if start_local else None
		end_date = None

	return {
		"account": LABEL,
		"calendar": calendar,
		"color": color,
		"subject": str(vevent.get("summary") or ""),
		"date": day.isoformat() if day else "",
		"end_date": end_date,
		"start": "" if all_day else _hhmm(start, tz),
		"end": "" if all_day else _hhmm(end, tz),
		"all_day": all_day,
		"location": str(vevent.get("location")) if vevent.get("location") else None,
		"uid": str(vevent.get("uid") or "") or None,
		"start_ts": start_local.timestamp() if start_local else None,
		"end_ts": end_local.timestamp() if end_local else None,
		"travel_min": int(travel.total_seconds() // 60) if travel else None,
		"leave_by": leave.strftime("%H:%M") if leave else None,
		"leave_ts": leave.timestamp() if leave else None,
	}


def _local(value: Any, tz) -> datetime | None:
	"""A timed DTSTART/DTEND as an aware local datetime; floating times are taken as local."""
	if not isinstance(value, datetime):
		return None
	if value.tzinfo is None:
		return value.replace(tzinfo=tz)
	return value.astimezone(tz)


def _hhmm(value: Any, tz) -> str:
	local = _local(value, tz)
	return local.strftime("%H:%M") if local else ""
