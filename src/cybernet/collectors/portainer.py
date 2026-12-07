"""Portainer EE: environments, stacks and container health."""

import asyncio
import re
import time
from typing import Any

from ..core import App
from .base import Collector, http_client

UNHEALTHY_STATES = {"unhealthy", "down", "restarting"}


class PortainerClient:
	"""Thin Portainer API client. Read calls use the read token; the gateway
	constructs its own instance with the write token."""

	def __init__(self, url: str, token: str, verify: bool = True):
		self.http = http_client(
			url, headers={"X-API-Key": token}, verify=verify, timeout_seconds=15
		)

	async def close(self) -> None:
		await self.http.aclose()

	async def get(self, path: str, **params: Any) -> Any:
		r = await self.http.get(path, params=params or None)
		r.raise_for_status()
		return r.json()

	async def endpoints(self) -> list[dict]:
		return await self.get("/api/endpoints")

	async def stacks(self) -> list[dict]:
		return await self.get("/api/stacks")

	async def containers(self, endpoint_id: int) -> list[dict]:
		return await self.get(f"/api/endpoints/{endpoint_id}/docker/containers/json", all=1)

	async def stats(self, endpoint_id: int, container_id: str) -> dict:
		"""One Docker stats sample. With stream=false Docker also returns the previous
		sample, so CPU can be worked out from this single call."""
		return await self.get(
			f"/api/endpoints/{endpoint_id}/docker/containers/{container_id}/stats", stream="false"
		)

	async def logs(self, endpoint_id: int, container_id: str, tail: int = 100) -> str:
		r = await self.http.get(
			f"/api/endpoints/{endpoint_id}/docker/containers/{container_id}/logs",
			params={"stdout": 1, "stderr": 1, "tail": tail, "timestamps": 0},
		)
		r.raise_for_status()
		return demux_docker_logs(r.content)

	async def restart_container(self, endpoint_id: int, container_id: str) -> None:
		r = await self.http.post(
			f"/api/endpoints/{endpoint_id}/docker/containers/{container_id}/restart",
			params={"t": 20},
		)
		r.raise_for_status()

	async def start_container(self, endpoint_id: int, container_id: str) -> bool:
		"""Start a stopped container (e.g. a one-shot job). Returns False when Docker
		answers 304, i.e. it is already running, so callers never stack up runs."""
		r = await self.http.post(
			f"/api/endpoints/{endpoint_id}/docker/containers/{container_id}/start"
		)
		if r.status_code == 304:
			return False
		r.raise_for_status()
		return True

	async def redeploy_git_stack(
		self, stack_id: int, endpoint_id: int, reference: str | None
	) -> None:
		# prune is always false: the gateway never removes services.
		body: dict[str, Any] = {"pullImage": True, "prune": False}
		if reference:
			body["repositoryReferenceName"] = reference
		r = await self.http.put(
			f"/api/stacks/{stack_id}/git/redeploy",
			params={"endpointId": endpoint_id},
			json=body,
			timeout=180,
		)
		r.raise_for_status()


def demux_docker_logs(raw: bytes) -> str:
	"""Docker log streams without a TTY carry an 8-byte header per frame."""
	if len(raw) < 8 or raw[0] not in (0, 1, 2) or raw[1:4] != b"\x00\x00\x00":
		return raw.decode("utf-8", "replace")
	out, i = [], 0
	while i + 8 <= len(raw):
		size = int.from_bytes(raw[i + 4 : i + 8], "big")
		out.append(raw[i + 8 : i + 8 + size])
		i += 8 + size
	return b"".join(out).decode("utf-8", "replace")


