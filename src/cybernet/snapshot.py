"""The one HUD message: built from the store, pushed on every change and every 15 s."""

import asyncio
import contextlib
import logging
from typing import Any

from fastapi import WebSocket

from . import __version__, spend
from .collectors import calendar as calendar_cache
from .core import App
from .gateway.gateway import AUDIO_KEY, FAILED_KEY, KILL_KEY, PANEL_KEY, WATCH_KEY
from .hive import hud_bees
from .store import iso, now

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
BAD_STATES = ("DEGRADED", "DOWN")
QUIET_ACTIONS = ("show_panel", "request_owner", "deny_request")
# Bookkeeping, not agent work: saving secrets and the console password, acking alerts.
QUIET_PREFIXES = ("secret_", "console_password", "infra_watch:", "alert_")
MOODS = {
	"alert": {"status": "ATTENTION REQUIRED", "bpm": 67},
	"busy": {"status": "AGENTS WORKING", "bpm": 38},
	"calm": {"status": "ALL SYSTEMS NOMINAL", "bpm": 12},
}


# Stack states worth naming out loud, and how to say them.
SAY_STATE = {
	"DOWN": "down",
	"DEGRADED": "unhealthy",
	"UNREACHABLE": "unreachable",
	"STOPPED": "stopped",
	"PARTIAL": "partly stopped",
}


def _stack_trouble(snap: dict) -> str | None:
	"""'arrstack is unreachable, plex is partly stopped', or None when every stack is fine.
	Only the real stack name once (cadvisor@arrstack rides along with arrstack)."""
	seen: dict[str, str] = {}
	for s in snap["stacks"]:
		say = SAY_STATE.get(s["state"])
		if say and s.get("stack", s["name"]) not in seen:
			seen[s.get("stack", s["name"])] = say
	if not seen:
		return None
	return ", ".join(f"{name} is {say}" for name, say in seen.items())


def _services_phrase(svc: dict) -> str:
	if not svc["total"]:
		return "no stack data yet"
	if svc["up"] < svc["total"]:
		return f"{svc['up']} of {svc['total']} services are running"
	return f"all {svc['total']} services are up"


def status_sentence(snap: dict) -> str:
	"""A deterministic spoken summary, used without Claude (no key, budget spent, demo)."""
	parts = []
	svc = snap["services"]
	trouble = _stack_trouble(snap)
	parts.append(f"{trouble}; {_services_phrase(svc)}" if trouble else _services_phrase(svc))
	alerts = [i for i in snap.get("infra_issues") or [] if i.get("level") == "alert"]
	if alerts:
		parts.append(f"{len(alerts)} homelab alert{'s' if len(alerts) != 1 else ''} open")
	r = snap["renovate"]
	if r["pending"]:
		parts.append(
			f"{r['pending']} Renovate PR{'s' if r['pending'] != 1 else ''} open"
			+ (f", {r['majors']} needing review" if r["majors"] else "")
		)
	req = snap["requests"]["pending"]
	if req:
		parts.append(f"{req} request{'s' if req != 1 else ''} waiting for you")
	text = "; ".join(parts)
	return text[0].upper() + text[1:] + "."


def source_health(app: App) -> dict[str, dict[str, Any]]:
	intervals = {
		"portainer": app.config.portainer.interval_seconds,
		"prometheus": app.config.prometheus.interval_seconds,
		"gitea": app.config.gitea.interval_seconds,
		"kea": app.config.kea.interval_seconds,
	}
	enabled = {
		"portainer": app.config.portainer.enabled,
		"prometheus": app.config.prometheus.enabled,
		"gitea": app.config.gitea.enabled,
		"kea": app.config.kea.enabled,
	}
	rows = app.store.sources()
	out = {}
	for name, interval in intervals.items():
		if not enabled[name] and not app.demo:
			out[name] = {"ok": None, "age_s": None, "error": "disabled", "fresh": True}
			continue
		row = rows.get(name)
		if not row:
			out[name] = {"ok": False, "age_s": None, "error": "no data yet", "fresh": False}
			continue
		age = int(now() - (row["last_ok"] or row["ts"]))
		fresh = bool(row["ok"]) and age <= 3 * max(interval, 15)
		out[name] = {"ok": bool(row["ok"]), "age_s": age, "error": row["error"], "fresh": fresh}
	return out


