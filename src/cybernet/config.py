"""Runtime configuration, edited through the UI and stored in SQLite.

Secrets (tokens, passwords) are not part of this model. They live encrypted in
the `secrets` table and are referenced by name; see `Vault`.
"""

import base64
import json
import logging
import os
import re
import secrets as pysecrets
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, Field, field_validator, model_validator

from .ledger import Ledger, fingerprint
from .store import Store, now

log = logging.getLogger(__name__)


def normalize_hhmm(v: Any) -> Any:
	"""Store schedule times as zero-padded 24-hour HH:MM.

	Schedulers compare these as strings against now's "%H:%M", so "0705" or "7:05"
	would sort wrong and fire at the wrong time. Accepts 705, 0705, 7:05 and 07:05;
	anything else is rejected rather than guessed at.
	"""
	if not isinstance(v, str):
		return v
	s = v.strip().replace(".", ":")
	if ":" in s:
		h, _, m = s.partition(":")
	elif s.isdigit() and len(s) in (3, 4):
		h, m = s[:-2], s[-2:]
	else:
		raise ValueError(f"Time must be HH:MM (24-hour), got {v!r}")
	if not (
		h.isdigit() and m.isdigit() and len(m) == 2 and 0 <= int(h) <= 23 and 0 <= int(m) <= 59
	):
		raise ValueError(f"Time must be HH:MM (24-hour), got {v!r}")
	return f"{int(h):02d}:{m}"


CONFIG_KEY = "config"
OLD_TOP_CONTAINERS_QUERY = (
	'topk(8, sum by (name, instance) (rate(container_cpu_usage_seconds_total{name!=""}[2m])) * 100)'
)


class GeneralConfig(BaseModel):
	"""Identity and global switches."""

	assistant_name: str = "Friday"
	owner_name: str = "Alex"
	timezone: str = "UTC"
	demo_mode: bool = True
	# Free text for the agents' system prompt: your hosts, what runs where, anything they
	# should know about the homelab. Example: "Portainer stacks run on core and media,
	# both LXCs on the Proxmox host pve; Kea DHCP on net; backups go to the NAS."
	homelab_notes: str = Field(default="", max_length=2000)
	# Where the owner opens the console; alert emails link to it.
	console_url: str = "http://localhost:8800"
	# Off-host dead man's switch (heartbeat.py): how often to ping heartbeat_url (vault).
	heartbeat_interval_seconds: int = Field(default=60, ge=30, le=3600)


class PortainerConfig(BaseModel):
	"""Portainer EE API. The read token belongs to a read-only Portainer user; the
	write token is used only by the gateway."""

	enabled: bool = True
	url: str = "https://portainer.example.com"
	verify_tls: bool = True
	interval_seconds: int = 15
	# Portainer environment names to watch (the stable join key; numeric ids change).
	environments: list[str] = Field(default_factory=lambda: ["local"])
	# Stacks hidden from the HUD (still collected).
	hidden_stacks: list[str] = Field(default_factory=list)
	# Containers that run a job and exit 0 by design (Renovate). Any other container that
	# exits 0 was stopped (by hand, or by a failed dependency) and counts as stopped:
	# still in the service total, reported, but never auto-restarted.
	one_shot_containers: list[str] = Field(default_factory=lambda: ["renovate"])
	# When Prometheus is off or has no cAdvisor data, read each running container's CPU and
	# memory from Portainer (Docker stats) for the HUD's containers screen and stack load.
	container_stats: bool = True


class PrometheusConfig(BaseModel):
	"""PromQL sources for the four HUD arcs and per-stack load."""

	enabled: bool = True
	url: str = "http://prometheus:9090"
	interval_seconds: int = 15
	network_capacity_mbps: int = 1000
	# Scrape targets that are down become warnings (an exporter or cAdvisor gone).
	down_targets_query: str = "up == 0"
	cpu_query: str = '100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle"}[2m])))'
	memory_query: str = (
		"100 * (1 - sum(node_memory_MemAvailable_bytes) / sum(node_memory_MemTotal_bytes))"
	)
	storage_query: str = (
		'100 * max(1 - node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs|ramfs"}'
		' / node_filesystem_size_bytes{fstype!~"tmpfs|overlay|squashfs|ramfs"})'
	)
	network_query: str = (
		'sum(rate(node_network_receive_bytes_total{device!~"lo|veth.*|docker.*|br-.*"}[2m])'
		' + rate(node_network_transmit_bytes_total{device!~"lo|veth.*|docker.*|br-.*"}[2m])) * 8'
	)
	# Busiest containers for the HUD's right panel (cAdvisor). Labels used: name, instance.
	# Every container's CPU (not just the top few), so any of them can be pinned on the HUD.
	top_containers_cpu_query: str = (
		'sum by (name, instance) (rate(container_cpu_usage_seconds_total{name!=""}[2m])) * 100'
	)
	top_containers_memory_query: str = (
		'sum by (name, instance) (container_memory_working_set_bytes{name!=""})'
	)
	# Optional: CPU % per compose project from cAdvisor. Result label must be `stack`.
	stack_load_query: str = (
		"label_replace(sum by (container_label_com_docker_compose_project)"
		" (rate(container_cpu_usage_seconds_total[2m])) * 100,"
		' "stack", "$1", "container_label_com_docker_compose_project", "(.+)")'
	)


class GiteaConfig(BaseModel):
	"""Gitea API for Renovate PRs. Read token: repository Read only (pull requests are in the repository scope)."""

	enabled: bool = True
	url: str = "http://gitea:3000"
	interval_seconds: int = 60
	repos: list[str] = Field(default_factory=lambda: ["homelab/stacks"])
	renovate_author: str = "renovate-bot"
	# A PR counts as Renovate's only if the author matches AND its branch has this prefix,
	# so PRs a person opens from the same account never qualify for auto-merge.
	renovate_branch_prefix: str = "renovate/"
	# Commit status contexts that must be green. Empty = combined status must be success.
	required_checks: list[str] = Field(default_factory=list)
	# With no CI at all (no statuses reported), allow merges anyway?
	allow_merge_without_ci: bool = False


