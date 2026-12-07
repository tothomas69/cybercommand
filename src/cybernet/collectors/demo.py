"""Demo mode: synthetic data shaped like the real homelab, no outbound calls.

Every few minutes one stack goes unhealthy so the mood, gateway and agents
have something to do. A gateway restart (simulated) heals it.
"""

import json
import math
import random
import time

from ..core import App
from .base import Collector
from .gitea import GiteaCollector
from .portainer import PortainerCollector, stack_state

STACKS = {
	"cybernet": ("local", ["cybernet"]),
	"monitoring": ("local", ["prometheus", "grafana", "cadvisor", "node_exporter", "pve_exporter"]),
	"renovate": ("local", ["renovate"]),
	"infra": ("infra", ["nginx-proxy-manager", "pihole"]),
	"arrstack": (
		"arrstack",
		["sonarr", "radarr", "prowlarr", "nzbget", "qbittorrent", "plex", "jellyfin"],
	),
}

PRS = [
	{
		"number": 941,
		"title": "Update prom/prometheus Docker tag to v3.15.0",
		"bump": "minor",
		"paths": ["core/monitoring/docker-compose.yml"],
		"old": "v3.14.0",
		"new": "v3.15.0",
	},
	{
		"number": 942,
		"title": "Update linuxserver/sonarr Docker tag to v4.0.16",
		"bump": "patch",
		"paths": ["arrstack/docker-compose.yml"],
		"old": "4.0.15",
		"new": "4.0.16",
	},
	{
		"number": 943,
		"title": "Update renovate/renovate Docker tag to v45",
		"bump": "major",
		"paths": ["core/renovate/docker-compose.yml"],
		"old": "44",
		"new": "45",
	},
]

INCIDENT_PERIOD_SECONDS = 600
INCIDENT_LENGTH_SECONDS = 150


class DemoCollector(Collector):
	name = "demo"

	def __init__(self, app: App):
		super().__init__(app)
		self.portainer = PortainerCollector(app)
		self.gitea = GiteaCollector(app)
		self.t0 = time.time()

	@property
	def interval(self) -> int:
		return 15

	@property
	def enabled(self) -> bool:
		return self.app.demo

	def demo_state(self) -> dict:
		return self.app.store.get("demo_state", {"healed_until": 0, "merged": []})

	async def collect(self) -> dict:
		t = time.time() - self.t0
		st = self.demo_state()
		incident = (t % INCIDENT_PERIOD_SECONDS) > (
			INCIDENT_PERIOD_SECONDS - INCIDENT_LENGTH_SECONDS
		)
		if time.time() < st.get("healed_until", 0):
			incident = False

		stacks, up, total = [], 0, 0
		for i, (name, (env, services)) in enumerate(STACKS.items()):
			containers = []
			for svc in services:
				health = "up"
				if name == "renovate":
					health = "completed"
				elif incident and name == "arrstack" and svc == "sonarr":
					health = "unhealthy"
				containers.append(
					{
						"id": f"demo-{svc}",
						"name": svc,
						"image": f"{svc}:demo",
						"health": health,
						"status": "Up 3 hours" if health == "up" else health,
						"age_seconds": 10800,
					}
				)
				if health != "completed":
					total += 1
					up += health == "up"
			stacks.append(
				{
					"name": name,
					"stack": name,
					"environment": env,
					"endpoint_id": i + 1,
					"stack_id": i + 1,
					"state": stack_state([c["health"] for c in containers], 1),
					"containers": containers,
					"git_path": None,
					"git_ref": "refs/heads/main",
					"updated": None,
				}
			)
		portainer = {
			"stacks": stacks,
			"services": {"up": up, "total": total},
			"environments": [
				demo_env(1, "local", 4, 6, 1, 0, 8, 12.0, 31),
				demo_env(2, "infra", 6, 9, 0, 0, 4, 8.0, 18),
				demo_env(3, "arrstack", 8, 14, 2, 1, 8, 16.0, 44),
			],
		}
		self.portainer.track_streaks(portainer)
		self.app.store.source_ok("portainer", portainer)

		wave = (math.sin(t / 90) + 1) / 2
		self.app.store.source_ok(
			"prometheus",
			{
				"metrics": {
					"cpu": int(24 + 22 * wave + random.uniform(-3, 3)),
					"memory": int(52 + 4 * wave),
					"storage": 81,
					"network": int(12 + 18 * (1 - wave) + random.uniform(-2, 2)),
				},
				"network_mbps": round(120 + 180 * (1 - wave), 1),
				"top_containers": [
					{
						"name": "nzbget",
						"host": "arrstack",
						"cpu": round(5 + 4 * wave, 1),
						"mem_mb": 386,
					},
					{
						"name": "jellyfin",
						"host": "arrstack",
						"cpu": round(3 + 2 * wave, 1),
						"mem_mb": 507,
					},
					{"name": "cadvisor", "host": "core", "cpu": 1.3, "mem_mb": 92},
					{"name": "pihole", "host": "infra", "cpu": 1.2, "mem_mb": 120},
					{"name": "grafana", "host": "core", "cpu": 0.8, "mem_mb": 313},
					{"name": "prometheus", "host": "core", "cpu": 0.7, "mem_mb": 240},
				],
				"stack_load": {
					"cybernet": 6,
					"monitoring": 31,
					"renovate": 0,
					"infra": 9,
					"arrstack": int(35 + 20 * wave),
				},
			},
		)

		merged = set(st.get("merged", []))
		prs = []
		for p in PRS:
			if p["number"] in merged:
				continue
			prs.append(
				{
					"repo": "homelab/stacks",
					"number": p["number"],
					"title": p["title"],
					"author": "renovate-bot",
					"renovate": True,
					"head_sha": f"demo{p['number']}",
					"head_ref": f"renovate/{p['number']}",
					"url": None,
					"mergeable": True,
					"created": None,
					"bump": p["bump"],
					"paths": p["paths"],
					"ci": "success",
					"changes": [
						{
							"old": p["old"],
							"new": p["new"],
							"bump": p["bump"],
							"line": f"image: …:{p['new']}",
						}
					],
				}
			)
		gitea = {
			"prs": prs,
			"renovate": {
				"pending": len(prs),
				"ready": len(prs),
				"majors": sum(1 for p in prs if p["bump"] in ("major", "unknown")),
			},
		}
		self.app.store.source_ok("gitea", gitea)
		await self.gitea.after(gitea)

		tick_demo_bees(self.app)

		self.app.store.source_ok(
			"kea",
			{
				"leases": 212 + int(6 * wave),
				"pool_size": 400,
				"utilization": 54,
				"subnets": {"1": {"assigned": 212, "total": 400}},
			},
		)
		for name in ("portainer", "prometheus", "gitea", "kea"):
			self.app.bus.publish("source", name=name, ok=True)
		return {"incident": incident}