def watcher_health(app: App) -> dict[str, dict[str, Any]]:
	"""Code-only watchers that report each check (not collectors, and not in the mood)."""
	cfg = app.config.media
	if not (cfg.enabled and cfg.grab_guard_enabled):
		return {"grab_guard": {"ok": None, "age_s": None, "error": "disabled", "fresh": True}}
	row = app.store.source("grab_guard")
	if not row:
		return {"grab_guard": {"ok": False, "age_s": None, "error": "no check yet", "fresh": False}}
	age = int(now() - (row["last_ok"] or row["ts"]))
	return {
		"grab_guard": {
			"ok": bool(row["ok"]),
			"age_s": age,
			"error": row["error"],
			"fresh": bool(row["ok"]) and age <= 3 * cfg.grab_guard_minutes * 60 + 120,
			"summary": (row.get("data") or {}).get("summary", ""),
		}
	}


def media_fresh(app: App) -> bool:
	"""True while the media collector's last poll succeeded (its issues are current)."""
	row = app.store.source("media")
	return bool(row is None or row.get("ok"))


# Which app fixes an infra issue, by its source (and, for media disks, by its key).
INFRA_LINK = {"proxmox": "proxmox", "portainer": "portainer", "kuma": "kuma"}
INFRA_APP = {
	"proxmox": "Proxmox",
	"portainer": "Portainer",
	"kuma": "Uptime Kuma",
	"storage": "NAS",
	"reolink": "NVR",
	"kea": "Kea DHCP",
	"media": "Sonarr/Radarr",
	"cybercommand": "cybercommand",
	"prometheus": "Prometheus",
}
MEDIA_LINK = {"tv": "sonarr", "movie": "radarr", "nzbget": "nzbget", "prowlarr": "prowlarr"}
# Media health checks whose next step is in a console card: (page, card data-key).
# Indexer problems are fixed from the Prowlarr card (Test All Indexers); a bad API key
# is updated on the Sonarr, Radarr & NZBGet card.
MEDIA_GOTO = {
	"IndexerStatusCheck": ("sources", "prowlarr"),
	"IndexerLongTermStatusCheck": ("sources", "prowlarr"),
	"IndexerRssCheck": ("sources", "prowlarr"),
	"IndexerSearchCheck": ("sources", "prowlarr"),
	"ApiKeyValidationCheck": ("sources", "media"),
}


def media_goto(key: str) -> dict | None:
	"""Where in the console an alert row jumps to, or None if its fix is elsewhere."""
	target = MEDIA_GOTO.get(key.partition(":health:")[2])
	return {"page": target[0], "card": target[1]} if target else None


def active_alerts(app: App, acked: bool = False) -> list[dict[str, Any]]:
	"""Every alert that turns the orb amber, one row each, for the console's Alerts card.
	acked=True: the ones the owner acknowledged instead (alertacks), listed apart and quiet.

	The Status card only had room for a truncated one-liner (12-05: a Radarr warning
	read as 'downloads: Radarr: Missing root fol...', with no hint where to fix it).
	Each row names the app, carries the full text and next step, and a link to the app.
	`goto` names the console card that holds the fix, when there is one: the row jumps there.
	Links come from config only (integrations.links), never from the issue text."""
	from .alertacks import acks, alert_id
	from .integrations.links import LABELS, url_for

	quiet = acks(app)

	def link(name: str | None) -> dict | None:
		url = url_for(app, name) if name else ""
		return {"label": "Open " + LABELS[name], "url": url} if url else None

	out: list[dict[str, Any]] = []
	if media_fresh(app):  # same rule as the mood: stale media issues aren't current
		for i in app.store.get("media_issues", []):
			if not i.get("alert", True):
				continue
			kind = str(i.get("key", "")).split(":", 1)[0]
			aid = alert_id("media", str(i.get("key", "")))
			if (aid in quiet) != acked:
				continue
			out.append(
				{
					"id": aid,
					"key": i.get("key"),
					"app": i.get("app") or kind,
					"message": i.get("message", ""),
					"todo": i.get("todo")
					or ("The watchdog is trying a fix." if i.get("fixable") else ""),
					"link": link(MEDIA_LINK.get(kind)),
					"goto": media_goto(str(i.get("key", ""))),
				}
			)
	for i in app.store.get("infra_issues", []):
		if i.get("level") != "alert":
			continue
		source, key = i.get("source", ""), str(i.get("key", ""))
		aid = alert_id("infra", key)
		if (aid in quiet) != acked:
			continue
		name = INFRA_LINK.get(source)
		if source == "media":  # arr-disk:tv:... / arr-disk:movie:...
			name = MEDIA_LINK.get(key.split(":")[1] if key.count(":") >= 2 else "")
		out.append(
			{
				"id": aid,
				"key": key,
				"app": INFRA_APP.get(source, source),
				"message": i.get("message", ""),
				"todo": "",
				"link": link(name),
				"goto": None,
			}
		)
	return out