def stats_usage(st: dict) -> tuple[float | None, int | None]:
	"""CPU and memory from a Docker stats sample, on the same scale as cAdvisor through
	Prometheus: CPU as a percentage of one core, memory as the working set in MB."""
	cpu, pre = st.get("cpu_stats") or {}, st.get("precpu_stats") or {}
	used = (cpu.get("cpu_usage") or {}).get("total_usage")
	pre_used = (pre.get("cpu_usage") or {}).get("total_usage")
	system, pre_system = cpu.get("system_cpu_usage"), pre.get("system_cpu_usage")
	cores = (
		cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
	)
	pct = None
	if None not in (used, pre_used, system, pre_system) and system > pre_system:
		pct = round(max(0.0, (used - pre_used) / (system - pre_system) * cores * 100), 1)
	mem = st.get("memory_stats") or {}
	mb = None
	if mem.get("usage") is not None:
		detail = mem.get("stats") or {}
		# cgroup v2 names it inactive_file, v1 total_inactive_file.
		cache = detail.get("inactive_file", detail.get("total_inactive_file", 0)) or 0
		mb = round(max(0, mem["usage"] - cache) / 1e6)
	return pct, mb


def stack_loads(rows: list[dict]) -> dict[str, int]:
	"""Per-stack CPU (sum of its containers, capped at 100) for the HUD's stack bars."""
	loads: dict[str, float] = {}
	for r in rows:
		if r.get("stack") and r.get("cpu") is not None:
			loads[r["stack"]] = loads.get(r["stack"], 0.0) + r["cpu"]
	return {k: int(round(min(100.0, v))) for k, v in loads.items()}


# Docker stats calls in flight at once. Each takes about a second (Docker waits for a
# second sample), so a handful in parallel keeps a poll of ~20 containers to a few seconds.
STATS_CONCURRENCY = 6


_EXIT_RE = re.compile(r"Exited \((\d+)\)")


ONE_SHOT_LABEL = "cybercommand.oneshot"  # compose label: this container is a job


def is_one_shot(c: dict, one_shot: list[str] | tuple[str, ...] = ("renovate",)) -> bool:
	"""A container meant to run and exit (Renovate): by name, compose service or label."""
	labels = c.get("Labels") or {}
	if str(labels.get(ONE_SHOT_LABEL, "")).lower() in ("1", "true", "yes"):
		return True
	names = {n.lstrip("/") for n in c.get("Names") or []}
	names.add(labels.get("com.docker.compose.service", ""))
	return bool(names & set(one_shot))


def container_health(c: dict, one_shot: list[str] | tuple[str, ...] = ("renovate",)) -> str:
	"""Classify a Docker container summary: up, starting, unhealthy, restarting,
	completed (a one-shot job that exited 0), stopped (anything else that exited 0:
	stopped by hand or by a dependency), down (crashed: non-zero exit, dead)."""
	state = (c.get("State") or "").lower()
	status = c.get("Status") or ""
	if state == "running":
		if "(unhealthy)" in status:
			return "unhealthy"
		if "health: starting" in status:
			return "starting"
		return "up"
	if state == "restarting":
		return "restarting"
	if state == "exited":
		m = _EXIT_RE.search(status)
		if m and m.group(1) == "0":
			# Only real jobs are "completed" (and left out of the totals). A service that
			# exits 0 was stopped; counting it as completed hid five stopped *arr apps.
			return "completed" if is_one_shot(c, one_shot) else "stopped"
		return "down"
	if state == "created":
		return "stopped"  # never started
	return "down"


def stack_state(healths: list[str], portainer_status: int | None, reachable: bool = True) -> str:
	"""ONLINE, STARTING, DEGRADED/DOWN (crashes: may auto-restart), PARTIAL/STOPPED
	(stopped on purpose: reported, never auto-restarted), UNREACHABLE, EMPTY."""
	if not reachable:
		return "UNREACHABLE"  # Portainer can't see the environment; state unknown
	if portainer_status == 2:
		return "STOPPED"
	live = [h for h in healths if h != "completed"]
	if not live:
		return "ONLINE" if healths else "EMPTY"
	stopped = [h for h in live if h == "stopped"]
	if stopped and len(stopped) == len(live):
		return "STOPPED"
	live = [h for h in live if h != "stopped"]
	if all(h in UNHEALTHY_STATES for h in live):
		return "DOWN"
	if any(h in UNHEALTHY_STATES for h in live):
		return "DEGRADED"
	if any(h == "starting" for h in live):
		return "STARTING"
	return "PARTIAL" if stopped else "ONLINE"