def demo_env(
	env_id: int,
	name: str,
	stacks: int,
	running: int,
	stopped: int,
	unhealthy: int,
	cpus: int,
	mem_gb: float,
	images: int,
) -> dict:
	"""A Portainer environment in the same shape as portainer.env_summary()."""
	return {
		"id": env_id,
		"name": name,
		"up": True,
		"status": "UP",
		"agent_version": "2.43.0",
		"docker_version": "28.5.1",
		"cpus": cpus,
		"memory_gb": mem_gb,
		"stacks": stacks,
		"running": running,
		"stopped": stopped,
		"unhealthy": unhealthy,
		"images": images,
		"volumes": images // 2,
		"cpu_pct": None,
		"mem_pct": None,
		"snapshot_ts": None,
	}


def demo_heal(app: App, stack: str, minutes: int = 8) -> None:
	"""A simulated restart: keep the incident away for a while."""
	st = app.store.get("demo_state", {"healed_until": 0, "merged": []})
	st["healed_until"] = time.time() + minutes * 60
	app.store.put("demo_state", st)


def demo_merge(app: App, number: int) -> None:
	st = app.store.get("demo_state", {"healed_until": 0, "merged": []})
	st.setdefault("merged", []).append(number)
	app.store.put("demo_state", st)


def seed_demo_bees(app: App) -> None:
	from ..hive import BeeEvent, apply_event

	if app.store.bees():
		return
	for ev in (
		BeeEvent(
			event="committed",
			slice="1",
			repo="cybernet/warp-gate",
			task="warp-gate · portal sync",
			pct=72,
			source="demo",
		),
		BeeEvent(
			event="committed",
			slice="2",
			repo="cybernet/keanexus",
			task="keanexus · lease export",
			pct=40,
			source="demo",
		),
		BeeEvent(
			event="merged",
			slice="3",
			repo="homelab/stacks",
			task="homelab-stacks · pin versions",
			source="demo",
		),
		BeeEvent(
			event="reaped",
			slice="4",
			repo="cybernet/wrapup",
			task="wrapup · recap template",
			source="demo",
		),
	):
		apply_event(app, ev)