def compute_mood(
	app: App, stacks: list[dict], bees: list[dict], pending: int, recent_actions: list[dict]
) -> tuple[str, list[str]]:
	"""Returns (mood, reasons). Order matters: alert beats busy beats calm."""
	gw = app.config.gateway
	reasons: list[str] = []
	kill = app.store.get(KILL_KEY, {"tripped": False})
	failed = app.store.get(FAILED_KEY, {})
	if kill.get("tripped"):
		reasons.append("stood down")
	# Budget reached (waiting on the owner) or auto-refilled within the last hour.
	if budget := spend.hud_reason(app):
		reasons.append(budget)
	if pending:
		reasons.append(f"{pending} request{'s' if pending != 1 else ''} waiting")
	if failed:
		reasons.append("still failing after restart: " + ", ".join(sorted(failed)))
	auto_restart = (
		gw.restart_mode == "execute" and app.config.agents.enabled and not kill.get("tripped")
	)
	unhandled = [
		s["name"]
		for s in stacks
		if s["state"] in BAD_STATES
		and s["name"] not in failed
		and (not auto_restart or s["stack"] in gw.excluded_stacks)
	]
	if unhandled:
		reasons.append("needs attention: " + ", ".join(unhandled))
	# Download problems the media collector has confirmed (watchdog may be fixing them).
	# A refused cybercommand login (alert False) isn't downloads failing: email only.
	# Only while the media source is reading: a failing source leaves its last issues in
	# the store, and repeating them as current had the orb quote Radarr for hours after it
	# went down (the source failure is its own issue).
	# Alerts the owner acknowledged stay quiet until they clear (alertacks).
	from .alertacks import is_acked

	if media_fresh(app):
		alerting = [
			i
			for i in app.store.get("media_issues", [])
			if i.get("alert", True) and not is_acked(app, "media", i["key"])
		]
		for issue in alerting[:3]:
			reasons.append("downloads: " + issue["message"][:120])
	# Failed backups and nearly full pools (warn-level ones wait for the brief).
	infra_alerts = [
		i
		for i in app.store.get("infra_issues", [])
		if i["level"] == "alert" and not is_acked(app, "infra", i["key"])
	]
	for issue in infra_alerts[:3]:
		reasons.append(f"{issue['source']}: " + issue["message"][:120])
	if reasons:
		return "alert", reasons

	handled = [s["name"] for s in stacks if s["state"] in BAD_STATES]
	if handled:
		reasons.append("recovering: " + ", ".join(handled))
	cutoff = now() - 300
	if any(
		a["ts"] >= cutoff
		and a["action"] not in QUIET_ACTIONS
		and not a["action"].startswith(QUIET_PREFIXES)
		and a["decision"] in ("executed", "proposed")
		for a in recent_actions
	):
		reasons.append("agent action in the last 5 minutes")
	working = [b["id"] for b in bees if b["state"] == "WORKING"]
	if working:
		reasons.append(f"{len(working)} bee{'s' if len(working) != 1 else ''} working")
	if reasons:
		return "busy", reasons
	return "calm", []


