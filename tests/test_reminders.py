"""Calendar reminders: when they fire, once only, and voice vs email by presence."""

import httpx
import respx

from cybernet import reminders as rem
from cybernet.collectors import kea
from cybernet.reminders import Reminders, compose, due_now

from .conftest import set_cfg

VOICE = "http://voice:8810/api/announce"
NOW = 1_800_000_000.0


def ev(subject="Dentist appointment", due_in_min=10, travel=65, **extra):
	"""A timed event whose leave-by (or start, with travel=None) is due_in_min from NOW."""
	due = NOW + due_in_min * 60
	start = due + (travel or 0) * 60
	e = {
		"account": "icloud",
		"calendar": "Alex",
		"subject": subject,
		"uid": subject,
		"date": "2027-01-15",
		"all_day": False,
		"start": "11:00",
		"end": "12:00",
		"start_ts": start,
		"end_ts": start + 3600,
		"location": "Ann Arbor VAMC",
		"travel_min": travel,
		"leave_by": "09:55" if travel else None,
		"leave_ts": due if travel else None,
	}
	return e | extra


class Mail:
	def __init__(self, fail=None):
		self.sent, self.fail = [], fail

	async def send_report(self, subject, html):
		if self.fail:
			raise self.fail
		self.sent.append((subject, html))
		return "owner@example.com"


def setup(app, monkeypatch, events, presence_home, voice=True):
	set_cfg(app, "general", demo_mode=False)
	set_cfg(app, "icloud", enabled=True)
	set_cfg(app, "graph", enabled=True)
	set_cfg(app, "voice", enabled=voice)
	app.vault.set("voice_token", "vt", actor="test")
	app.store.source_ok("calendar", {"days": 30, "events": events})
	state = {True: "home", None: "probably", False: "away"}[presence_home]

	async def presence(_app):
		return {"state": state, "home": presence_home, "devices": [], "reason": None}

	monkeypatch.setattr(kea, "check_presence", presence)
	mail = Mail()
	return Reminders(app, mail), mail


def voice_says(sessions):
	return respx.post(VOICE).mock(return_value=httpx.Response(200, json={"sessions": sessions}))


# ---- when ----


def test_due_window_uses_leave_by_then_start():
	window = 15 * 60
	in_window = ev(due_in_min=10)
	too_early = ev("Later", due_in_min=30)
	passed = ev("Missed", due_in_min=-1)
	no_travel = ev("Call", due_in_min=5, travel=None)
	all_day = ev("Holiday", all_day=True)
	got = due_now([too_early, passed, in_window, no_travel, all_day], NOW, window)
	assert [e["subject"] for e in got] == ["Call", "Dentist appointment"]  # soonest first


# ---- how ----


@respx.mock
async def test_home_and_heard_speaks_without_email(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=True)
	route = voice_says(1)
	[out] = await r.tick(NOW)
	assert out["spoken"] == 1 and out["emailed"] == "not needed" and mail.sent == []
	req = route.calls[0].request
	assert req.headers["authorization"] == "Bearer vt"
	assert b"leave for Dentist appointment in 10 minutes" in req.content
	assert b"about an hour and 5 minutes away" in req.content


@respx.mock
async def test_home_but_no_hud_listening_emails(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=True)
	voice_says(0)  # TV off: no live session
	[out] = await r.tick(NOW)
	assert out["spoken"] == 0 and out["emailed"] == "sent"
	subject, html = mail.sent[0]
	assert subject == "Friday: leave by 09:55 for Dentist appointment"
	assert "Ann Arbor VAMC" in html and "an hour and 5 minutes drive" in html


@respx.mock
async def test_probably_home_speaks_and_emails(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=None)
	voice_says(1)
	[out] = await r.tick(NOW)
	assert out["spoken"] == 1 and out["emailed"] == "sent" and out["presence"] == "probably"


@respx.mock
async def test_away_emails_without_speaking(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=False)
	route = voice_says(1)
	[out] = await r.tick(NOW)
	assert not route.called  # nobody home: don't talk to an empty room
	assert out["spoken"] is None and out["emailed"] == "sent"


@respx.mock
async def test_voice_down_falls_back_to_email(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=True)
	respx.post(VOICE).mock(side_effect=httpx.ConnectError("refused"))
	[out] = await r.tick(NOW)
	assert out["spoken"] is None and out["emailed"] == "sent"


@respx.mock
async def test_voice_disabled_emails(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=True, voice=False)
	route = voice_says(1)
	[out] = await r.tick(NOW)
	assert not route.called and out["emailed"] == "sent"


# ---- once only ----


@respx.mock
async def test_fires_once_and_survives_restart(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=True)
	route = voice_says(1)
	assert len(await r.tick(NOW)) == 1
	assert await r.tick(NOW + 30) == []
	assert await Reminders(app, mail).tick(NOW + 60) == []  # a new instance = a restart
	assert route.call_count == 1


@respx.mock
async def test_each_occurrence_of_a_recurring_event_fires(app, monkeypatch):
	monday, next_monday = ev(due_in_min=10), ev(due_in_min=10 + 7 * 24 * 60)
	r, _ = setup(app, monkeypatch, [monday, next_monday], presence_home=True)
	voice_says(1)
	assert len(await r.tick(NOW)) == 1
	assert len(await r.tick(NOW + 7 * 86400)) == 1  # same UID, new start: fires again


# ---- limits and safety ----


@respx.mock
async def test_email_daily_limit(app, monkeypatch):
	events = [ev(f"Appt {i}", due_in_min=5 + i) for i in range(3)]
	r, mail = setup(app, monkeypatch, events, presence_home=False)
	set_cfg(app, "icloud", remind_email_daily_limit=2)
	outs = await r.tick(NOW)
	assert [o["emailed"] for o in outs] == ["sent", "sent", "limit"] and len(mail.sent) == 2


@respx.mock
async def test_mail_failure_is_audited_not_raised(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=False)
	mail.fail = RuntimeError("example.com may not send mail")
	[out] = await r.tick(NOW)
	assert out["emailed"].startswith("failed:")
	[row] = app.store.audit_rows(action="calendar_reminder")
	assert row["decision"] == "failed" and row["target"] == "Dentist appointment"
	assert "email failed" in row["result"] and "presence away" in row["result"]


async def test_demo_mode_makes_no_calls(app, monkeypatch):
	r, mail = setup(app, monkeypatch, [ev()], presence_home=True)
	set_cfg(app, "general", demo_mode=True)
	assert await r.tick(NOW) == [] and mail.sent == []


def test_invite_text_is_data_in_the_email(app):
	hostile = ev(subject="<script>alert(1)</script> [click](http://evil)")
	msg = compose(app, hostile, NOW)
	html = rem.mailfmt.render(msg["mail_body"], title=msg["title"])
	assert "<script>" not in html and "&lt;script&gt;" in html  # title escaped, not markup
	assert 'href="http://evil"' not in html  # Markdown links are not turned into links


def test_compose_without_travel():
	from types import SimpleNamespace

	g = SimpleNamespace(owner_name="Alex", assistant_name="Friday")
	app = SimpleNamespace(config=SimpleNamespace(general=g))
	msg = compose(app, ev("Dentist", due_in_min=15, travel=None), NOW)
	assert msg["say"] == "Alex, Dentist starts in 15 minutes."
	assert msg["mail_subject"] == "Friday: Dentist at 11:00"