class KeaConfig(BaseModel):
	"""Kea dhcp4 HTTP control listener (Kea 3: commands go straight to dhcp4)."""

	enabled: bool = True
	url: str = "http://kea:8004"
	username: str = ""
	interval_seconds: int = 60
	# Presence: the owner counts as home while one of these phones holds a live lease it
	# has renewed recently. A phone renews at half its lease lifetime, so "recently" means
	# within valid_lft / 2 + presence_grace_seconds. iOS private Wi-Fi addresses work
	# when set to Fixed (not Rotating) for the home network. Empty = presence unknown.
	presence_macs: list[str] = Field(default_factory=list)
	presence_grace_seconds: int = Field(default=600, ge=60, le=7200)
	# Pool use that's worth hearing about: warn at the first, alert at the second (a full
	# pool means new devices get no address).
	pool_warn_pct: int = Field(default=85, ge=50, le=99)
	pool_alert_pct: int = Field(default=95, ge=50, le=100)


class WeatherConfig(BaseModel):
	"""Open-Meteo forecast for the HUD header (free, no key)."""

	enabled: bool = True
	place: str = ""
	latitude: float | None = None
	longitude: float | None = None
	units: Literal["fahrenheit", "celsius"] = "fahrenheit"
	interval_seconds: int = 600


class KumaConfig(BaseModel):
	"""Uptime Kuma 2.x: monitors read from /metrics (API key), alerts pushed by its webhook."""

	enabled: bool = False
	url: str = "http://uptime-kuma:3001"
	verify_tls: bool = True
	interval_seconds: int = Field(default=60, ge=15, le=3600)
	# Monitor names to leave out (e.g. ones that are meant to be down), one per line.
	ignore_monitors: list[str] = Field(default_factory=list)
	# Warn this many days before a monitored site's TLS certificate expires.
	cert_warn_days: int = Field(default=14, ge=1, le=90)


class NewsConfig(BaseModel):
	"""Headlines for "read my news": RSS feeds, read on demand (no key)."""

	enabled: bool = True
	# RSS/Atom feed URLs, one per line. The first is read when no feed is named.
	feeds: list[str] = Field(
		default_factory=lambda: ["https://feeds.bbci.co.uk/news/world/rss.xml"]
	)
	headlines: int = Field(default=8, ge=1, le=25)
	# Podcast played for "play the news": the newest episode's audio, on the HUD.
	# Default: NPR News Now (about 5 minutes, refreshed every hour).
	podcast_feed: str = "https://feeds.npr.org/500005/podcast.xml"
	# GNews (gnews.io): top headlines by category and news search. Needs the GNews API
	# key; the free plan allows 100 requests a day, so results are cached 10 minutes.
	gnews_enabled: bool = True
	gnews_country: str = "us"
	# Daily report: the morning's top headlines from the first feed (titles only).
	in_daily_report: bool = False
	report_headlines: int = Field(default=5, ge=1, le=15)


DEFAULT_MAINTENANCE = [
	"Proxmox and LXC updates | second saturday of the month | homelab | proxmox",
	"Test-restore a backup | every 90 days | homelab | proxmox",
	"Pi-hole update and gravity check | every 30 days | homelab",
	"NAS SMART long test | first sunday of the month | homelab",
	"Rotate API tokens | every 180 days | homelab",
	"HVAC filter | every 90 days | household",
	"Smoke detector batteries | yearly 11-01 | household",
	"Tundra oil change | every 6 months | household",
]


class MaintenanceConfig(BaseModel):
	"""Recurring maintenance reminders (maintenance.py): one task per line,
	'Name | schedule | area | link'."""

	enabled: bool = True
	tasks: list[str] = Field(default_factory=lambda: list(DEFAULT_MAINTENANCE))
	# The daily report lists tasks coming due within this many days.
	report_days_ahead: int = Field(default=7, ge=0, le=60)

	@field_validator("tasks")
	@classmethod
	def _valid_lines(cls, v: list[str]) -> list[str]:
		from .maintenance import parse_line, slugify  # lazy: maintenance imports core

		lines = [s.strip() for s in v if s.strip()]
		slugs = [slugify(s.split("|")[0]) for s in lines]
		for s in lines:
			parse_line(s)  # ValueError -> the console shows which line and why
		dup = {x for x in slugs if slugs.count(x) > 1}
		if dup:
			raise ValueError(f"two tasks share a name: {', '.join(sorted(dup))}")
		return lines


class SportsConfig(BaseModel):
	"""Scores and schedules from ESPN's public site API (unofficial, no key)."""

	enabled: bool = True
	# "My teams": names as you'd say them. Matched against each league's team list.
	my_teams: list[str] = Field(default_factory=list)
	# ESPN league keys searched when matching a team name.
	leagues: list[Literal["nfl", "college-football", "nba", "mlb", "nhl"]] = Field(
		default_factory=lambda: ["nfl"]
	)
	# Daily report: each of my teams' last result and next game.
	in_daily_report: bool = False


class ResearchConfig(BaseModel):
	"""Web search, done by a separate Researcher agent that has no homelab tools and
	no gateway actions. Serper (Google results, needs the Serper API key) is the
	default; Anthropic's own search is off unless switched on here."""

	serper_enabled: bool = True
	serper_results: int = Field(default=6, ge=1, le=10)
	# Anthropic server-side search: $10 per 1,000 searches plus tokens, in the daily budget.
	anthropic_search: bool = False
	max_searches_per_run: int = Field(default=3, ge=1, le=10)
	# Optional: never use results from these domains (bare domains, no scheme).
	blocked_domains: list[str] = Field(default_factory=list)


Metric = Literal["cpu", "memory", "storage", "network"]