def build(app: App) -> dict[str, Any]:
	cfg = app.config
	src = app.store.sources()
	health = source_health(app)
	portainer = (src.get("portainer") or {}).get("data") or {}
	# A switched-off Prometheus leaves its last row behind; don't show frozen loads.
	prom = (
		((src.get("prometheus") or {}).get("data") or {})
		if cfg.prometheus.enabled or app.demo
		else {}
	)
	prom_ok = bool(prom) and bool((src.get("prometheus") or {}).get("ok"))
	container_list, container_source = container_rows(app, src)
	gitea = (src.get("gitea") or {}).get("data") or {}
	kea = (src.get("kea") or {}).get("data") or {}
	kuma = (src.get("kuma") or {}).get("data") or {}

	watch = app.store.get(WATCH_KEY, {})
	# Prometheus first; Portainer's Docker stats stand in while it's off or failing.
	loads = (prom.get("stack_load") if prom_ok else None) or portainer.get("stack_load") or {}
	stacks = []
	for s in portainer.get("stacks", []):
		if s["stack"] in cfg.portainer.hidden_stacks:
			continue
		label = "RESTART" if s["name"] in watch and s["state"] != "ONLINE" else s["state"]
		stacks.append(
			{
				"name": s["name"],
				"stack": s["stack"],
				"state": s["state"],
				"label": label,
				"load": loads.get(s["stack"], loads.get(s["name"], 0)),
			}
		)

	bees = hud_bees(app)
	requests = app.store.requests("pending", limit=20)
	actions = [a for a in app.store.audit_rows(limit=40) if a["action"] not in ("show_panel",)]
	mood, reasons = compute_mood(app, stacks, bees, len(requests), actions)
	status = MOODS[mood]["status"]
	if mood == "calm" and not all(h["fresh"] for h in health.values()):
		status = "PARTIAL TELEMETRY"

	kill = app.store.get(KILL_KEY, {"tripped": False})
	panel = app.store.get(PANEL_KEY)
	if panel and panel.get("until", 0) < now():
		panel = None
	brief = app.store.get("brief") or {}
	weather_row = src.get("weather") or {}
	weather = weather_row.get("data") if weather_row.get("ok") or weather_row.get("data") else None
	voice = app.store.get("voice_state") or {"state": "idle"}
	spent = spend.spent_today(app)

	snap = {
		"v": SCHEMA_VERSION,
		"ts": iso(now()),
		"name": cfg.general.assistant_name,
		"version": __version__,
		"owner": cfg.general.owner_name,
		"subtitle": cfg.hud.subtitle,
		"timezone": cfg.general.timezone,
		"demo": app.demo,
		"mood": mood,
		"mood_reasons": reasons,
		"alerts": active_alerts(app),
		"acked_alerts": active_alerts(app, acked=True),
		"status": status,
		"bpm": MOODS[mood]["bpm"],
		"metrics": _metrics(prom.get("metrics") if prom_ok else None, src)
		or prom.get("metrics")
		or {"cpu": None, "memory": None, "storage": None, "network": None},
		"services": portainer.get("services") or {"up": 0, "total": 0},
		"stacks": stacks,
		"environments": portainer.get("environments") or [],
		"renovate": gitea.get("renovate") or {"pending": 0, "ready": 0, "majors": 0},
		"leases": kea.get("leases"),
		# Uptime Kuma counts for the console chip (monitors themselves: kuma_status tool).
		"kuma": {**kuma["counts"], "total": kuma["total"]}
		if kuma.get("counts") and cfg.kuma.enabled
		else None,
		"bees": bees,
		"media_issues": [
			{k: i.get(k) for k in ("app", "message", "fixable", "since")}
			for i in app.store.get("media_issues", [])
		]
		if media_fresh(app)
		else [],
		# Failed Proxmox backups and storage over the warn line, alert first.
		"infra_issues": sorted(
			(
				{k: i.get(k) for k in ("level", "source", "message", "errors", "since")}
				for i in app.store.get("infra_issues", [])
			),
			key=lambda i: i["level"] != "alert",
		),
		"actions": [
			{
				"ts": iso(a["ts"]),
				"action": a["action"],
				"target": a["target"],
				"decision": a["decision"],
				"result": a["result"],
				"actor": a["actor"],
			}
			for a in actions[:8]
		],
		"requests": {
			"pending": len(requests),
			"items": [
				{"id": r["id"], "kind": r["kind"], "title": r["title"]} for r in requests[:5]
			],
		},
		"brief": {
			"greeting": brief.get("greeting") or f"Good day, {cfg.general.owner_name}.",
			"text": brief.get("text") or "Standing by.",
			"age_s": int(now() - brief["ts"]) if brief.get("ts") else None,
			"ts": iso(brief.get("ts")),
		},
		"killswitch": {
			"tripped": bool(kill.get("tripped")),
			"by": kill.get("by"),
			"ts": iso(kill.get("ts")),
		},
		"agents": {
			"enabled": cfg.agents.enabled,
			"budget_usd": spend.effective_budget(app),
			"refilled_usd": round(spend.refilled_today(app), 2),
			"spent_usd": round(spent, 3),
			"budget_reached": spent >= spend.effective_budget(app),
		},
		"voice": {
			"enabled": cfg.voice.enabled,
			"muted": bool((app.store.get("voice_muted") or {}).get("muted")),
			"state": voice.get("state", "idle"),
			"text": voice.get("text"),
		},
		"panel": panel,
		# Last play/stop command for the newscast; the HUD acts on each id once.
		"audio": app.store.get(AUDIO_KEY),
		"weather": weather,
		"calendar": calendar_cache.hud_days(app) if cfg.icloud.enabled else None,
		"devices": (src.get("devices") or {}).get("data") if cfg.devices.enabled else None,
		"media": _media_summary((src.get("media") or {}).get("data")),
		"jellyfin": (src.get("jellyfin") or {}).get("data") if cfg.jellyfin.enabled else None,
		"prowlarr": _prowlarr_summary((src.get("prowlarr") or {}).get("data"))
		if cfg.prowlarr.enabled
		else None,
		"containers": _containers(
			container_list, cfg.hud.containers_selected, portainer.get("stacks") or []
		),
		"containers_pinned": bool(cfg.hud.containers_selected),
		# Which source the container figures came from, for the HUD's freshness label.
		"containers_source": container_source,
		"last_exchange": _recent_exchange(app),
		"hud": {
			"motion_speed": cfg.hud.motion_speed,
			"pulse_speed": cfg.hud.pulse_speed,
			"left_screens": cfg.hud.left_screens,
			"left_seconds": cfg.hud.left_seconds,
			"right_screens": cfg.hud.right_screens,
			"right_seconds": cfg.hud.right_seconds,
			"ticker_seconds": cfg.hud.ticker_seconds,
		},
		"sources": health,
		"watchers": watcher_health(app),
	}
	snap["ticker"] = ticker_lines(snap)
	return snap