def normalize(
	endpoints: list[dict],
	stacks: list[dict],
	containers_by_env: dict[int, list[dict]],
	watched: list[str],
	unreachable: set[int] | None = None,
	one_shot: list[str] | tuple[str, ...] = ("renovate",),
) -> dict:
	"""Build the stack list the HUD and gateway use.

	`unreachable` holds environments Portainer can't reach this poll; their entry in
	containers_by_env is the last list we saw, so their services stay in the total
	(health "unknown", never counted as up) instead of silently dropping out of it."""
	unreachable = unreachable or set()
	env_by_id = {e["Id"]: e for e in endpoints}
	watched_ids = {e["Id"] for e in endpoints if not watched or e.get("Name") in watched}
	stack_meta = {(s.get("EndpointId"), s.get("Name")): s for s in stacks}
	grouped: dict[tuple[int, str], list[dict]] = {}
	for env_id, containers in containers_by_env.items():
		for c in containers:
			project = (c.get("Labels") or {}).get("com.docker.compose.project")
			if project:
				grouped.setdefault((env_id, project), []).append(c)
	# Stacks Portainer knows about but with no containers (stopped) still appear.
	for env_id, name in stack_meta:
		if env_id in watched_ids:
			grouped.setdefault((env_id, name), [])

	names = [n for (_, n) in grouped]
	out, up, total = [], 0, 0
	now_s = time.time()
	for (env_id, name), cs in sorted(grouped.items(), key=lambda kv: kv[0][1]):
		if env_id not in watched_ids:
			continue
		meta = stack_meta.get((env_id, name), {})
		items = []
		lost = env_id in unreachable
		for c in cs:
			h = "unknown" if lost else container_health(c, one_shot)
			items.append(
				{
					"id": c.get("Id"),
					"name": (c.get("Names") or ["?"])[0].lstrip("/"),
					"image": c.get("Image"),
					"health": h,
					# Unreachable: Docker's old status text ("Up 2 hours") isn't true now;
					# keep it only as last_status so nothing reads it as current.
					"status": "unknown: environment unreachable" if lost else c.get("Status"),
					"last_status": c.get("Status") if lost else None,
					"age_seconds": int(now_s - c["Created"]) if c.get("Created") else None,
				}
			)
			if h != "completed":
				total += 1
				up += h in ("up", "starting")
		env = env_by_id.get(env_id, {})
		git = meta.get("GitConfig") or {}
		out.append(
			{
				"name": name if names.count(name) == 1 else f"{name}@{env.get('Name')}",
				"stack": name,
				"environment": env.get("Name"),
				"endpoint_id": env_id,
				"stack_id": meta.get("Id"),
				"state": stack_state(
					[i["health"] for i in items], meta.get("Status"), reachable=not lost
				),
				"containers": items,
				"git_path": git.get("ConfigFilePath"),
				"git_ref": git.get("ReferenceName"),
				"updated": meta.get("UpdateDate"),
			}
		)
	return {
		"stacks": out,
		"services": {"up": up, "total": total},
		"environments": [
			env_summary(
				e,
				None if e["Id"] in unreachable else containers_by_env.get(e["Id"]),
				out,
				one_shot,
			)
			for e in endpoints
			if e["Id"] in watched_ids
		],
	}