class DeviceConfig(BaseModel):
	"""One physical machine shown on one side of the orb."""

	label: str
	kind: Literal["proxmox", "node_exporter", "off"] = "off"
	url: str = ""
	verify_tls: bool = False
	# Proxmox API token id, e.g. cybernet@pve!hud (the secret is stored separately).
	proxmox_token_id: str = ""
	proxmox_node: str = ""
	# node_exporter only: which mount counts as "storage" (empty = largest filesystem).
	storage_path: str = ""
	# node_exporter only: smartctl_exporter /metrics on the same box (deploy/nas), for
	# per-drive health. Empty = no drive checks.
	smart_url: str = ""
	link_mbps: int = 1000
	top_metric: Metric = "cpu"
	bottom_metric: Metric = "memory"


class DevicesConfig(BaseModel):
	"""The orb's four arcs: left device on the left, right device on the right."""

	enabled: bool = True
	interval_seconds: int = 15
	left: DeviceConfig = Field(
		default_factory=lambda: DeviceConfig(
			label="PROXMOX",
			kind="proxmox",
			url="https://proxmox:8006",
			top_metric="cpu",
			bottom_metric="memory",
		)
	)
	right: DeviceConfig = Field(
		default_factory=lambda: DeviceConfig(
			label="NAS",
			kind="node_exporter",
			url="http://nas:9100/metrics",
			smart_url="http://nas:9633/metrics",
			top_metric="cpu",
			bottom_metric="storage",
		)
	)
	# Health watch: failed Proxmox backup jobs and storage filling up, on both devices.
	health_enabled: bool = True
	health_interval_seconds: int = Field(default=300, ge=60, le=3600)
	# How far back to look for vzdump runs; a bit over a day covers a nightly job.
	backup_lookback_hours: int = Field(default=26, ge=1, le=168)
	# A vzdump still running after this long is stuck (last night's hung on dead NFS).
	backup_stuck_hours: int = Field(default=4, ge=1, le=48)
	# A device (Proxmox API, NAS exporter) or a data source failing for longer than this
	# becomes an issue; shorter blips are ignored.
	down_grace_seconds: int = Field(default=180, ge=30, le=3600)
	# A pool at or above warn goes in the brief and daily report; at alert, the orb
	# turns amber and the owner gets an email.
	storage_warn_pct: int = Field(default=85, ge=50, le=99)
	storage_alert_pct: int = Field(default=95, ge=50, le=100)
	# A drive at or above this temperature is a warning (NAS drives are rated to ~60 °C).
	disk_temp_warn_c: int = Field(default=55, ge=35, le=70)


class MediaConfig(BaseModel):
	"""Sonarr (TV) and Radarr (movies) on arrstack."""

	enabled: bool = True
	sonarr_url: str = "http://sonarr:8989"
	radarr_url: str = "http://radarr:7878"
	interval_seconds: int = 120
	# Empty = the first quality profile / root folder each app lists.
	sonarr_quality_profile: str = ""
	sonarr_root_folder: str = ""
	radarr_quality_profile: str = ""
	radarr_root_folder: str = ""
	search_on_add: bool = True
	add_daily_limit: int = 20
	# NZBGet, the download client both apps use (JSON-RPC, password under secrets).
	nzbget_enabled: bool = True
	nzbget_url: str = "http://nzbget:6789"
	nzbget_username: str = "nzbget"
	# Where NZBGet runs, for the watchdog's restart (Portainer stack and container name).
	nzbget_stack: str = "arrstack"
	nzbget_container: str = "nzbget"
	# Where Sonarr and Radarr run, for the watchdog's restart of an app that is stuck.
	arr_stack: str = "arrstack"
	sonarr_container: str = "sonarr"
	radarr_container: str = "radarr"
	# Watchdog: an issue must show on this many polls in a row before anything acts,
	# so one slow answer isn't a restart.
	watch_polls: int = Field(default=2, ge=1, le=10)
	# Indexer, import-list and notification status warnings are the apps backing off a
	# provider after a failed request (5 min, then 15, 30, 1 h...). Most clear on their
	# own, so they must last this long before the owner hears. Failing for 6 h+ is its own
	# check (IndexerLongTermStatusCheck) and still alerts after watch_polls.
	backoff_alert_minutes: int = Field(default=60, ge=5, le=1440)
	# After each restart, how long NZBGet and the apps get to come back before the next
	# step (or, after the last one, before the owner is told).
	fix_wait_seconds: int = Field(default=120, ge=30, le=600)
	fix_cooldown_minutes: int = Field(default=30, ge=5, le=1440)
	fix_daily_limit: int = Field(default=3, ge=0, le=20)
	# NZBGet free space below this is reported (a restart can't fix a full disk).
	low_disk_gb: int = Field(default=20, ge=1, le=10000)
	# Repeat-grab guard. Indexers such as NZBFinder warn, then close, accounts that
	# fetch the identical NZB over and over. A release grabbed repeat_grab_limit times
	# within repeat_grab_hours is removed from the queue and blocklisted (the app picks
	# another release), and the owner gets an email.
	grab_guard_enabled: bool = True
	grab_guard_minutes: int = Field(default=5, ge=1, le=60)
	repeat_grab_limit: int = Field(default=2, ge=2, le=10)
	repeat_grab_hours: int = Field(default=24, ge=1, le=72)
	# A download waiting on an unavailable download client this long is dropped (not
	# blocklisted): every retry fetches its NZB from the indexer again. 0 = never.
	stuck_pending_minutes: int = Field(default=60, ge=0, le=1440)
	stop_daily_limit: int = Field(default=30, ge=0, le=200)


class JellyfinConfig(BaseModel):
	"""Jellyfin media server: now playing and library size (read-only)."""

	enabled: bool = True
	url: str = "http://jellyfin:8096"
	interval_seconds: int = 20


class ProwlarrConfig(BaseModel):
	"""Prowlarr indexer manager: indexer health and stats, search, and testing indexers."""

	enabled: bool = True
	url: str = "http://prowlarr:9696"
	interval_seconds: int = 300
	# Window for the per-indexer query/grab counts.
	stats_days: int = Field(default=7, ge=1, le=90)
	# Agent-started "test all indexers" runs per day (each one hits every indexer's API).
	test_daily_limit: int = Field(default=6, ge=0, le=100)


