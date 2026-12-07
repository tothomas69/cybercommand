"""Calendar reminders: Friday says it out loud, or emails it when nobody will hear.

Every CHECK_SECONDS the loop looks at the calendar cache (collectors/calendar.py). An
event is due once we are inside `icloud.remind_minutes` of the moment that matters:
leave-by when Calendar.app has a travel time, otherwise the start. Each event fires
once (remembered in the store, so a restart does not repeat it) and only inside its
window: if the server was down for the whole window, the reminder is skipped rather
than delivered late.

Delivery, from presence (collectors/kea.py check_presence, which pings the phone):
  home      -> speak; email only if no HUD voice session actually heard it
  probably  -> speak and email (phone asleep: can't be sure)
  away      -> email only
Nothing here involves an LLM: the event's title is read aloud and escaped into an
email as data, so a hostile calendar invite has no prompt to inject into.
"""

import asyncio
import logging
import math
import time
from typing import TYPE_CHECKING, Any

import httpx

from .collectors import calendar as cache
from .collectors import kea
from .core import App
from .integrations import mailfmt

if TYPE_CHECKING:
	from .integrations.graph import GraphClient

log = logging.getLogger(__name__)

CHECK_SECONDS = 30
FIRED_KEY = "reminders_fired"  # {occurrence key: {"ts", "subject", "spoken", "emailed"}}
EMAILS_KEY = "reminder_emails"  # [epoch seconds of each reminder email], for the daily limit
KEEP_SECONDS = 3 * 86400  # forget fired keys after this; events are never due that late


def due_ts(event: dict) -> float | None:
	"""The moment that matters: out the door if there is travel time, else the start."""
	return event.get("leave_ts") or event.get("start_ts")


def occurrence_key(event: dict) -> str:
	"""One key per occurrence: recurring events share a UID but not a start time."""
	return f"{event.get('uid') or event.get('subject')}@{int(event.get('start_ts') or 0)}"


def due_now(events: list[dict], now: float, window_s: int) -> list[dict]:
	"""Timed events whose reminder window [due - window, due) contains now, soonest first."""
	out = []
	for e in events:
		due = due_ts(e)
		if e.get("all_day") or not due:
			continue
		if due - window_s <= now < due:
			out.append(e)
	return sorted(out, key=due_ts)


def _duration(minutes: int) -> str:
	"""70 -> "an hour and 10 minutes", 45 -> "45 minutes" (for speech and email)."""
	h, m = divmod(int(minutes), 60)
	hours = "" if not h else "an hour" if h == 1 else f"{h} hours"
	mins = "" if not m else "a minute" if m == 1 else f"{m} minutes"
	return " and ".join(p for p in (hours, mins) if p) or "no time"


def compose(app: App, event: dict, now: float) -> dict[str, str]:
	"""The spoken sentence, the email subject and the email body (Markdown) for one event."""
	g = app.config.general
	subject = (event.get("subject") or "an event").strip()
	mins = max(1, math.ceil((due_ts(event) - now) / 60))
	in_mins = f"in {_duration(mins)}"
	if event.get("leave_ts"):
		say = (
			f"{g.owner_name}, you'll need to leave for {subject} {in_mins}. "
			f"It's about {_duration(event.get('travel_min') or 0)} away."
		)
		mail_subject = f"{g.assistant_name}: leave by {event.get('leave_by')} for {subject}"
	else:
		say = f"{g.owner_name}, {subject} starts {in_mins}."
		mail_subject = f"{g.assistant_name}: {subject} at {event.get('start')}"
	when = event.get("start", "")
	if event.get("end"):
		when += f"–{event['end']}"
	rows = [f"**When:** {when}"]
	if event.get("leave_by"):
		rows.append(
			f"**Leave by:** {event['leave_by']} ({_duration(event.get('travel_min') or 0)} drive)"
		)
	if event.get("location"):
		rows.append(f"**Where:** {event['location']}")
	if event.get("calendar"):
		rows.append(f"**Calendar:** {event['calendar']}")
	body = "\n\n".join(rows)
	return {"say": say, "mail_subject": mail_subject, "mail_body": body, "title": subject}


