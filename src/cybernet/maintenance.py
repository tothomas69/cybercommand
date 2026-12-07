"""Recurring maintenance reminders: homelab chores and household ones.

Tasks are lines in the console (Maintenance card), one per task:

    Name | schedule | area | link

- schedule: "every 90 days", "every 2 weeks", "every 6 months", "every 1 year",
  "first saturday of the month" (first/second/third/fourth/last + weekday),
  or "yearly 11-01" (a fixed day each year).
- area: homelab or household (shown on the request; household is the default).
- link: optional app the request links to (proxmox, portainer, sonarr, ...): names
  only, resolved from config like every other link.

When a task comes due, a request opens in the console ("Mark Done" / "Skip"), so it
also leads the daily report's "Needs your action". Done or skipped restarts the
task's clock from that moment; Friday can mark one done by voice. A task never done
counts from the day it was first seen, so adding a list doesn't open every request
at once. Nothing here touches the homelab: it only records dates.
"""

import asyncio
import calendar
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from . import spend
from .core import App
from .integrations.links import LABELS

log = logging.getLogger(__name__)

STATE_KEY = "maintenance_state"
KIND = "maintenance"
CHECK_SECONDS = 3600
WATCHDOG = "watchdog"
DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
NTH = {"first": 1, "second": 2, "third": 3, "fourth": 4, "last": -1}
UNIT_DAYS = {"day": 1, "week": 7}

_EVERY_RE = re.compile(r"^every\s+(\d+)\s+(day|week|month|year)s?$")
_NTH_RE = re.compile(
	r"^(first|second|third|fourth|last)\s+(mon|tue|wed|thu|fri|sat|sun)[a-z]*(?:\s+of\s+(?:the|each|every)\s+month|\s+monthly)?$"
)
_YEARLY_RE = re.compile(r"^yearly\s+(\d{1,2})-(\d{1,2})$")


@dataclass(frozen=True)
class Task:
	slug: str
	name: str
	schedule: str
	area: str
	link: str


def slugify(name: str) -> str:
	return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]


def check_schedule(text: str) -> str | None:
	"""None if the schedule parses, else what's wrong with it (shown in the console)."""
	s = text.strip().lower()
	if _EVERY_RE.match(s) or _NTH_RE.match(s):
		return None
	m = _YEARLY_RE.match(s)
	if m:
		try:
			date(2024, int(m[1]), int(m[2]))  # a leap year, so 02-29 is accepted
			return None
		except ValueError:
			return f"'{text}': not a real month-day"
	return (
		f"'{text}': use 'every 90 days', 'every 6 months', "
		"'first saturday of the month' or 'yearly 11-01'"
	)


def parse_line(line: str) -> Task:
	parts = [p.strip() for p in line.split("|")]
	if len(parts) < 2 or not parts[0] or not parts[1]:
		raise ValueError(f"'{line}': expected 'Name | schedule | area | link'")
	err = check_schedule(parts[1])
	if err:
		raise ValueError(err)
	area = (parts[2] if len(parts) > 2 and parts[2] else "household").lower()
	if area not in ("homelab", "household"):
		raise ValueError(f"'{line}': area must be homelab or household")
	link = (parts[3] if len(parts) > 3 else "").lower()
	if link and link not in LABELS:
		raise ValueError(f"'{line}': link must be one of {', '.join(sorted(LABELS))}")
	return Task(slugify(parts[0]), parts[0], parts[1].lower(), area, link)


def tasks(app: App) -> list[Task]:
	"""Configured tasks; a bad line is skipped (the console refuses to save one)."""
	out, seen = [], set()
	for line in app.config.maintenance.tasks:
		try:
			t = parse_line(line)
		except ValueError as exc:
			log.warning("maintenance: %s", exc)
			continue
		if t.slug not in seen:
			seen.add(t.slug)
			out.append(t)
	return out


def _add_months(d: date, n: int) -> date:
	y, m = divmod(d.month - 1 + n, 12)
	y, m = d.year + y, m + 1
	return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _nth_weekday(year: int, month: int, nth: int, weekday: int) -> date:
	days = [
		date(year, month, d)
		for d in range(1, calendar.monthrange(year, month)[1] + 1)
		if date(year, month, d).weekday() == weekday
	]
	return days[-1] if nth == -1 else days[nth - 1]