# Demo hive: a small cycle so bees never sit untouched long enough to go STALE.
DEMO_TASKS = [
	("cybernet/warp-gate", "warp-gate · portal sync"),
	("cybernet/keanexus", "keanexus · lease export"),
	("homelab/stacks", "homelab-stacks · pin versions"),
	("cybernet/wrapup", "wrapup · recap template"),
	("cybernet/cybercommand", "cybercommand · voice picker"),
	("cybernet/homelab-topology", "homelab-topology · render refresh"),
]
REVIEW_SECONDS = 240
REAPED_SECONDS = 180


def is_demo_bee(raw: dict) -> bool:
	"""Tagged demo bees, plus the four seeded before the tag existed."""
	if raw.get("source") == "demo":
		return True
	return (
		not raw.get("source")
		and str(raw.get("repo", "")).startswith("cybernet/")
		and raw.get("slice") in {"1", "2", "3", "4"}
	)


def tick_demo_bees(app: App) -> None:
	"""Called every demo poll (15 s): working bees advance, finish, get reviewed and
	reaped, then a reaped slot picks up a new task."""
	import json

	from ..hive import BeeEvent, apply_event

	now_s = time.time()
	for row in app.store.query("SELECT * FROM bees"):
		raw = json.loads(row["raw"]) if row["raw"] else {}
		repo, slice_ = raw.get("repo", ""), raw.get("slice", "")
		if not is_demo_bee(raw):
			continue  # a real bee: leave it alone
		age = now_s - row["updated"]
		if row["state"] == "WORKING":
			pct = int(row["pct"] or 0) + random.randint(1, 4)
			if pct >= 100:
				apply_event(
					app,
					BeeEvent(
						event="merged", slice=slice_, repo=repo, task=row["task"], source="demo"
					),
				)
			else:
				apply_event(
					app,
					BeeEvent(
						event="status",
						slice=slice_,
						repo=repo,
						task=row["task"],
						pct=pct,
						source="demo",
					),
				)
		elif row["state"] == "REVIEW" and age > REVIEW_SECONDS:
			apply_event(
				app,
				BeeEvent(event="reaped", slice=slice_, repo=repo, task=row["task"], source="demo"),
			)
		elif row["state"] == "REAPED" and age > REAPED_SECONDS:
			busy = {r["task"] for r in app.store.query("SELECT task FROM bees")}
			repo2, task2 = random.choice([t for t in DEMO_TASKS if t[1] not in busy] or DEMO_TASKS)
			app.store.execute("DELETE FROM bees WHERE id = ?", (row["id"],))
			apply_event(
				app,
				BeeEvent(
					event="spawned", slice=slice_, repo=repo2, task=task2, pct=8, source="demo"
				),
			)


MODE_KEY = "data_mode"
# Keys that only describe the world the last mode saw.
MODE_SCOPED_KEYS = (
	"pending_redeploys",
	"restart_watch",
	"failed_after_restart",
	"hud_panel",
	"demo_state",
	"brief",
)


def sync_mode(app: App) -> str | None:
	"""When the system switches between demo and live data, clear what the other mode left
	behind: its source data, pending requests, demo bees and restart bookkeeping. The audit
	log is kept. Returns the mode switched to, or None if nothing changed."""
	mode = "demo" if app.demo else "live"
	previous = app.store.get(MODE_KEY)
	if previous is None:
		# Databases from before mode tracking: demo leftovers mean the last mode was demo.
		had_demo = app.store.get("demo_state") is not None or any(
			is_demo_bee(json.loads(r["raw"]) if r["raw"] else {})
			for r in app.store.query("SELECT raw FROM bees")
		)
		previous = "demo" if had_demo else mode
	if previous == mode:
		app.store.put(MODE_KEY, mode)
		return None
	app.store.put(MODE_KEY, mode)
	app.store.execute("DELETE FROM sources")
	app.store.execute(
		"UPDATE requests SET status = 'expired', resolved_ts = ?, resolved_by = 'mode-switch', "
		"result = ? WHERE status = 'pending'",
		(time.time(), f"expired when switching from {previous} to {mode} data"),
	)
	if mode == "live":
		for row in app.store.query("SELECT id, raw FROM bees"):
			if is_demo_bee(json.loads(row["raw"]) if row["raw"] else {}):
				app.store.execute("DELETE FROM bees WHERE id = ?", (row["id"],))
	for key in MODE_SCOPED_KEYS:
		app.store.execute("DELETE FROM kv WHERE key = ?", (key,))
	app.store.audit(
		actor="system",
		action="mode_switch",
		decision="executed",
		target=mode,
		result=f"switched from {previous} to {mode} data; cleared {previous} leftovers",
	)
	app.bus.publish("mode", mode=mode)
	return mode