class Reminders:
	def __init__(self, app: App, graph: "GraphClient | None" = None):
		self.app, self.graph = app, graph

	# ---- delivery channels ----

	async def announce(self, text: str) -> int | None:
		"""Sessions that will speak it; 0 = nobody connected; None = voice off or failed."""
		if not self.app.config.voice.enabled:
			return None
		tok = self.app.secret("voice_token")
		headers = {"authorization": f"Bearer {tok}"} if tok else {}
		try:
			async with httpx.AsyncClient(timeout=10) as http:
				r = await http.post(
					f"{self.app.voice_url}/api/announce", json={"text": text}, headers=headers
				)
				r.raise_for_status()
				return int(r.json().get("sessions") or 0)
		except Exception as exc:  # noqa: BLE001 - voice down: fall back to email, never crash the loop
			log.warning("reminder announce failed: %s", exc)
			return None

	def _emails_today(self) -> list[float]:
		from . import spend

		start = spend.start_of_day_ts(self.app)
		return [t for t in self.app.store.get(EMAILS_KEY, []) if t >= start]

	async def email(self, msg: dict[str, str]) -> str:
		""" "sent", or why not: "limit", "no mail" (Graph off) or "failed: ..."."""
		limit = self.app.config.icloud.remind_email_daily_limit
		sent_today = self._emails_today()
		if len(sent_today) >= limit:
			log.warning("reminder email skipped: daily limit %s reached", limit)
			return "limit"
		if not (self.graph and self.app.config.graph.enabled):
			return "no mail"
		try:
			html = mailfmt.render(msg["mail_body"], title=msg["title"])
			await self.graph.send_report(msg["mail_subject"], html)
		except Exception as exc:  # noqa: BLE001 - e.g. Mail.Send not granted: logged and audited
			log.warning("reminder email failed: %s", exc)
			return f"failed: {exc}"[:200]
		self.app.store.put(EMAILS_KEY, [*sent_today, time.time()])
		return "sent"

	# ---- one reminder ----

	async def fire(self, event: dict, now: float) -> dict[str, Any]:
		msg = compose(self.app, event, now)
		presence = await kea.check_presence(self.app)
		home = presence["home"]  # True / None (probably, or can't tell) / False
		spoken = await self.announce(msg["say"]) if home is not False else None
		need_email = home is not True or not spoken
		emailed = await self.email(msg) if need_email else "not needed"
		outcome = {
			"subject": msg["title"],
			"presence": presence.get("state") or "unknown",
			"spoken": spoken,
			"emailed": emailed,
		}
		delivered = bool(spoken) or emailed == "sent"
		self.app.store.audit(
			actor="reminders",
			action="calendar_reminder",
			decision="executed" if delivered else "failed",
			target=msg["title"],
			trigger="calendar",
			result=(
				(f"spoken on {spoken} screen(s)" if spoken else "not spoken")
				+ f"; email {emailed}; presence {outcome['presence']}"
			),
			detail=outcome,
		)
		return outcome

	# ---- the loop ----

	async def tick(self, now: float | None = None) -> list[dict]:
		"""Fire every newly due reminder once. Returns the outcomes (for tests and logs)."""
		now = time.time() if now is None else now
		c = cache.cached(self.app)
		if c is None or self.app.demo:
			return []  # no calendar yet; demo mode makes no outbound calls
		window = self.app.config.icloud.remind_minutes * 60
		fired: dict[str, dict] = {
			k: v
			for k, v in (self.app.store.get(FIRED_KEY, {}) or {}).items()
			if now - v.get("ts", 0) < KEEP_SECONDS
		}
		outcomes = []
		for event in due_now(c["events"], now, window):
			key = occurrence_key(event)
			if key in fired:
				continue
			# Mark first: if delivery crashes the process, it must not repeat on restart.
			fired[key] = {"ts": now, "subject": event.get("subject")}
			self.app.store.put(FIRED_KEY, fired)
			outcome = await self.fire(event, now)
			fired[key].update(outcome)
			outcomes.append(outcome)
		self.app.store.put(FIRED_KEY, fired)
		return outcomes

	async def loop(self) -> None:
		while True:
			if self.app.config.icloud.enabled:
				try:
					await self.tick()
				except Exception:  # noqa: BLE001 - a bad event must not stop future reminders
					log.exception("reminder tick failed")
			await asyncio.sleep(CHECK_SECONDS)