def _metrics(prom_metrics: dict | None, src: dict) -> dict | None:
	"""The four combined arcs: Prometheus when it has figures, else the Proxmox node."""
	if prom_metrics and any(v is not None for v in prom_metrics.values()):
		return prom_metrics
	devices = (src.get("devices") or {}).get("data") or {}
	for side in ("left", "right"):
		d = devices.get(side) or {}
		if d.get("kind") == "proxmox" and d.get("ok"):
			return {k: d.get(k) for k in ("cpu", "memory", "storage", "network")}
	return None


def container_rows(app: App, src: dict | None = None) -> tuple[list[dict], str | None]:
	"""Per-container CPU and memory, busiest first, and the source they came from:
	Prometheus (cAdvisor) while it answers, else Portainer's Docker stats."""
	src = app.store.sources() if src is None else src
	prom = src.get("prometheus") or {}
	if (app.config.prometheus.enabled or app.demo) and prom.get("ok"):
		rows = (prom.get("data") or {}).get("top_containers") or []
		if rows:
			return rows, "prometheus"
	rows = ((src.get("portainer") or {}).get("data") or {}).get("container_stats") or []
	return rows, "portainer" if rows else None


RUNNING_HEALTH = {"up", "starting", "unhealthy"}


def _containers(
	all_rows: list[dict], selected: list[str], stacks: list[dict] | None = None
) -> list[dict]:
	"""The containers screen: the pinned ones in their chosen order, or the busiest six.

	A pinned container with no figures gets a `state` from Portainer (running, stopped or
	unknown), so missing metrics are never shown as a stopped container."""
	if not selected:
		return all_rows[:6]
	by_key = {f"{c['name']}@{c['host']}": c for c in all_rows}
	by_name: dict[str, list[dict]] = {}
	for c in all_rows:
		by_name.setdefault(c["name"], []).append(c)
	seen: dict[str, list[tuple[str, str]]] = {}
	for st in stacks or []:
		for c in st.get("containers") or []:
			seen.setdefault(c["name"], []).append((st.get("environment") or "", c.get("health")))
	out = []
	for key in selected[:8]:
		name, _, host = key.partition("@")
		# Hosts differ by source (Prometheus instance vs Portainer environment), so a
		# name that appears once matches whatever host it's under.
		row = by_key.get(key) or (by_name[name][0] if len(by_name.get(name, [])) == 1 else None)
		if row:
			out.append(row)
			continue
		healths = [h for env, h in seen.get(name, []) if env == host] or [
			h for _, h in seen.get(name, [])
		]
		if not stacks or (healths and healths[0] == "unknown"):
			state = "unknown"
		elif healths and healths[0] in RUNNING_HEALTH:
			state = "running"
		else:
			state = "stopped"
		out.append(
			{
				"name": name,
				"host": host,
				"cpu": None,
				"mem_mb": None,
				"missing": True,
				"state": state,
			}
		)
	return out


def _prowlarr_summary(data: dict | None) -> dict | None:
	if not data:
		return None
	return {
		"counts": data.get("counts") or {},
		"totals": data.get("totals") or {},
		"problems": [
			{"name": i["name"], "state": i["state"], "until": i.get("disabled_until")}
			for i in data.get("indexers") or []
			if i["state"] not in ("ok", "disabled")
		],
		"warnings": [h["message"] for h in data.get("health") or [] if h.get("type") != "notice"],
	}


