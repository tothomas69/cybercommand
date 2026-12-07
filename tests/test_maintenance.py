"""Recurring maintenance reminders: schedules, requests, Mark Done / Skip, voice."""

import time
from datetime import date

import pytest

from cybernet import maintenance, reportsections
from cybernet.gateway.gateway import Gateway

from .conftest import set_cfg

# ---------------------------------------------------------------- schedules


@pytest.mark.parametrize(
	("schedule", "since", "due"),
	[
		("every 90 days", date(2026, 12, 2), date(2027, 3, 2)),
		("every 2 weeks", date(2026, 12, 2), date(2026, 12, 16)),
		("every 6 months", date(2026, 8, 31), date(2027, 2, 28)),  # clamps to month end
		("every 1 year", date(2026, 12, 2), date(2027, 12, 2)),
		("first saturday of the month", date(2026, 12, 2), date(2026, 12, 5)),
		("first saturday of the month", date(2026, 12, 5), date(2027, 1, 2)),
		("second saturday of the month", date(2026, 12, 2), date(2026, 12, 12)),
		("last friday of the month", date(2026, 12, 2), date(2026, 12, 25)),
		("yearly 11-01", date(2026, 12, 2), date(2027, 11, 1)),
		("yearly 11-01", date(2026, 10, 1), date(2026, 11, 1)),
	],
)
def test_next_due(schedule, since, due):
	assert maintenance.next_due(schedule, since) == due


@pytest.mark.parametrize(
	"line",
	[
		"HVAC filter",  # no schedule
		"HVAC filter | whenever",
		"HVAC filter | yearly 02-30",
		"HVAC filter | every 90 days | garage",
		"HVAC filter | every 90 days | household | https://evil.example",
	],
)
def test_bad_lines_are_refused(line):
	with pytest.raises(ValueError):
		maintenance.parse_line(line)


def test_console_refuses_a_bad_task_list(app):
	with pytest.raises(Exception):  # noqa: B017 - pydantic wraps the ValueError
		set_cfg(app, "maintenance", tasks=["Filter | every 90 days", "Filter | every 30 days"])


def test_spoken_names_find_the_task(app):
	assert maintenance.find(app, "the HVAC filter").slug == "hvac-filter"
	assert maintenance.find(app, "oil change").slug == "tundra-oil-change"
	assert maintenance.find(app, "something else") is None


# ---------------------------------------------------------------- requests


def _age(app, slug, days):
	"""Pretend a task was first seen `days` ago."""
	state = app.store.get(maintenance.STATE_KEY, {})
	state[slug] = {"seen": time.time() - days * 86400}
	app.store.put(maintenance.STATE_KEY, state)


def test_new_tasks_start_their_clock_instead_of_all_firing(app):
	assert maintenance.Maintenance(app).check() == []
	assert not app.store.requests()


def test_due_task_opens_one_request_with_mark_done(app):
	set_cfg(app, "maintenance", tasks=["HVAC filter | every 90 days | household"])
	_age(app, "hvac-filter", 95)
	assert maintenance.Maintenance(app).check() == ["hvac-filter"]
	assert maintenance.Maintenance(app).check() == []  # still open: no second request
	req = app.store.requests()[0]
	assert req["kind"] == "maintenance" and "5 days overdue" in req["title"]
	assert req["action"] == {"action": "maintenance_done", "params": {"task": "hvac-filter"}}


async def test_mark_done_closes_it_and_restarts_the_clock(app):
	set_cfg(app, "maintenance", tasks=["HVAC filter | every 90 days | household"])
	_age(app, "hvac-filter", 95)
	maintenance.Maintenance(app).check()
	rid = app.store.requests()[0]["id"]
	res = await Gateway(app).approve_request(rid, "owner")
	assert res.status == "executed", res.message
	assert not app.store.requests("pending")
	row = maintenance.status(app)[0]
	assert row["days_left"] == 90 and row["last_how"] == "done"


def test_skip_restarts_the_clock_too(app):
	set_cfg(app, "maintenance", tasks=["HVAC filter | every 90 days | household"])
	_age(app, "hvac-filter", 95)
	maintenance.Maintenance(app).check()
	Gateway(app).deny_request(app.store.requests()[0]["id"], "owner")
	row = maintenance.status(app)[0]
	assert row["days_left"] == 90 and row["last_how"] == "skipped"


async def test_friday_marks_one_done_by_voice(app):
	res = await Gateway(app).call("chief", "maintenance_done", {"task": "the hvac filter"})
	assert res.status == "executed", res.message
	assert maintenance.status(app)  # recorded
	res = await Gateway(app).call("chief", "maintenance_done", {"task": "mow the lawn"})
	assert res.status == "denied" and "HVAC filter" in res.message  # lists what exists


def test_request_links_its_app(app):
	from cybernet.integrations.links import request_links

	set_cfg(app, "maintenance", tasks=["Proxmox updates | every 30 days | homelab | proxmox"])
	set_cfg(
		app,
		"devices",
		left={"label": "pve", "kind": "proxmox", "url": "https://proxmox:8006"},
	)
	_age(app, "proxmox-updates", 31)
	maintenance.Maintenance(app).check()
	assert request_links(app, app.store.requests()[0]) == [("Proxmox", "https://proxmox:8006")]


def test_daily_report_lists_whats_coming_up(app):
	set_cfg(app, "maintenance", tasks=["HVAC filter | every 90 days | household"])
	_age(app, "hvac-filter", 86)  # due in 4 days
	out = reportsections.today_section(app)
	assert "<h2 " in out and "Maintenance coming up</h2>" in out and "HVAC filter" in out
