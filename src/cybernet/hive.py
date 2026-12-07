"""Hive bee events.

The hive keeps no state of its own: a bee is a `bee-<slice>` branch in a
worktree. The `bee-notify` helper (see hive/) posts lifecycle events here and
this module turns them into the states the HUD shows.
"""

import json
import re
from typing import Any

from pydantic import BaseModel, Field

from .core import App
from .store import now

# Event -> (HUD state, progress floor). Progress is a rough stage marker; the
# hive itself has no notion of percent complete.
EVENTS: dict[str, tuple[str, int]] = {
	"spawned": ("WORKING", 10),
	"committed": ("WORKING", 50),
	"review": ("REVIEW", 90),
	"merged": ("REVIEW", 100),
	"conflict": ("CONFLICT", 100),
	"kept": ("REVIEW", 100),
	"reaped": ("REAPED", 100),
	"status": ("WORKING", 0),
}


class BeeEvent(BaseModel):
	event: str
	slice: str = Field(min_length=1, max_length=64)
	repo: str = ""
	branch: str = ""
	sha: str = ""
	base_sha: str = ""
	task: str = ""
	pct: int | None = None
	summary: str = ""
	# "demo" marks the synthetic bees the demo collector animates.
	source: str = ""


def bee_id(ev: BeeEvent) -> str:
	slug = re.sub(r"[^A-Za-z0-9]+", "-", ev.slice).strip("-").upper()
	if slug.isdigit():
		slug = slug.zfill(2)
	return f"BEE-{slug}"


def task_label(ev: BeeEvent, previous: dict | None) -> str:
	if ev.task:
		return ev.task[:80]
	if previous and previous.get("task"):
		return previous["task"]
	repo = ev.repo.rsplit("/", 1)[-1] if ev.repo else ""
	return " · ".join(p for p in (repo, ev.slice) if p)


def apply_event(app: App, ev: BeeEvent) -> dict[str, Any]:
	if ev.event not in EVENTS:
		raise ValueError(f"unknown event {ev.event!r}; expected one of {sorted(EVENTS)}")
	key = f"{ev.repo}:{ev.slice}" if ev.repo else ev.slice
	prev = app.store.one("SELECT * FROM bees WHERE id = ?", (key,))
	state, floor = EVENTS[ev.event]
	pct = ev.pct if ev.pct is not None else max(floor, int(prev["pct"] or 0) if prev else 0)
	if ev.event == "committed" and prev:
		pct = min(90, max(pct, int(prev["pct"] or 0) + 10))
	raw = ev.model_dump()
	raw["display_id"] = bee_id(ev)
	app.store.upsert_bee(key, state, task_label(ev, prev), min(100, pct), raw)
	app.bus.publish("bee", id=key, state=state)
	return {"id": key, "display_id": raw["display_id"], "state": state, "pct": pct}


def hud_bees(app: App) -> list[dict]:
	"""Bees for the HUD: stale ones flagged, long-reaped ones dropped."""
	cfg = app.config.hive
	t = now()
	out = []
	rows = app.store.query("SELECT * FROM bees ORDER BY updated DESC")
	for r in rows:
		age_min = (t - r["updated"]) / 60
		if r["state"] == "REAPED" and age_min > cfg.reaped_linger_minutes:
			continue
		raw = json.loads(r["raw"]) if r["raw"] else {}
		stale = r["state"] in ("WORKING",) and age_min > cfg.stale_minutes
		out.append(
			{
				"id": raw.get("display_id") or r["id"],
				"state": "STALE" if stale else r["state"],
				"task": r["task"] or "",
				"pct": int(r["pct"] or 0),
				"age_minutes": int(age_min),
			}
		)
	order = {"WORKING": 0, "CONFLICT": 1, "REVIEW": 2, "STALE": 3, "REAPED": 4}
	out.sort(key=lambda b: (order.get(b["state"], 9), b["id"]))
	return out[: cfg.max_shown]