def env_summary(
	e: dict,
	containers: list[dict] | None,
	stacks: list[dict],
	one_shot: list[str] | tuple[str, ...] = ("renovate",),
) -> dict:
	"""One Portainer environment for the HUD: what Portainer knows that Proxmox doesn't.

	Container counts come from the live container list (fetched this poll) when we have
	it; Portainer's own snapshot (refreshed every few minutes) fills in the rest: Docker
	version, CPU/RAM, images, volumes. Field names follow DockerSnapshot in Portainer's
	api/portainer.go.
	"""
	snap = (e.get("Snapshots") or [{}])[0] or {}
	perf = snap.get("PerformanceMetrics") or {}
	if containers is not None:
		healths = [container_health(c, one_shot) for c in containers]
		running = sum(h in ("up", "starting", "unhealthy") for h in healths)
		# Running-but-sick only; stopped containers are counted separately below.
		unhealthy = sum(h in ("unhealthy", "restarting") for h in healths)
		stopped = sum(h in ("down", "stopped") for h in healths)  # jobs aren't "stopped"
	elif e.get("Status") == 1:  # skipped this poll but up: Portainer's snapshot is fresh
		running = snap.get("RunningContainerCount")
		unhealthy = snap.get("UnhealthyContainerCount")
		stopped = snap.get("StoppedContainerCount")
	else:
		# Unreachable: Portainer keeps the snapshot from before it lost the environment
		# forever, and showing it as current had the assistant say "5 running" on a stopped LXC
		# Counts are unknown; the old ones go out labelled as last seen.
		running = unhealthy = stopped = None
	mem = snap.get("TotalMemory")
	return {
		"id": e["Id"],
		"name": e.get("Name"),
		# Status: 1 up, 2 down, 3 provisioning, 4 error
		"up": e.get("Status") == 1,
		"status": {1: "UP", 2: "DOWN", 3: "PROVISIONING", 4: "ERROR"}.get(
			e.get("Status"), "UNKNOWN"
		),
		"agent_version": (e.get("Agent") or {}).get("Version") or None,
		"docker_version": snap.get("DockerVersion") or None,
		"cpus": snap.get("TotalCPU"),
		"memory_gb": round(mem / 2**30, 1) if mem else None,
		"stacks": sum(1 for x in stacks if x["endpoint_id"] == e["Id"]),
		"running": running,
		"stopped": stopped,
		"unhealthy": unhealthy,
		"images": snap.get("ImageCount"),
		"volumes": snap.get("VolumeCount"),
		# Only some Portainer setups fill these in; None means "not reported".
		"cpu_pct": round(perf["CPUUsage"]) if perf.get("CPUUsage") is not None else None,
		"mem_pct": round(perf["MemoryUsage"]) if perf.get("MemoryUsage") is not None else None,
		"snapshot_ts": snap.get("Time"),
		# Set when the counts above are unknown because Portainer can't see the environment.
		"last_seen": None
		if containers is not None or e.get("Status") == 1
		else {
			"running": snap.get("RunningContainerCount"),
			"stopped": snap.get("StoppedContainerCount"),
			"ts": snap.get("Time"),
		},
	}


# Last container list seen per environment name, for when an environment goes dark.
LAST_CONTAINERS_KEY = "portainer_last_containers"


def _keep(c: dict) -> dict:
	"""The fields normalize() needs, so the stored copy stays small."""
	keep = {k: c.get(k) for k in ("Id", "Names", "Image", "State", "Status", "Created")}
	labels = c.get("Labels") or {}
	wanted = ("com.docker.compose.project", "com.docker.compose.service", ONE_SHOT_LABEL)
	keep["Labels"] = {k: labels[k] for k in wanted if k in labels}
	return keep


