"""Allowlist rules. These are the security boundary, so each rule gets a test."""

import time

import pytest

from cybernet.gateway.gateway import FAILED_KEY, REDEPLOY_KEY, WATCH_KEY

from .conftest import pr, put_prs, put_stacks, set_cfg, stack


@pytest.fixture
def live(demo_app, gateway):
	"""Demo mode keeps execution simulated (no outbound calls) while rules run for real."""
	set_cfg(
		demo_app, "gateway", merge_mode="execute", restart_mode="execute", redeploy_mode="execute"
	)
	return gateway


async def test_unknown_action_has_no_path(live):
	res = await live.call("ops", "delete_volume", {"name": "x"})
	assert res.status == "denied"
	assert "not an action" in res.message


async def test_merge_minor_green_executes(live, demo_app):
	put_prs(demo_app, pr(41, "minor"))
	res = await live.call(
		"updates",
		"merge_renovate_pr",
		{"repo": "homelab/stacks", "number": 41},
		"minor bump",
	)
	assert res.status == "executed", res.message
	assert demo_app.store.get(REDEPLOY_KEY)[0]["stack"] == "arrstack"


async def test_merge_major_denied_and_escalated(live, demo_app):
	put_prs(demo_app, pr(43, "major"))
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 43})
	assert res.status == "denied" and res.request_id
	req = demo_app.store.requests()[0]
	assert req["action"] == {
		"action": "merge_renovate_pr",
		"params": {"repo": "homelab/stacks", "number": 43},
	}
	# A second attempt does not open a duplicate request.
	res2 = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 43})
	assert res2.request_id is None and len(demo_app.store.requests()) == 1


@pytest.mark.parametrize("bump", ["unknown", "major"])
async def test_merge_unsafe_bumps_never_auto(live, demo_app, bump):
	put_prs(demo_app, pr(50, bump))
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 50})
	assert res.status == "denied"


async def test_merge_requires_green_ci(live, demo_app):
	put_prs(demo_app, pr(41, "patch", ci="pending"))
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	assert res.status == "denied" and "CI" in res.message


async def test_merge_requires_renovate_author(live, demo_app):
	put_prs(demo_app, pr(41, "patch", author="mallory"))
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	assert res.status == "denied" and "mallory" in res.message


async def test_merge_unwatched_repo(live, demo_app):
	res = await live.call("updates", "merge_renovate_pr", {"repo": "evil/repo", "number": 1})
	assert res.status == "denied"


async def test_merge_daily_limit(live, demo_app):
	set_cfg(demo_app, "gateway", merge_daily_limit=1)
	put_prs(demo_app, pr(41, "patch"), pr(42, "patch"))
	assert (
		await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	).status == "executed"
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 42})
	assert res.status == "denied" and "limit" in res.message


async def test_human_can_merge_major(live, demo_app):
	put_prs(demo_app, pr(43, "major"))
	res = await live.call("owner", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 43})
	assert res.status == "executed"


async def test_propose_mode_does_not_execute(demo_app, gateway):
	put_prs(demo_app, pr(41, "minor"))
	res = await gateway.call(
		"updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41}
	)
	assert res.status == "proposed"
	assert demo_app.store.get(REDEPLOY_KEY) is None


async def test_off_mode(live, demo_app):
	set_cfg(demo_app, "gateway", restart_mode="off")
	put_stacks(demo_app, stack())
	assert (await live.call("ops", "restart_stack", {"stack": "arrstack"})).status == "denied"


async def test_restart_happy_path_and_cooldown_escalates(live, demo_app):
	put_stacks(demo_app, stack())
	res = await live.call("ops", "restart_stack", {"stack": "arrstack"}, "sonarr unhealthy")
	assert res.status == "executed" and res.data["containers"] == ["sonarr"]
	assert "arrstack" in demo_app.store.get(WATCH_KEY)
	again = await live.call("ops", "restart_stack", {"stack": "arrstack"})
	assert again.status == "denied" and again.request_id


async def test_restart_needs_streak(live, demo_app):
	put_stacks(demo_app, stack(streak=1))
	res = await live.call("ops", "restart_stack", {"stack": "arrstack"})
	assert res.status == "denied" and "checks" in res.message


