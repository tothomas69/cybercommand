"""BudgetGuard: auto-refill once a day, otherwise ask Alex; always an email + HUD alert."""

import pytest

from cybernet import spend
from cybernet.budgetguard import BudgetGuard
from cybernet.gateway.gateway import WATCHDOG, Gateway
from cybernet.snapshot import compute_mood

from .conftest import set_cfg
from .test_email_report import FakeMailer


def burn(app, usd, agent="researcher"):
	app.store.add_spend(
		day=spend.today(app),
		agent=agent,
		model="claude-opus-5-5",
		input_tokens=1,
		output_tokens=1,
		cache_read=0,
		cache_write=0,
		usd=usd,
	)


@pytest.fixture
def guard(app):
	set_cfg(app, "graph", enabled=True)
	m = FakeMailer()
	gw = Gateway(app, mailer=m)
	return BudgetGuard(app, gw), gw, m


async def test_under_budget_does_nothing(app, guard):
	g, _, m = guard
	burn(app, 1.0)
	assert await g.check() is None
	assert not m.sent and not app.store.requests()


async def test_auto_refill_once_then_asks(app, guard):
	g, _, m = guard
	set_cfg(app, "agents", budget_auto_refill=True, budget_refill_usd=3.0)
	burn(app, 5.0)
	assert await g.check() == "refilled"
	assert spend.effective_budget(app) == 8.0 and not spend.budget_exhausted(app)
	assert "auto-refilled" in m.sent[-1][0] and "researcher" in m.sent[-1][1]
	assert "auto-refilled" in (spend.hud_reason(app) or "")
	assert await g.check() is None  # same cap: nothing new

	burn(app, 3.0)  # spends through the refill: the one auto refill is used, so ask
	assert await g.check() == "requested"
	assert spend.effective_budget(app) == 8.0
	reqs = app.store.requests()
	assert len(reqs) == 1 and reqs[0]["action"] == {"action": "refill_budget", "params": {}}
	assert "approval needed" in m.sent[-1][0]
	assert "config#requests" in m.sent[-1][1]  # the email links to the decision


async def test_off_asks_and_approval_refills_and_clears_alert(app, guard):
	g, gw, _ = guard
	set_cfg(app, "agents", budget_refill_usd=2.5)  # auto_refill defaults off
	burn(app, 5.0)
	assert await g.check() == "requested"
	assert spend.budget_exhausted(app)
	mood, reasons = compute_mood(app, [], [], len(app.store.requests()), [])
	assert mood == "alert" and any("budget reached" in r for r in reasons)

	rid = app.store.requests()[0]["id"]
	res = await gw.approve_request(rid, "owner")
	assert res.status == "executed", res.message
	assert spend.effective_budget(app) == 7.5 and not spend.budget_exhausted(app)
	assert spend.refills(app)[0]["by"] == "owner"
	assert spend.hud_reason(app) is None


async def test_deny_keeps_read_only_but_clears_hud(app, guard):
	g, gw, _ = guard
	burn(app, 5.0)
	await g.check()
	gw.deny_request(app.store.requests()[0]["id"], "owner")
	assert spend.budget_exhausted(app) and spend.hud_reason(app) is None
	assert await g.check() is None  # no new request at the same cap


async def test_only_tom_can_refill(app, guard):
	_, gw, _ = guard
	for actor in ("chief", WATCHDOG):
		res = await gw.call(actor, "refill_budget", {})
		assert res.status == "denied"
	assert spend.refilled_today(app) == 0
	# The amount can't be chosen by the caller.
	res = await gw.call("owner", "refill_budget", {"usd": 500})
	assert res.status != "executed"
	assert spend.refilled_today(app) == 0


def test_refills_reset_with_the_day(app):
	spend.add_refill(app, 4.0, by="auto")
	assert spend.effective_budget(app) == app.config.agents.daily_budget_usd + 4.0
	assert spend.effective_budget(app, "1999-01-01") == app.config.agents.daily_budget_usd