class HiveConfig(BaseModel):
	"""Push endpoint for hive bee events."""

	enabled: bool = True
	stale_minutes: int = 10
	# Bees in REAPED state disappear from the HUD after this long.
	reaped_linger_minutes: int = 30
	max_shown: int = 6


ActionMode = Literal["off", "propose", "execute"]


class GatewayConfig(BaseModel):
	"""Allowlist rules. Every write passes through these."""

	merge_mode: ActionMode = "propose"
	restart_mode: ActionMode = "propose"
	redeploy_mode: ActionMode = "propose"
	note_mode: ActionMode = "execute"
	# Adding a show or movie you asked for by voice: low risk, so it acts by default.
	media_mode: ActionMode = "execute"
	# Testing Prowlarr's indexers only reads from them, so it acts by default.
	prowlarr_mode: ActionMode = "execute"
	# The media watchdog restarting NZBGet, Sonarr or Radarr when downloads stall. Pinned
	# to those three containers (media.*_container), each with its own cooldown and daily
	# limit. It acts without asking by default; the owner hears only if it stays broken.
	download_fix_mode: ActionMode = "execute"
	# Scribe's daily and incident reports, emailed to the report account's own mailbox.
	report_mode: ActionMode = "execute"
	# Agent-sent reports per day (1 daily + incidents). Past this, a request opens for the owner
	# carrying the report, so nothing is lost and a runaway loop can't flood the inbox.
	report_daily_limit: int = Field(default=6, ge=0, le=50)
	merge_daily_limit: int = 10
	# On-demand Renovate runs: starts the same one-shot container the cron starts, so
	# updates land now instead of at the next scheduled run. Low risk: Renovate's own
	# rules (automerge, never_auto_merge) and the merge allowlist still apply.
	renovate_mode: ActionMode = "execute"
	renovate_stack: str = "renovate"
	renovate_container: str = "renovate"
	renovate_daily_limit: int = Field(default=6, ge=0, le=50)
	# Minimum gap between agent-started runs; a run takes a few minutes anyway.
	renovate_cooldown_minutes: int = Field(default=10, ge=0, le=1440)
	treat_zero_minor_as_major: bool = True
	allow_digest_updates: bool = True
	# Images/packages that always go to the owner, whatever the bump (mirrors renovate.json's
	# automerge: false rules). Matched case-insensitively against the changed lines and title.
	never_auto_merge: list[str] = Field(default_factory=lambda: ["plex"])
	restart_cooldown_minutes: int = 60
	unhealthy_checks: int = 2
	# A container younger than this, or a stack deployed within the deploy window, is never
	# restarted: it is probably still starting.
	startup_grace_seconds: int = 120
	deploy_window_seconds: int = 300
	excluded_stacks: list[str] = Field(
		default_factory=lambda: ["cybernet", "monitoring", "nginx-proxy-manager"]
	)
	# Who redeploys after a merge: Portainer GitOps polling, or this gateway.
	redeploy_owner: Literal["portainer", "gateway"] = "portainer"
	# Repo path prefix -> Portainer stack name, used to link a merge to a redeploy.
	stack_paths: dict[str, str] = Field(
		default_factory=lambda: {
			"core/monitoring/": "monitoring",
			"core/renovate/": "renovate",
			"arrstack/": "arrstack",
		}
	)


class AgentsConfig(BaseModel):
	"""Claude-backed agents."""

	enabled: bool = True
	chief_model: str = "claude-opus-5-5"
	triage_model: str = "claude-sonnet-5-5"
	# Spoken turns: Sonnet starts answering much sooner than Opus, and that wait
	# repeats on every tool round trip. Typed chats keep using chief_model.
	voice_model: str = "claude-sonnet-5-5"
	chief_effort: Literal["low", "medium", "high"] = "low"
	# Medium suits multi-step tool use (read logs, then decide) on Sonnet 5.5.
	triage_effort: Literal["low", "medium", "high"] = "medium"
	voice_effort: Literal["low", "medium", "high"] = "low"
	daily_budget_usd: float = 5.0
	# When today's cap is hit: ON adds budget_refill_usd by itself (at most
	# budget_auto_refills_per_day times, then it asks); OFF always asks the owner to approve.
	# Either way the owner gets an email and a HUD alert.
	budget_auto_refill: bool = False
	budget_refill_usd: float = Field(default=5.0, gt=0, le=100)
	budget_auto_refills_per_day: int = Field(default=1, ge=0, le=5)
	# When the budget is spent, may the Chief still answer by voice (read-only)?
	voice_after_budget: bool = False
	# How much Friday says. terse: one sentence, two at most; brief: two or three;
	# normal: a short paragraph when the question deserves it.
	reply_length: Literal["terse", "brief", "normal"] = "terse"
	server_fallbacks: bool = True
	ops_enabled: bool = True
	updates_enabled: bool = True
	scribe_enabled: bool = True
	brief_time: str = "07:00"
	# 07:05 so the report carries last night's camera activity (window ends 07:00).
	daily_note_time: str = "07:05"
	max_tool_turns: int = 12

	_hh_mm = field_validator("brief_time", "daily_note_time", mode="before")(
		lambda cls, v: normalize_hhmm(v)
	)

	# USD per million tokens: input, output, cache read, cache write (5 min).
	pricing: dict[str, list[float]] = Field(
		default_factory=lambda: {
			"claude-opus-5-5": [4.0, 20.0, 0.20, 5.0],
			"claude-sonnet-5-5": [2.0, 10.0, 0.20, 2.5],
			"claude-haiku-5-5": [0.10, 0.50, 0.01, 0.125],
		}
	)