async def test_restart_startup_grace(live, demo_app):
	put_stacks(demo_app, stack(age=30))
	res = await live.call("ops", "restart_stack", {"stack": "arrstack"})
	assert res.status == "denied" and "grace" in res.message


async def test_restart_deploy_window(live, demo_app):
	put_stacks(demo_app, stack(updated=time.time() - 30))
	res = await live.call("ops", "restart_stack", {"stack": "arrstack"})
	assert res.status == "denied" and "deployed" in res.message


async def test_restart_excluded_stack(live, demo_app):
	put_stacks(demo_app, stack(name="monitoring"))
	res = await live.call("ops", "restart_stack", {"stack": "monitoring"})
	assert res.status == "denied" and "excluded" in res.message


async def test_restart_healthy_stack_refused(live, demo_app):
	put_stacks(demo_app, stack(state="ONLINE", health="up", streak=0))
	assert (await live.call("ops", "restart_stack", {"stack": "arrstack"})).status == "denied"


async def test_redeploy_owned_by_portainer_by_default(live, demo_app):
	put_stacks(demo_app, stack())
	res = await live.call("updates", "redeploy_stack", {"stack": "arrstack"})
	assert res.status == "denied" and "Portainer" in res.message


async def test_redeploy_once_per_merge(live, demo_app):
	set_cfg(demo_app, "gateway", redeploy_owner="gateway")
	put_stacks(demo_app, stack(state="ONLINE", health="up"))
	put_prs(demo_app, pr(41, "patch"))
	assert (await live.call("updates", "redeploy_stack", {"stack": "arrstack"})).status == "denied"
	await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	assert (
		await live.call("updates", "redeploy_stack", {"stack": "arrstack"})
	).status == "executed"
	assert (await live.call("updates", "redeploy_stack", {"stack": "arrstack"})).status == "denied"


async def test_kill_switch_blocks_agents_not_tom(live, demo_app):
	put_prs(demo_app, pr(41, "patch"))
	live.stand_down("hud", "hud")
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	assert res.status == "denied" and "Stood down" in res.message
	# Harmless actions still work so the agent can tell Alex.
	assert (
		await live.call("chief", "request_owner", {"title": "help", "detail": ""})
	).status == "executed"
	assert (
		await live.call("owner", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	).status == "executed"
	live.rearm("owner")
	assert not live.kill_state()["tripped"]


async def test_budget_blocks_agents(live, demo_app):
	demo_app.store.add_spend(
		day=__import__("cybernet.spend", fromlist=["today"]).today(demo_app),
		agent="x",
		model="m",
		input_tokens=0,
		output_tokens=0,
		cache_read=0,
		cache_write=0,
		usd=99,
	)
	put_prs(demo_app, pr(41, "patch"))
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	assert res.status == "denied" and "budget" in res.message


async def test_approve_request_executes_as_tom(live, demo_app):
	put_prs(demo_app, pr(43, "major"))
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 43})
	out = await live.approve_request(res.request_id, "owner")
	assert out.status == "executed"
	assert demo_app.store.requests("approved")[0]["id"] == res.request_id


async def test_restart_outcome_escalates_when_still_failing(live, demo_app):
	put_stacks(demo_app, stack())
	demo_app.store.put(WATCH_KEY, {"arrstack": time.time() - 3600})
	live.check_restart_outcomes()
	assert "arrstack" in demo_app.store.get(FAILED_KEY)
	assert demo_app.store.requests()[0]["title"].startswith("arrstack still")
	put_stacks(demo_app, stack(state="ONLINE", health="up", streak=0))
	live.check_restart_outcomes()
	assert demo_app.store.get(FAILED_KEY) == {}


async def test_invalid_params(live):
	res = await live.call("ops", "restart_stack", {"stack": ""})
	assert res.status == "denied" and "invalid" in res.message


async def test_audit_records_every_decision(live, demo_app):
	put_prs(demo_app, pr(43, "major"))
	await live.call(
		"updates",
		"merge_renovate_pr",
		{"repo": "homelab/stacks", "number": 43},
		"because",
	)
	row = demo_app.store.audit_rows(limit=1)[0]
	assert row["actor"] == "updates" and row["decision"] == "denied" and row["reason"] == "because"


