"""12-05 report: summary under the sections, a switched-off Prometheus still reported,
and every LXC's normal nightly backup lock reported as a cut-off backup."""

import time

from cybernet import reportsections
from cybernet.agents import prompts, tools
from cybernet.collectors import health
from cybernet.integrations import mailfmt

from .conftest import set_cfg, unfence

SECTION = "<h2>Appointments</h2>"


# ---------------------------------------------------------------- summary first


def test_sections_go_after_a_headed_summary():
	body = mailfmt.render("## Summary\nAll quiet.\n\n## Homelab health\n- ok", "Daily")
	out = reportsections.after_summary(body, SECTION)
	assert out.index("All quiet.") < out.index(SECTION) < out.index("Homelab health")


def test_unheaded_summary_still_leads():
	body = mailfmt.render("All quiet.\n\n## Homelab health\n- ok", "Daily")
	out = reportsections.after_summary(body, SECTION)
	assert out.index("All quiet.") < out.index(SECTION) < out.index("Homelab health")


def test_headed_summary_with_nothing_after_it():
	body = mailfmt.render("## Summary\nAll quiet.", "Daily")
	out = reportsections.after_summary(body, SECTION)
	assert out.index("All quiet.") < out.index(SECTION)


# ---------------------------------------------------------------- disabled sources


def _frozen_prometheus():
	return {
		"prometheus": {
			"ok": 0,
			"error": "ConnectError: All connection attempts failed",
			"data": {"down_targets": [{"job": "node", "instance": "pve"}]},
		}
	}


def test_disabled_prometheus_raises_nothing(app):
	set_cfg(app, "prometheus", enabled=False)
	fs = {}
	for now in (1000.0, 1000.0 + 3600):
		out = health.platform_issues(None, None, _frozen_prometheus(), fs, 180, now, app.config)
	assert out == {}
	assert fs == {}  # no grace clocks left running either


def test_enabled_prometheus_still_reports(app):
	fs = {}
	health.platform_issues(None, None, _frozen_prometheus(), fs, 180, 1000.0, app.config)
	out = health.platform_issues(None, None, _frozen_prometheus(), fs, 180, 5000.0, app.config)
	assert "source:prometheus" in out and "target:node:pve" in out


def test_agents_not_told_about_or_given_a_disabled_prometheus(app):
	set_cfg(app, "prometheus", enabled=False)
	assert "Prometheus on core" not in prompts.scribe(app.config)
	names = {t["name"] for t in tools.tool_defs("chief", app.config)}
	assert "query_prometheus" not in names


# ---------------------------------------------------------------- backup locks


class Cfg:
	storage_warn_pct = 80
	storage_alert_pct = 90
	disk_temp_warn_c = 50
	backup_stuck_hours = 4


def _guests(lock):
	return [
		{
			"node": "pve",
			"kind": "lxc",
			"id": i,
			"name": n,
			"status": "running",
			"lock": lock,
			"onboot": True,
		}
		for i, n in (("105", "infra"), ("106", "arrstack"))
	]


def test_lock_during_a_whole_job_backup_is_not_an_issue():
	job = {
		"node": "pve",
		"guest": "",
		"upid": "UPID:x",
		"start": time.time() - 600,
		"status": "RUNNING",
	}
	data = {"guests": {"pve": _guests("backup")}, "backups": {"pve": [job]}}
	out = health.health_issues(data, None, Cfg(), "UTC")
	assert not [k for k in out if k.startswith("guest-lock")]


def test_lock_with_no_backup_running_is_still_flagged():
	data = {"guests": {"pve": _guests("snapshot")}, "backups": {"pve": []}}
	out = health.health_issues(data, None, Cfg(), "UTC")
	assert "guest-lock:pve:105" in out and "guest-lock:pve:106" in out


# ---------------------------------------------------------------- scribe's history window


async def test_scribe_recent_actions_skip_old_entries_and_carry_a_readable_time(app):

	app.store.audit(
		actor="watchdog",
		action="infra_watch:cleared",
		target="share-disabled:pve:x",
		decision="executed",
		trigger="infra_recovered",
		result="old",
	)
	app.store.execute(
		"UPDATE audit SET ts = ? WHERE id = (SELECT MAX(id) FROM audit)",
		(time.time() - 14 * 86400,),
	)
	app.store.audit(
		actor="watchdog",
		action="infra_watch:cleared",
		target="guest-lock:pve:105",
		decision="executed",
		trigger="infra_recovered",
		result="new",
	)
	kit = tools.ToolKit(app, None, "scribe")
	rows = unfence(await kit.t_recent_actions(30))
	mine = [r for r in rows if r["action"] == "infra_watch:cleared"]
	assert [r["result"] for r in mine] == ["new"]
	assert "ts" not in mine[0] and mine[0]["when"]


def test_identity_carries_homelab_notes_and_no_hive(app):
	assert "About the homelab" not in prompts.scribe(app.config)
	set_cfg(app, "general", homelab_notes="Gitea runs on infra.")
	text = prompts.scribe(app.config)
	assert "About the homelab: Gitea runs on infra." in text and "hive of coding bees" not in text