class ReolinkConfig(BaseModel):
	"""Reolink NVR: overnight snapshots for Scribe's daily report.

	Read-only: we log in, listen for push events, take snapshots and search recordings.
	Recording itself is the NVR's job (its own Alarm schedule), so nothing here can stop it.
	"""

	enabled: bool = False
	host: str = ""
	# Dedicated NVR account. reolink_aio needs admin rights; the code never writes settings.
	username: str = "cybercommand"
	# Capture window in household time. It wraps midnight; events outside it are ignored.
	window_start: str = "22:00"
	window_end: str = "07:00"
	_window_hh_mm = field_validator("window_start", "window_end", mode="before")(
		lambda cls, v: normalize_hhmm(v)
	)
	# At most one snapshot per camera per cooldown, so a raccoon is not 400 photos.
	cooldown_seconds: int = Field(default=60, ge=10, le=3600)
	# NVR AI types that count (reolink_aio names). Non-AI cameras use plain motion,
	# filtered by our own detector before anything reaches the report.
	ai_types: list[str] = Field(default_factory=lambda: ["people", "vehicle", "dog_cat"])
	# NVR AI types kept on the camera's word alone, skipping our motion gate. The 820As'
	# animal calls were always right, while YOLOX-nano misses a dark dog on night IR,
	# so gating them hid real animals (Draco). People/vehicles stay gated: those
	# camera calls were the false alarms. Saved configs pick this default up on load.
	ai_trusted: list[str] = Field(default_factory=lambda: ["dog_cat"])
	# Full-size snapshots kept on disk under data/overnight/<night>/.
	keep_days: int = Field(default=14, ge=1, le=90)
	# Photos our detector rejected (no person/vehicle/animal): kept briefly for tuning.
	dropped_keep_days: int = Field(default=3, ge=0, le=30)
	# YOLOX-nano ONNX, baked into the image by the Dockerfile.
	detector_model: str = "/opt/models/yolox_nano.onnx"
	# Minimum objectness x class score for vehicles and animals. Lower catches more,
	# and more false alarms.
	detect_threshold: float = Field(default=0.45, ge=0.1, le=0.95)
	# People run stricter: at night YOLOX-nano calls posts and shrubs "person" at 0.5-0.6.
	person_threshold: float = Field(default=0.70, ge=0.1, le=0.95)
	# Motion gate: an object counts only if this share of its box changed since the
	# camera's reference frame, so the parked truck never does.
	motion_min_overlap: float = Field(default=0.35, ge=0.05, le=0.95)
	# When at least this share of the whole frame changed (headlights, IR switch), the
	# pixel diff is useless; fall back to "was it already there in the reference?".
	motion_whole_frame: float = Field(default=0.6, ge=0.2, le=1.0)
	# Reference frames are retaken this often, in a quiet moment, so a car that
	# parked at midnight stops counting and frost or IR drift doesn't pile up.
	reference_minutes: int = Field(default=30, ge=5, le=240)
	interval_seconds: int = 60


class ObsidianConfig(BaseModel):
	"""Obsidian vault, worked on through its own git clone."""

	enabled: bool = False
	# HTTP(S) clone URL of the vault repository.
	repo_url: str = ""
	branch: str = "main"
	# Git account that owns obsidian_token (used for HTTP basic auth on git).
	git_username: str = ""
	inbox_folder: str = "Cybernet Inbox"
	author_name: str = "Cybernet Scribe"
	author_email: str = "scribe@cybernet.local"

	@field_validator("repo_url")
	@classmethod
	def _http_url(cls, v: str) -> str:
		# A plain URL only: git also accepts transports like ext:: (runs a command) and
		# values that start with "-" (read as options).
		v = v.strip()
		if v and not v.lower().startswith(("https://", "http://", "ssh://", "file://")):
			raise ValueError("use an https:// (or http://, ssh://, file://) clone URL")
		return v

	@field_validator("branch")
	@classmethod
	def _branch_name(cls, v: str) -> str:
		v = v.strip()
		if not v or v.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._/-]+", v) or ".." in v:
			raise ValueError("not a valid branch name")
		return v

	@field_validator("inbox_folder")
	@classmethod
	def _inside_vault(cls, v: str) -> str:
		v = v.strip().strip("/")
		if not v or ".." in Path(v).parts or Path(v).is_absolute():
			raise ValueError("use a folder path inside the vault")
		return v


class GraphAccount(BaseModel):
	"""One Microsoft account reached through delegated Graph sign-in."""

	label: str
	# Where sign-in happens: "common" (any account; used for personal accounts, because
	# Microsoft's microsoft.com/link page rejected this app's codes from "consumers"),
	# "consumers" (personal accounts only), or the tenant id/domain for Microsoft 365.
	authority: str = "common"
	# A personal Microsoft account (Outlook.com, Hotmail, Live): work-only scopes are left
	# out, and a work or school account that signs in on this row is refused.
	personal: bool = False
	# "device_code": type a code at Microsoft's device page. "browser": Connect opens
	# Microsoft's sign-in page, which returns to /api/graph/callback (auth code + PKCE).
	# Personal accounts use the browser: their device-code sign-in never completed.
	sign_in: Literal["device_code", "browser"] = "device_code"
	username: str = ""

	@model_validator(mode="after")
	def _consumers_is_personal(self) -> "GraphAccount":
		if self.authority == "consumers":
			self.personal = True
		return self


class GraphConfig(BaseModel):
	"""Microsoft Graph (mail + calendar read; Mail.Send for the report account only)."""

	enabled: bool = False
	client_id: str = ""
	scopes: list[str] = Field(default_factory=lambda: ["Mail.Read", "Calendars.Read", "User.Read"])
	# The account that emails Scribe's daily and incident reports to itself. Only this
	# account is asked for Mail.Send; the recipient is always its own signed-in address.
	report_account: str = "outlook.com"
	accounts: list[GraphAccount] = Field(
		default_factory=lambda: [
			GraphAccount(
				label="outlook.com", authority="consumers", personal=True, sign_in="browser"
			),
			# "organizations" accepts any Microsoft 365 work or school account; set your
			# tenant domain instead to allow only your own.
			GraphAccount(label="work", authority="organizations"),
		]
	)