class PortainerCollector(Collector):
	name = "portainer"

	def __init__(self, app: App):
		super().__init__(app)
		# stack name -> consecutive unhealthy polls
		self.streaks: dict[str, int] = {}

	@property
	def interval(self) -> int:
		return self.app.config.portainer.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.app.config.portainer.enabled

	def client(self) -> PortainerClient:
		cfg = self.app.config.portainer
		token = self.app.secret("portainer_read_token")
		if not token:
			raise RuntimeError("portainer_read_token is not set")
		return PortainerClient(cfg.url, token, cfg.verify_tls)

	async def collect(self) -> dict:
		cfg = self.app.config.portainer
		client = self.client()
		try:
			endpoints = await client.endpoints()
			stacks = await client.stacks()
			containers: dict[int, list[dict]] = {}
			unreachable: set[int] = set()
			errors: dict[str, str] = {}
			last = self.app.store.get(LAST_CONTAINERS_KEY) or {}
			for e in endpoints:
				name = e.get("Name") or str(e["Id"])
				if cfg.environments and name not in cfg.environments:
					continue
				listed = None
				if e.get("Status") == 1:
					try:
						listed = await client.containers(e["Id"])
					except Exception as exc:  # noqa: BLE001 - one bad env must not hide the rest
						errors[name] = f"{type(exc).__name__}: {exc}"[:200]
				else:
					errors[name] = "Portainer reports the environment DOWN (agent unreachable)"
				if listed is None:
					# Keep its last known containers so they stay in the total as unknown.
					unreachable.add(e["Id"])
					containers[e["Id"]] = last.get(name, [])
				else:
					containers[e["Id"]] = listed
					last[name] = [_keep(c) for c in listed]
			self.app.store.put(LAST_CONTAINERS_KEY, last)
			names = {e["Id"]: e.get("Name") or str(e["Id"]) for e in endpoints}
			usage = (
				await self.container_stats(client, containers, unreachable, names)
				if self.needs_container_stats()
				else None
			)
		finally:
			await client.close()
		data = normalize(
			endpoints, stacks, containers, cfg.environments, unreachable, cfg.one_shot_containers
		)
		data["env_errors"] = errors
		# Set only while Prometheus isn't supplying container figures (see needs_container_stats).
		data["container_stats"] = usage
		data["stack_load"] = stack_loads(usage) if usage else None
		self.track_streaks(data)
		return data

	def needs_container_stats(self) -> bool:
		"""Read container CPU and memory from Portainer only when Prometheus can't: it's
		switched off, failing, or has no cAdvisor rows. Prometheus stays the first choice."""
		if not self.app.config.portainer.container_stats:
			return False
		if not self.app.config.prometheus.enabled:
			return True
		row = self.app.store.source("prometheus") or {}
		return not (row.get("ok") and (row.get("data") or {}).get("top_containers"))

	async def container_stats(
		self,
		client: PortainerClient,
		containers: dict[int, list[dict]],
		unreachable: set[int],
		names: dict[int, str],
	) -> list[dict]:
		"""CPU and memory for every running container in the watched environments, busiest
		first, in the same shape as Prometheus' top_containers (host = environment)."""
		sem = asyncio.Semaphore(STATS_CONCURRENCY)

		async def one(env_id: int, c: dict) -> dict | None:
			async with sem:
				try:
					st = await client.stats(env_id, c["Id"])
				except Exception:  # noqa: BLE001 - one container's stats never fail the poll
					return None
			cpu, mb = stats_usage(st)
			if cpu is None:
				return None
			return {
				"name": (c.get("Names") or ["?"])[0].lstrip("/"),
				"host": names.get(env_id, str(env_id)),
				"stack": (c.get("Labels") or {}).get("com.docker.compose.project"),
				"cpu": cpu,
				"mem_mb": mb,
			}

		jobs = [
			one(env_id, c)
			for env_id, listed in containers.items()
			if env_id not in unreachable
			for c in listed
			if (c.get("State") or "").lower() == "running" and c.get("Id")
		]
		rows = [r for r in await asyncio.gather(*jobs) if r]
		return sorted(rows, key=lambda r: r["cpu"], reverse=True)

	def track_streaks(self, data: dict) -> None:
		"""Count consecutive bad polls per stack and attach them to the data."""
		threshold = self.app.config.gateway.unhealthy_checks
		seen = set()
		for s in data["stacks"]:
			name = s["name"]
			seen.add(name)
			bad = s["state"] in ("DEGRADED", "DOWN")
			prev = self.streaks.get(name, 0)
			streak = prev + 1 if bad else 0
			self.streaks[name] = streak
			s["unhealthy_streak"] = streak
			if bad and streak == threshold:
				self.app.bus.publish("stack_unhealthy", stack=name, state=s["state"], streak=streak)
			if not bad and prev >= threshold:
				self.app.bus.publish("stack_recovered", stack=name)
		for gone in set(self.streaks) - seen:
			del self.streaks[gone]
