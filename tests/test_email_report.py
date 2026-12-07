"""email_report: fixed recipient, daily limit with a request, Mail.Send scoped to one account."""

import pytest

from cybernet.gateway.gateway import Gateway
from cybernet.integrations.graph import GraphClient
from cybernet.integrations.mailfmt import render

from .conftest import set_cfg


class FakeMailer:
	"""Records what would be sent; the recipient comes from the mailer, never the agent."""

	def __init__(self, to="owner@example.com"):
		self.to, self.sent = to, []

	def report_recipient(self):
		if not self.to:
			raise RuntimeError("example.com is not signed in")
		return self.to

	async def send_report(self, subject, html, attachments=None):
		self.sent.append((subject, html))
		self.attachments = attachments
		return self.to


def report(title="Daily report 2026-11-07", kind="daily", body="Quiet day.\n- one merge"):
	return {"title": title, "body": body, "kind": kind}


@pytest.fixture
def mailer_gw(app):
	set_cfg(app, "graph", enabled=True)
	m = FakeMailer()
	return Gateway(app, mailer=m), m


async def test_report_is_emailed_to_the_report_account(mailer_gw):
	gw, m = mailer_gw
	res = await gw.call("scribe", "email_report", report())
	assert res.status == "executed", res.message
	subject, html = m.sent[0]
	assert subject.startswith("Daily Report: ") and "<li>one merge</li>" in html


async def test_daily_subject_is_built_from_the_date_not_the_agent_title(mailer_gw):
	"""'Daily Report: Friday; 4 December 2026', whatever Scribe called the report."""
	from datetime import datetime

	from cybernet import spend

	gw, m = mailer_gw
	await gw.call("scribe", "email_report", report(title="Daily report, whatever wording"))
	d = datetime.now(spend.tz(gw.app))
	assert m.sent[0][0] == f"Daily Report: {d:%A}; {d.day} {d:%B %Y}"
	assert "whatever" not in m.sent[0][0]


async def test_incident_subject_is_unchanged(mailer_gw):
	gw, m = mailer_gw
	await gw.call("scribe", "email_report", report("gitea OOM", "incident", "it fell over"))
	name = gw.app.config.general.assistant_name
	assert m.sent[0][0] == f"[{name}] Incident: gitea OOM"


async def test_recipient_cannot_be_chosen_by_the_agent(mailer_gw):
	gw, m = mailer_gw
	res = await gw.call("scribe", "email_report", {**report(), "to": "evil@example.com"})
	# Unknown fields are ignored or rejected, but mail never goes anywhere else.
	assert all(m.to == "owner@example.com" for _ in m.sent)
	assert res.status in {"executed", "denied"}


async def test_limit_denies_and_opens_a_request_with_the_report(app, mailer_gw):
	gw, m = mailer_gw
	set_cfg(app, "gateway", report_daily_limit=2)
	for i in range(2):
		assert (await gw.call("scribe", "email_report", report(f"r{i}"))).status == "executed"
	res = await gw.call("scribe", "email_report", report("r2", "incident", "gitea OOM"))
	assert res.status == "denied" and "limit" in res.message.lower()
	assert res.request_id is not None
	assert len(m.sent) == 2


async def test_not_signed_in_is_denied(app):
	set_cfg(app, "graph", enabled=True)
	gw = Gateway(app, mailer=FakeMailer(to=""))
	res = await gw.call("scribe", "email_report", report())
	assert res.status == "denied" and "not signed in" in res.message


def test_mail_send_only_for_the_report_account(app):
	set_cfg(
		app,
		"graph",
		scopes=["Mail.Read", "Calendars.Read", "User.Read"],
		accounts=[
			{"label": "outlook.com", "authority": "consumers", "personal": True},
			{"label": "example.com", "authority": "example.com"},
		],
		report_account="example.com",
	)
	g = GraphClient(app)
	assert "Mail.Send" in g.scopes("example.com")
	assert "Mail.Send" not in g.scopes("outlook.com")


def test_render_escapes_untrusted_html():
	out = render("<img src=x onerror=alert(1)> **ok** [a](http://evil)")
	assert "<img" not in out and "&lt;img" in out
	assert "<strong>ok</strong>" in out and "href" not in out


async def test_console_test_report_goes_through_the_gateway(app, mailer_gw):
	from cybernet.api.routes import graph_test_report

	gw, m = mailer_gw

	class S:
		pass

	s = S()
	s.app, s.gateway = app, gw
	res = await graph_test_report(s)
	assert res["status"] == "executed" and len(m.sent) == 1
	assert m.sent[0][0].startswith("Test Report: ")