def _prowlarr_line(px: dict, tz: str) -> str | None:
	counts, problems = px.get("counts") or {}, px.get("problems") or []
	enabled = counts.get("enabled") or 0
	if not enabled:
		return None
	if problems:
		parts = []
		for x in problems[:3]:
			if x["state"] == "backing_off":
				when = _when(x.get("until"), tz)
				parts.append(f"{x['name']} is backing off" + (f" until {when}" if when else ""))
			else:
				parts.append(f"{x['name']} is failing")
		more = len(problems) - 3
		return (
			f"Prowlarr has {_n(len(problems))} of {_plural(enabled, 'indexer')} in trouble: "
			+ "; ".join(parts)
			+ (f"; and {_n(more)} more" if more > 0 else "")
			+ "."
		)
	totals = px.get("totals") or {}
	days = totals.get("days") or 7
	period = "this week" if days == 7 else f"in the last {_plural(days, 'day')}"
	who = (
		"Your one Prowlarr indexer is"
		if enabled == 1
		else "Both Prowlarr indexers are"
		if enabled == 2
		else f"All {_plural(enabled, 'Prowlarr indexer')} are"
	)
	return (
		f"{who} healthy; {period} they answered "
		f"{totals.get('queries', 0):,} searches and sent {totals.get('grabs', 0):,} grabs."
	)


def _media_summary(data: dict | None) -> dict | None:
	"""What the HUD needs from Sonarr/Radarr: downloads, missing, next up."""
	if not data:
		return None
	out = {}
	for kind in ("tv", "movie"):
		d = data.get(kind)
		if not d or d.get("error"):
			continue
		upcoming = [u for u in d.get("upcoming", []) if not u.get("has_file")]
		out[kind] = {
			"library": d.get("library"),
			"missing": d.get("missing"),
			"downloading": [
				q
				for q in d.get("queue", [])
				if q.get("status") in ("downloading", "queued", "paused", "delay")
			][:4],
			"queue_total": d.get("queue_total", 0),
			"next": upcoming[0] if upcoming else None,
			"warnings": len(d.get("health") or []),
		}
	recent = [r for kind in ("tv", "movie") for r in ((data.get(kind) or {}).get("recent") or [])]
	recent.sort(key=lambda r: r.get("when") or "", reverse=True)
	if out:
		out["recent"] = recent[:10]
	return out or None


def _recent_exchange(app: App) -> dict | None:
	ex = app.store.get("last_exchange")
	if ex and now() - ex.get("ts", 0) < 45:
		return {"q": ex.get("q"), "a": ex.get("a")}
	return None


ACTION_PHRASES = {
	"merge_renovate_pr": "merging",
	"restart_stack": "restarting",
	"redeploy_stack": "redeploying",
	"write_inbox_note": "writing the note",
	"email_report": "emailing the report",
	"request_owner": "asking you about",
	"escalate": "escalating",
	"add_media": "adding",
	"test_indexers": "testing",
	"run_renovate": "running",
	"play_news": "playing",
}
ACTORS = {
	"updates": "The Updates agent",
	"ops": "Ops",
	"scribe": "The Scribe",
	"researcher": "The Researcher",
	"owner": "You",
	"tom": "You",  # actor id used by earlier versions
	"gateway": "The gateway",
}
NUMBERS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]


def _n(count: int) -> str:
	return NUMBERS[count] if 0 <= count < len(NUMBERS) else str(count)


def _plural(count: int, word: str) -> str:
	return f"{_n(count)} {word}{'' if count == 1 else 's'}"


def _target(t: str | None) -> str:
	"""homelab/stacks#34 -> stacks #34; movie:Dune (2021) -> Dune (2021)."""
	t = (t or "").split("/")[-1]
	if ":" in t and t.split(":", 1)[0] in ("tv", "movie"):
		t = t.split(":", 1)[1]
	return t.replace("#", " #")


def _when(iso_ts: str | None, tz_name: str) -> str:
	"""An air or release time as a person would say it: tonight at 9 pm, Tuesday, 12 November."""
	if not iso_ts:
		return ""
	from datetime import datetime
	from zoneinfo import ZoneInfo

	try:
		tz = ZoneInfo(tz_name)
		when = datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).astimezone(tz)
	except (ValueError, KeyError):
		return ""
	today = datetime.now(tz).date()
	days = (when.date() - today).days
	hour = (
		when.strftime("%-I %p").lower() if when.minute == 0 else when.strftime("%-I:%M %p").lower()
	)
	if days == 0:
		return f"tonight at {hour}" if when.hour >= 17 else f"today at {hour}"
	if days == 1:
		return f"tomorrow at {hour}"
	if 1 < days < 7:
		return f"on {when.strftime('%A')} at {hour}"
	return f"on {when.strftime('%A %-d %B')}"