class ICloudConfig(BaseModel):
	"""iCloud Calendar over CalDAV (read-only), signed in with an app-specific password."""

	enabled: bool = False
	username: str = ""
	url: str = "https://caldav.icloud.com"
	# Calendar names to read; empty reads every calendar, shared ones included.
	calendars: list[str] = Field(default_factory=list)
	# The calendar collector caches this many days ahead (today included) and
	# refreshes every interval_seconds; HUD, tools and reminders read the cache.
	interval_seconds: int = Field(default=300, ge=60, le=3600)
	days_ahead: int = Field(default=30, ge=1, le=90)
	# Heads-up this many minutes before leave-by (or the start, with no travel time):
	# the HUD pins the calendar with a countdown, and the assistant says it once.
	remind_minutes: int = Field(default=15, ge=1, le=120)
	# Reminder emails (when the owner is away or nobody heard the assistant) have their own budget,
	# separate from Scribe's report limit, so a busy calendar can't crowd out incidents.
	remind_email_daily_limit: int = Field(default=10, ge=0, le=50)


class VoiceConfig(BaseModel):
	"""Voice service (Pipecat), usually on a GPU host. The HUD reaches it through our proxy."""

	enabled: bool = False
	url: str = "http://voice:8810"
	# Kokoro voice: one name (bf_emma) or a blend (bm_fable:0.5,bm_george:0.5).
	tts_voice: str = "bm_fable:0.5,bm_george:0.5"
	tts_speed: float = Field(default=1.0, ge=0.5, le=2.0)


class HudConfig(BaseModel):
	"""Wall display options."""

	subtitle: str = "HOMELAB · COMMAND LAYER"
	# Multiplier for every HUD animation (orb, rings, pulse, waveform). 1.0 = the design pace.
	motion_speed: float = Field(default=0.5, ge=0.1, le=2.0)
	# Extra multiplier for the orb's breathing / heartbeat only (on top of motion_speed).
	pulse_speed: float = Field(default=0.6, ge=0.1, le=2.0)
	# Containers pinned to the containers screen, as "name@host". Empty = the busiest, automatically.
	containers_selected: list[str] = Field(default_factory=list)
	# Screens the left sidebar rotates through (the orb always stays up).
	left_screens: list[Literal["environments", "containers", "proxmox"]] = Field(
		default_factory=lambda: ["environments", "containers", "proxmox"]
	)
	left_seconds: int = Field(default=20, ge=5, le=3600)

	@field_validator("left_screens", mode="before")
	@classmethod
	def _renamed_screens(cls, v: Any) -> Any:
		# Earlier versions named the Proxmox screen after one host.
		return ["proxmox" if x == "alien" else x for x in v] if isinstance(v, list) else v

	# Screens the right sidebar rotates through: Recently added (Sonarr/Radarr), storage
	# (Proxmox pools and NAS volumes), folders (NAS top-level folders, by volume) and
	# calendar (iCloud, today and tomorrow; pinned during a reminder).
	right_screens: list[Literal["recent", "storage", "folders", "calendar"]] = Field(
		default_factory=lambda: ["recent", "storage", "folders", "calendar"]
	)
	right_seconds: int = Field(default=20, ge=5, le=3600)
	# Seconds each line of the footer status rotation stays up.
	ticker_seconds: int = Field(default=12, ge=4, le=120)
	# The HUD, its WebSocket and its chat need the HUD key (?key=..., kept by the browser).
	# Turning this off lets anyone who can reach the port read the snapshot and talk to
	# the assistant, which can read mail, calendars and notes.
	require_key: bool = True
	show_sample_badge_in_demo: bool = True


class RuntimeConfig(BaseModel):
	"""Everything editable from the configuration UI."""

	general: GeneralConfig = Field(default_factory=GeneralConfig)
	portainer: PortainerConfig = Field(default_factory=PortainerConfig)
	prometheus: PrometheusConfig = Field(default_factory=PrometheusConfig)
	gitea: GiteaConfig = Field(default_factory=GiteaConfig)
	kea: KeaConfig = Field(default_factory=KeaConfig)
	reolink: ReolinkConfig = Field(default_factory=ReolinkConfig)
	hive: HiveConfig = Field(default_factory=HiveConfig)
	weather: WeatherConfig = Field(default_factory=WeatherConfig)
	news: NewsConfig = Field(default_factory=NewsConfig)
	sports: SportsConfig = Field(default_factory=SportsConfig)
	maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
	kuma: KumaConfig = Field(default_factory=KumaConfig)
	research: ResearchConfig = Field(default_factory=ResearchConfig)
	devices: DevicesConfig = Field(default_factory=DevicesConfig)
	media: MediaConfig = Field(default_factory=MediaConfig)
	jellyfin: JellyfinConfig = Field(default_factory=JellyfinConfig)
	prowlarr: ProwlarrConfig = Field(default_factory=ProwlarrConfig)
	gateway: GatewayConfig = Field(default_factory=GatewayConfig)
	agents: AgentsConfig = Field(default_factory=AgentsConfig)
	obsidian: ObsidianConfig = Field(default_factory=ObsidianConfig)
	graph: GraphConfig = Field(default_factory=GraphConfig)
	icloud: ICloudConfig = Field(default_factory=ICloudConfig)
	voice: VoiceConfig = Field(default_factory=VoiceConfig)
	hud: HudConfig = Field(default_factory=HudConfig)