def next_due(schedule: str, since: date) -> date:
	"""First due day after `since` (the day it was last done, or first seen)."""
	s = schedule.strip().lower()
	m = _EVERY_RE.match(s)
	if m:
		n, unit = int(m[1]), m[2]
		if unit in UNIT_DAYS:
			return since + timedelta(days=n * UNIT_DAYS[unit])
		return _add_months(since, n * (12 if unit == "year" else 1))
	m = _NTH_RE.match(s)
	if m:
		nth, wd = NTH[m[1]], [d[:3] for d in DAY_NAMES].index(m[2])
		y, mo = since.year, since.month
		for _ in range(3):  # this month, else next, else the one after
			d = _nth_weekday(y, mo, nth, wd)
			if d > since:
				return d
			y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
		return d
	m = _YEARLY_RE.match(s)
	if m:
		mo, dd = int(m[1]), int(m[2])
		for y in (since.year, since.year + 1, since.year + 2, since.year + 3, since.year + 4):
			if mo == 2 and dd == 29 and not calendar.isleap(y):
				continue
			d = date(y, mo, dd)
			if d > since:
				return d
	raise ValueError(f"bad schedule: {schedule}")


def _today(app: App) -> date:
	return datetime.now(spend.tz(app)).date()


def _local_day(app: App, ts: float) -> date:
	return datetime.fromtimestamp(ts, spend.tz(app)).date()


def status(app: App) -> list[dict[str, Any]]:
	"""Every task with its last done day, next due day and days left (negative = overdue)."""
	state = app.store.get(STATE_KEY, {})
	today, out = _today(app), []
	for t in tasks(app):
		st = state.get(t.slug) or {}
		last = st.get("done")
		since = _local_day(app, last or st.get("seen") or time.time())
		due = next_due(t.schedule, since)
		out.append(
			{
				"slug": t.slug,
				"name": t.name,
				"schedule": t.schedule,
				"area": t.area,
				"link": t.link,
				"last_done": _local_day(app, last).isoformat() if last else None,
				"last_how": st.get("how"),
				"due": due.isoformat(),
				"days_left": (due - today).days,
			}
		)
	return sorted(out, key=lambda r: r["days_left"])


def find(app: App, name: str) -> Task | None:
	"""A task by slug or by (part of) its name, as spoken: 'the filter' -> HVAC filter."""
	q = slugify(name)
	ts = tasks(app)
	exact = [t for t in ts if t.slug == q]
	if exact:
		return exact[0]
	words = [w for w in q.split("-") if w and w not in ("the", "a", "my")]
	hits = [t for t in ts if words and all(w in t.slug for w in words)]
	return hits[0] if len(hits) == 1 else None


def mark(app: App, slug: str, by: str, how: str = "done") -> None:
	"""Record done (or skipped) now and close the task's open request."""
	state = app.store.get(STATE_KEY, {})
	state[slug] = {**(state.get(slug) or {}), "done": time.time(), "how": how, "by": by}
	app.store.put(STATE_KEY, state)
	for rid in app.store.pending_request_ids(f"{KIND}:{slug}"):
		app.store.resolve_request(rid, "resolved", by, f"marked {how}")
		app.bus.publish("request", id=rid)
	app.store.audit(
		actor=by, action=f"maintenance:{how}", target=slug, decision="executed", trigger=KIND
	)


def due_soon(app: App, days: int = 7) -> list[dict[str, Any]]:
	"""Tasks coming due in the next `days` days (not yet due), for the daily report."""
	return [r for r in status(app) if 0 < r["days_left"] <= days]


class Maintenance:
	"""Opens a request for each task that has come due; first sight starts its clock."""

	def __init__(self, app: App):
		self.app = app

	def check(self) -> list[str]:
		if not self.app.config.maintenance.enabled:
			return []
		state = self.app.store.get(STATE_KEY, {})
		now, changed, opened = time.time(), False, []
		for t in tasks(self.app):
			if t.slug not in state:
				state[t.slug] = {"seen": now}
				changed = True
		if changed:
			self.app.store.put(STATE_KEY, state)
		for r in status(self.app):
			if r["days_left"] > 0:
				continue
			late = -r["days_left"]
			when = "due today" if late == 0 else f"{late} day{'s' if late != 1 else ''} overdue"
			last = r["last_done"] or "never (counted from when it was added)"
			rid = self.app.store.add_request(
				KIND,
				f"Maintenance: {r['name']} ({when})",
				{
					"text": f"{r['area'].title()} · {r['schedule']} · last done {last}.\n"
					"Mark Done when it's finished, or Skip to restart the clock without doing it.",
					"task": r["slug"],
					"links": [r["link"]] if r["link"] else [],
				},
				{"action": "maintenance_done", "params": {"task": r["slug"]}},
				dedupe=f"{KIND}:{r['slug']}",
			)
			if rid:
				self.app.bus.publish("request", id=rid)
				opened.append(r["slug"])
		return opened

	async def loop(self) -> None:
		while True:
			try:
				self.check()
			except Exception:  # noqa: BLE001 - one bad check must not stop reminders
				log.exception("maintenance check failed")
			await asyncio.sleep(CHECK_SECONDS)