def _eta(timeleft: str | None) -> str:
	"""Sonarr/Radarr timeleft '01:23:45' (or '1.02:03:04') -> 'about 1 hour 24 minutes left'."""
	if not timeleft:
		return ""
	try:
		days = 0
		if "." in timeleft.split(":")[0]:
			d, timeleft = timeleft.split(".", 1)
			days = int(d)
		h, m, sec = (int(float(x)) for x in timeleft.split(":"))
	except ValueError:
		return ""
	minutes = days * 1440 + h * 60 + m + (1 if sec >= 30 else 0)
	if minutes < 1:
		return "almost done"
	if minutes < 60:
		return f"about {_plural(minutes, 'minute')} left"
	hours, mins = divmod(minutes, 60)
	return f"about {_plural(hours, 'hour')}" + (f" {mins} minutes" if mins else "") + " left"


def _local_hour(tz_name: str) -> int:
	from datetime import datetime
	from zoneinfo import ZoneInfo

	try:
		return datetime.now(ZoneInfo(tz_name)).hour
	except (ValueError, KeyError):
		return 12


def _status_line(snap: dict) -> str:
	svc, stacks = snap["services"], snap["stacks"]
	trouble = _stack_trouble(snap)
	if trouble:
		first = f"{trouble[0].upper()}{trouble[1:]}, with {svc['up']} of {svc['total']} services running"
	elif svc["total"] and svc["up"] < svc["total"]:
		first = f"{svc['up']} of {svc['total']} services are running"
	elif svc["total"]:
		first = f"All {svc['total']} services across {_plural(len(stacks), 'stack')} are running normally"
	else:
		first = "I have no stack data yet"
	r = snap["renovate"]
	if r["pending"]:
		second = (
			f"{_plural(r['pending'], 'Renovate update')} {'is' if r['pending'] == 1 else 'are'} open"
			+ (
				f", {_n(r['majors'])} of which need{'s' if r['majors'] == 1 else ''} your review"
				if r["majors"]
				else ""
			)
		)
	else:
		second = "Renovate has nothing waiting"
	return f"{first}, and {second}."


def _action_line(a: dict, assistant: str) -> str:
	actor = ACTORS.get(a["actor"], assistant if a["actor"] == "chief" else a["actor"].capitalize())
	what = f"{ACTION_PHRASES[a['action']]} {_target(a['target'])}".strip()
	result = (a.get("result") or "").rstrip(".")
	if a["action"] == "request_owner":
		return f"{actor} asked for your decision on {_target(a['target'])}; see Requests in the console."
	if a["decision"] == "executed":
		return f"{actor} finished {what}" + (
			f": {result}." if result and result not in ("ok", "done") else "."
		)
	if a["decision"] == "proposed":
		return f"{actor} proposed {what}; it's waiting for your approval in the console."
	if a["decision"] == "denied":
		return f"{actor} tried {what}, but the gateway stopped it" + (
			f": {result}." if result else "."
		)
	return f"{actor} tried {what}, but it failed" + (f": {result}." if result else ".")