# Secret names the UI knows about, with a human label. Anything else is internal.
SECRET_FIELDS: dict[str, str] = {
	"anthropic_api_key": "Anthropic API key",
	"portainer_read_token": "Portainer read-only token (collectors, agents)",
	"portainer_write_token": "Portainer write token (gateway only)",
	"gitea_read_token": "Gitea read token (repository: Read)",
	"gitea_write_token": "Gitea write token (repository: Read and Write; gateway merges only)",
	"kea_password": "Kea HTTP password",
	"reolink_password": "Reolink NVR password (cybercommand account)",
	"obsidian_token": "Gitea token for the vault repo",
	"hive_token": "Hive push token",
	"kuma_api_key": "Uptime Kuma API key (Settings > API Keys)",
	"kuma_webhook_token": "Uptime Kuma webhook token",
	"proxmox_token_secret": "Proxmox API token secret (PVEAuditor)",
	"sonarr_api_key": "Sonarr API key",
	"radarr_api_key": "Radarr API key",
	"nzbget_password": "NZBGet password (Settings > Security > ControlPassword)",
	"jellyfin_api_key": "Jellyfin API key",
	"prowlarr_api_key": "Prowlarr API key",
	"serper_api_key": "Serper API key",
	"gnews_api_key": "GNews API key",
	"icloud_app_password": "iCloud app-specific password",
	"voice_token": "Voice service token",
	"hud_key": "HUD access key",
	"heartbeat_url": "Heartbeat ping URL (healthchecks.io, or an Uptime Kuma push URL)",
}
# Generated on first start so the integrations work out of the box.
GENERATED_SECRETS = ("hive_token", "voice_token", "hud_key", "kuma_webhook_token")


# The console password lives in kv (a scrypt hash), but it is watched like a secret.
CONSOLE_PASSWORD = "console_password"
CONSOLE_PASSWORD_KV = "admin_password"
# All settings (one JSON document in kv), watched as one item.
SETTINGS = "settings"
WATCHED_LABELS = {**SECRET_FIELDS, CONSOLE_PASSWORD: "Console password", SETTINGS: "Settings"}


def _text(v: bytes | str) -> str:
	return v.decode() if isinstance(v, bytes) else v


def _when(ts: float | None) -> str:
	return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "an unknown time"


def _by(e: dict | None) -> str:
	if not e:
		return "nobody on record"
	via = f" from {e['via']}" if e.get("via") else ""
	return f"{e.get('actor') or 'unknown'}{via} on {_when(e.get('ts'))}"


class Vault:
	"""Fernet-encrypted secrets in SQLite, with every change attributed and ledgered.

	Every write names who made it (`actor`, plus `via`: where from). For the
	secrets the console shows, the database row and its audit row commit together,
	and the change is appended to the secrets ledger outside the database, so a
	secret can't come or go without a record of who did it. `reconcile` catches
	anything that changes the database some other way.
	"""

	def __init__(self, store: Store, key: str | None, data_dir: Path):
		self.store = store
		self.fernet = Fernet(self._load_key(key, data_dir))
		self.ledger = Ledger(data_dir / "secrets-ledger.jsonl")

	@staticmethod
	def _load_key(key: str | None, data_dir: Path) -> bytes:
		if key:
			return key.encode()
		path = data_dir / "secret.key"
		if path.exists():
			return path.read_bytes().strip()
		new = Fernet.generate_key()
		# Created 0600 in one step, so it is never readable by others, even briefly.
		fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
		with os.fdopen(fd, "wb") as f:
			f.write(new)
		log.warning("Generated a new secrets key at %s; back it up with the database.", path)
		return new

	def get(self, name: str) -> str | None:
		row = self.store.one("SELECT ciphertext FROM secrets WHERE name = ?", (name,))
		if not row:
			return None
		try:
			return self.fernet.decrypt(row["ciphertext"]).decode()
		except InvalidToken:
			log.error("Secret %s cannot be decrypted with the current key.", name)
			return None

	def set(self, name: str, value: str | None, *, actor: str, via: str | None = None) -> None:
		"""Save (or clear, when value is empty) a secret. actor: who; via: from where."""
		ct = self.fernet.encrypt(value.encode()) if value else None
		watched = name in SECRET_FIELDS  # internal ones (Graph token caches) churn hourly
		with self.ledger.lock, self.store.transaction():
			if ct is None:
				self.store.execute("DELETE FROM secrets WHERE name = ?", (name,))
			else:
				self._write(name, ct)
			if watched:
				self.store.audit(
					actor=actor,
					action="secret_change" if ct else "secret_clear",
					target=name,
					decision="executed",
					detail={"via": via} if via else None,
				)
				# Inside the transaction: if the ledger can't be written, the change rolls back.
				self.ledger.append(
					name=name,
					op="set" if ct else "clear",
					actor=actor,
					via=via,
					value=_text(ct) if ct else None,
				)

	def _write(self, name: str, ct: bytes) -> None:
		self.store.execute(
			"INSERT INTO secrets(name, ciphertext, updated) VALUES(?, ?, ?) "
			"ON CONFLICT(name) DO UPDATE SET ciphertext = excluded.ciphertext, updated = excluded.updated",
			(name, ct, now()),
		)

	def record_console_password(self, rec: dict, *, actor: str, via: str | None) -> None:
		"""Ledger a console password change (auth writes it and its audit row)."""
		self.ledger.append(
			name=CONSOLE_PASSWORD,
			op="set",
			actor=actor,
			via=via,
			value=json.dumps(rec, sort_keys=True),
		)

	def status(self) -> dict[str, dict[str, Any]]:
		rows = {
			r["name"]: r["updated"] for r in self.store.query("SELECT name, updated FROM secrets")
		}
		out = {}
		for name, label in SECRET_FIELDS.items():
			last = self.ledger.last_attributed(name)
			out[name] = {
				"label": label,
				"set": name in rows,
				"updated": rows.get(name),
				# Who made the last change, and from where.
				"by": last.get("actor") if last else None,
				"op": last.get("op") if last else None,
				"via": last.get("via") if last else None,
				"changed": last.get("ts") if last else None,
			}
		return out

	# ----- watching for changes nobody made -----

	def _current(self) -> dict[str, str]:
		cur = {
			r["name"]: _text(r["ciphertext"])
			for r in self.store.query("SELECT name, ciphertext FROM secrets")
			if r["name"] in SECRET_FIELDS
		}
		pw = self.store.get(CONSOLE_PASSWORD_KV)
		if pw:
			cur[CONSOLE_PASSWORD] = json.dumps(pw, sort_keys=True)
		settings = self.store.get(CONFIG_KEY)
		if settings:
			cur[SETTINGS] = json.dumps(settings, sort_keys=True)
		return cur

	def _put_raw(self, name: str, value: str) -> None:
		if name == CONSOLE_PASSWORD:
			self.store.put(CONSOLE_PASSWORD_KV, json.loads(value))
		elif name == SETTINGS:
			self.store.put(CONFIG_KEY, json.loads(value))
		else:
			self._write(name, value.encode())

	def reconcile(self, when: str = "check") -> list[str]:
		with self.ledger.lock:
			return self._reconcile(when)

	def _reconcile(self, when: str) -> list[str]:
		"""Compare the database with the ledger; put back and report what changed unrecorded.

		Every legitimate change goes through `set`, `auth.set_password` or
		`ConfigManager.save`, which all write the ledger. So a difference means
		something else changed the database: a rollback, a restored copy, a direct
		write. A secret, the console password or the settings that vanished or
		changed are put back from the ledger; a secret that appeared from nowhere is
		kept. Every case is logged in the audit log and opened as a request.
		The first run with the ledger records what is there as the baseline.
		"""
		first_run = not self.ledger.entries
		checked = self.ledger.last_checked()
		cur = self._current()
		alerts: list[str] = []
		baselined: list[str] = []
		for name in sorted(set(cur) | self.ledger.names()):
			st, actual = self.ledger.state(name), cur.get(name)
			expected = st.get("value") if st else None
			if expected == actual:
				continue
			if st is None and first_run:
				self.ledger.append(name=name, op="baseline", actor="baseline", value=actual)
				baselined.append(name)
				continue
			fp = fingerprint(actual)
			if self.ledger.alerted(name, fp):
				continue
			label = WATCHED_LABELS.get(name, name)
			kind = "vanished" if not actual else "changed" if expected else "appeared"
			seen = (
				f"it was as saved at the {_when(checked)} check" if checked else "no earlier check"
			)
			msg = (
				f"{label} {kind} in the database with no record of who did it: nothing in "
				f"cybercommand made this change (last saved by {_by(st)}; {seen}; noticed at {when})."
			)
			if expected:
				try:
					with self.store.transaction():
						self._put_raw(name, expected)
						self.store.audit(
							actor="vault-watch",
							action="secret_restore",
							target=name,
							decision="executed",
							reason=f"{kind} with no record; put back from the secrets ledger ({when})",
						)
					self.ledger.append(
						name=name,
						op="restore",
						actor="vault-watch",
						via="secrets ledger",
						value=expected,
					)
					msg += " Put back the last saved value from the secrets ledger."
				except Exception as exc:  # noqa: BLE001 - still report it
					msg += f" Putting it back failed: {exc}"
			else:
				self.ledger.append(
					name=name, op="adopt", actor="unknown (outside cybercommand)", value=actual
				)
				msg += " Kept it; Clear it in the console if it shouldn't be there."
			log.error("secrets: %s", msg)
			self.store.audit(
				actor="vault-watch",
				action=f"secret_{kind}",
				target=name,
				decision="alert",
				result=msg[:1000],
				detail={
					"last_saved_by": st.get("actor") if st else None,
					"via": st.get("via") if st else None,
				},
			)
			self.store.add_request(
				"secret_alert",
				f"{label} {kind} with no record of who did it",
				detail={"text": msg},
				dedupe=f"secret:{name}:{kind}",
			)
			self.ledger.append(name=name, op="alert", kind=kind, fp=fp)
			alerts.append(msg)
		if baselined:
			note = f"Secrets ledger started; recorded {len(baselined)} item(s) as they are now."
			log.warning("secrets: %s", note)
			self.store.audit(
				actor="vault-watch",
				action="secret_ledger_start",
				decision="executed",
				result=note,
				detail={"names": baselined},
			)
		self.ledger.mark_checked()
		return alerts

	def ensure_generated(self) -> None:
		for name in GENERATED_SECRETS:
			if not self.get(name):
				self.set(name, new_token(), actor="startup (generated)")