async def test_merge_requires_renovate_branch(live, demo_app):
	p = pr(41, "patch")
	p["head_ref"] = "feature/my-change"
	put_prs(demo_app, p)
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 41})
	assert res.status == "denied" and "branch" in res.message


async def test_never_auto_merge_list(live, demo_app):
	p = pr(33, "patch")
	p["changes"] = [
		{
			"old": "1.43.5",
			"new": "1.43.6",
			"bump": "patch",
			"line": "image: lscr.io/linuxserver/plex:1.43.6",
		}
	]
	put_prs(demo_app, p)
	res = await live.call("updates", "merge_renovate_pr", {"repo": "homelab/stacks", "number": 33})
	assert res.status == "denied" and "never-auto-merge" in res.message and res.request_id


async def test_request_owner_one_per_pr(live, demo_app):
	a = await live.call(
		"updates",
		"request_owner",
		{"title": "Review homelab/stacks#34 (minor)", "detail": ""},
	)
	b = await live.call(
		"updates",
		"request_owner",
		{"title": "PR homelab/stacks#34 needs approval", "detail": "x"},
	)
	assert "opened" in a.message and "already open" in b.message
	assert len(demo_app.store.requests()) == 1


async def test_agent_request_about_a_pr_carries_the_merge(live, demo_app):
	await live.call(
		"updates",
		"request_owner",
		{"title": "Review homelab/stacks#34 (minor)", "detail": ""},
	)
	req = demo_app.store.requests()[0]
	assert req["action"] == {
		"action": "merge_renovate_pr",
		"params": {"repo": "homelab/stacks", "number": 34},
	}


# ---- run_renovate: start the cron's one-shot container on demand ----


def renovate_stack(health="completed"):
	s = stack("renovate", state="ONLINE", streak=0, health=health)
	s["containers"] = [
		dict(s["containers"][0], id="r1", name="renovate", image="renovate/renovate:45")
	]
	return s


async def test_run_renovate_executes(live, demo_app):
	put_stacks(demo_app, renovate_stack())
	res = await live.call("chief", "run_renovate", {}, "Alex asked for updates now")
	assert res.status == "executed", res.message


async def test_run_renovate_refused_while_running(live, demo_app):
	put_stacks(demo_app, renovate_stack(health="up"))
	res = await live.call("chief", "run_renovate", {})
	assert res.status == "denied" and "already running" in res.message
	# Alex can't double-start it either.
	res = await live.call("owner", "run_renovate", {})
	assert res.status == "denied"


async def test_run_renovate_cooldown_and_limit(live, demo_app):
	put_stacks(demo_app, renovate_stack())
	assert (await live.call("chief", "run_renovate", {})).status == "executed"
	res = await live.call("chief", "run_renovate", {})
	assert res.status == "denied" and "minutes" in res.message
	# Alex's console button skips the agent cooldown.
	assert (await live.call("owner", "run_renovate", {})).status == "executed"
	set_cfg(demo_app, "gateway", renovate_cooldown_minutes=0, renovate_daily_limit=2)
	res = await live.call("updates", "run_renovate", {})
	assert res.status == "denied" and "limit" in res.message


async def test_run_renovate_needs_container(live, demo_app):
	put_stacks(demo_app, stack())
	res = await live.call("chief", "run_renovate", {})
	assert res.status == "denied" and "Unknown stack" in res.message
	# The denial names the role fix, since Portainer hides stacks the token can't see.
	assert "Helpdesk" in res.message and "1 stack(s)" in res.message


async def test_run_renovate_propose_mode(live, demo_app):
	put_stacks(demo_app, renovate_stack())
	set_cfg(demo_app, "gateway", renovate_mode="propose")
	assert (await live.call("chief", "run_renovate", {})).status == "proposed"


async def test_run_renovate_not_for_ops(app):
	from cybernet.agents.tools import ROLE_TOOLS

	assert "run_renovate" in ROLE_TOOLS["chief"] and "run_renovate" in ROLE_TOOLS["updates"]
	assert "run_renovate" not in ROLE_TOOLS["ops"] and "run_renovate" not in ROLE_TOOLS["scribe"]