def ticker_lines(snap: dict) -> list[str]:
	"""Rotating footer lines: live status first, then whatever is worth knowing now."""
	tz, name = snap.get("timezone") or "UTC", (snap.get("name") or "Friday").title()
	lines = [_status_line(snap)]

	acts = [a for a in snap["actions"] if a["action"] in ACTION_PHRASES]
	if acts:
		lines.append(_action_line(acts[0], name))

	infra = snap.get("infra_issues") or []
	if infra:
		more = f" ({_n(len(infra) - 1)} more in the console)" if len(infra) > 1 else ""
		lines.append(f"Heads up: {infra[0]['message']}.{more}")

	reqs = snap["requests"]["items"]
	if reqs:
		count = snap["requests"]["pending"]
		lines.append(
			(
				f"One request needs your decision: {reqs[0]['title']}."
				if count == 1
				else f"{_n(count).capitalize()} requests need your decision, starting with: {reqs[0]['title']}."
			)
			+ " You'll find it under Requests in the console."
		)

	w = snap.get("weather")
	if w and w.get("temp") is not None:
		place = w["place"].split(",")[0] if w.get("place") else "outside"
		text = f"In {place} it's {w['temp']}{w['unit']} and {w['text'].lower()}"
		if w.get("feels") is not None and abs(w["feels"] - w["temp"]) >= 3:
			text += f", feeling more like {w['feels']}"
		text += "."
		if w.get("high") is not None and w.get("low") is not None:
			text += f" Today's high is {w['high']} and the low {w['low']}"
			if w.get("rain_chance") is not None:
				text += f", with a {w['rain_chance']}% chance of rain"
			if w.get("wind") is not None:
				text += f" and winds around {w['wind']} {w.get('wind_unit', '')}".rstrip()
			text += "."
		lines.append(text)

	media = snap.get("media") or {}
	downloads = [q for k in ("tv", "movie") for q in (media.get(k) or {}).get("downloading", [])]
	if downloads:
		parts = []
		for q in downloads[:3]:
			eta = _eta(q.get("eta"))
			if q.get("status") == "downloading":
				parts.append(f"{q['title']} is {q['pct']}% done" + (f", {eta}" if eta else ""))
			else:
				parts.append(f"{q['title']} is {q.get('status') or 'queued'}")
		more = len(downloads) - 3
		lines.append(
			f"Downloading {_plural(len(downloads), 'item')}: "
			+ "; ".join(parts)
			+ (f"; and {_n(more)} more waiting" if more > 0 else "")
			+ "."
		)
	for p in ((snap.get("jellyfin") or {}).get("now_playing") or [])[:2]:
		what = f"{p['title']} {p['detail']}".strip() if p.get("kind") == "Episode" else p["title"]
		where = f" on {p['device']}" if p.get("device") else ""
		state = "paused" if p.get("paused") else "watching"
		progress = f", {p['pct']}% through" if p.get("pct") is not None else ""
		left = (
			f" with about {_plural(p['left_min'], 'minute')} to go"
			if p.get("left_min") and not p.get("paused")
			else ""
		)
		lines.append(
			f"On Jellyfin, {p.get('user') or 'someone'} is {state} {what}{where}{progress}{left}."
			+ (" It's transcoding." if p.get("transcoding") else "")
		)
	px = snap.get("prowlarr")
	if px:
		line = _prowlarr_line(px, tz)
		if line:
			lines.append(line)
		if px.get("warnings"):
			lines.append(f"Prowlarr warns: {px['warnings'][0]}")
	nxt = (media.get("tv") or {}).get("next")
	if nxt:
		when = _when(nxt.get("when"), tz)
		lines.append(
			f"The next episode on your list is {nxt['title']}"
			+ (f", airing {when}" if when else "")
			+ "."
		)
	nxt = (media.get("movie") or {}).get("next")
	if nxt:
		when = _when(nxt.get("when"), tz)
		lines.append(
			f"The next movie on your list is {nxt['title']}"
			+ (f", released {when}" if when else "")
			+ "."
		)

	busiest = [c for c in snap.get("containers") or [] if c.get("cpu") is not None]
	if busiest:
		c = max(busiest, key=lambda c: c["cpu"])
		mem = c.get("mem_mb")
		mem_text = (
			""
			if mem is None
			else (
				f" and {mem / 1000:.1f} GB of memory" if mem >= 1000 else f" and {mem} MB of memory"
			)
		)
		lines.append(
			f"The busiest container right now is {c['name']} on {c['host']}, using {c['cpu']}% CPU{mem_text}."
		)

	brief = snap["brief"]
	if (
		brief.get("text")
		and brief["text"] != "Standing by."
		and brief.get("age_s") is not None
		and brief["age_s"] < 6 * 3600
		and _local_hour(tz) < 12
	):
		lines.append(brief["text"])  # an old brief describes a world that has moved on
	return lines


class SnapshotHub:
	"""Holds WebSocket clients; rebuilds and broadcasts on bus events (debounced) and on a timer."""

	def __init__(self, app: App):
		self.app = app
		self.clients: set[WebSocket] = set()
		self.latest: dict[str, Any] | None = None

	def current(self) -> dict[str, Any]:
		if self.latest is None:
			self.latest = build(self.app)
		return self.latest

	async def register(self, ws: WebSocket) -> None:
		self.clients.add(ws)
		await ws.send_json(self.current())

	def unregister(self, ws: WebSocket) -> None:
		self.clients.discard(ws)

	async def broadcast(self) -> None:
		try:
			self.latest = build(self.app)
		except Exception:  # noqa: BLE001 - a bad build must not kill the hub
			log.exception("snapshot build failed")
			return
		dead = []
		for ws in list(self.clients):
			try:
				await ws.send_json(self.latest)
			except Exception:  # noqa: BLE001
				dead.append(ws)
		for ws in dead:
			self.clients.discard(ws)

	async def run(self) -> None:
		q = self.app.bus.subscribe()
		try:
			while True:
				with contextlib.suppress(TimeoutError):
					await asyncio.wait_for(q.get(), timeout=15)
					# Debounce bursts (one poll emits several events).
					await asyncio.sleep(0.3)
					while not q.empty():
						q.get_nowait()
				await self.broadcast()
		finally:
			self.app.bus.unsubscribe(q)