def new_token() -> str:
	return base64.urlsafe_b64encode(pysecrets.token_bytes(24)).decode().rstrip("=")


class ConfigManager:
	"""Loads and saves RuntimeConfig; notifies listeners on change."""

	def __init__(self, store: Store, ledger: Ledger | None = None):
		self.store = store
		self.ledger = ledger
		self._listeners: list = []
		raw = store.get(CONFIG_KEY)
		why = "upgraded saved defaults" if raw else "no settings saved: defaults"
		self.config = RuntimeConfig.model_validate(raw) if raw else RuntimeConfig()
		# Saved defaults from older versions that have since changed.
		prom = self.config.prometheus
		if prom.top_containers_cpu_query == OLD_TOP_CONTAINERS_QUERY:
			prom.top_containers_cpu_query = PrometheusConfig().top_containers_cpu_query
			raw = None  # save the upgraded config below
		if not raw:
			if why.startswith("no settings"):
				log.warning("No settings saved; starting from the defaults.")
			self.save(self.config, actor="startup", via=why)

	def on_change(self, fn) -> None:
		self._listeners.append(fn)

	def save(self, cfg: RuntimeConfig, *, actor: str, via: str | None = None) -> None:
		"""Save all settings. actor: who; via: from where. Ledgered, so a revert is caught."""
		self.config = cfg
		data = cfg.model_dump(mode="json")
		self.store.put(CONFIG_KEY, data)
		if self.ledger is not None:
			self.ledger.append(
				name=SETTINGS,
				op="set",
				actor=actor,
				via=via,
				value=json.dumps(data, sort_keys=True),
			)
		for fn in self._listeners:
			fn(cfg)

	def update_section(
		self, section: str, data: dict[str, Any], *, actor: str, via: str | None = None
	) -> RuntimeConfig:
		current = self.config.model_dump(mode="json")
		if section not in current:
			raise KeyError(section)
		current[section] = {**current[section], **data}
		cfg = RuntimeConfig.model_validate(current)
		self.save(cfg, actor=actor, via=via)
		return cfg
