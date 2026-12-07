"""Daily report trim: no hive, and Scribe doesn't report its own report emails."""

from cybernet.agents.prompts import scribe
from cybernet.agents.tools import ToolKit, tool_defs
from cybernet.config import RuntimeConfig
from cybernet.gateway import Gateway

from .conftest import unfence


def test_scribe_has_no_hive_tool_or_hive_section():
	assert "list_bees" not in {t["name"] for t in tool_defs("scribe")}
	# Chief keeps it: only the report dropped the hive.
	assert "list_bees" in {t["name"] for t in tool_defs("chief")}
	assert "what the hive worked on" not in scribe(RuntimeConfig())


def _seed(app):
	app.store.audit(actor="scribe", action="email_report", decision="executed", target="daily")
	app.store.audit(actor="updates", action="merge_renovate_pr", decision="executed", target="#12")


async def test_scribe_does_not_see_its_own_report_emails(app):
	_seed(app)
	rows = unfence(await ToolKit(app, Gateway(app), "scribe")("recent_actions", {}))
	actions = {r["action"] for r in rows}
	assert "email_report" not in actions and "merge_renovate_pr" in actions


async def test_other_agents_still_see_report_emails(app):
	_seed(app)
	rows = unfence(await ToolKit(app, Gateway(app), "chief")("recent_actions", {}))
	assert "email_report" in {r["action"] for r in rows}
