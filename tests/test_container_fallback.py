"""Portainer and Proxmox stand in for Prometheus when it is off or failing."""

from cybernet.collectors import portainer as pm
from cybernet.collectors.portainer import stack_loads, stats_usage
from cybernet.snapshot import _containers, _metrics, build, container_rows, ticker_lines

from .conftest import set_cfg


def sample(used, pre_used, system, pre_system, cores=4, mem=500_000_000, inactive=100_000_000):
	return {
		"cpu_stats": {
			"cpu_usage": {"total_usage": used},
			"system_cpu_usage": system,
			"online_cpus": cores,
		},
		"precpu_stats": {"cpu_usage": {"total_usage": pre_used}, "system_cpu_usage": pre_system},
		"memory_stats": {"usage": mem, "stats": {"inactive_file": inactive}},
	}


def test_stats_usage_matches_cadvisor_scale():
	# A quarter of the system's CPU time on a 4-core host is one full core: 100%.
	cpu, mb = stats_usage(sample(1_250, 1_000, 2_000, 1_000))
	assert cpu == 100.0 and mb == 400
	# cgroup v1 names the page cache total_inactive_file.
	v1 = sample(1, 1, 2, 1)
	v1["memory_stats"]["stats"] = {"total_inactive_file": 200_000_000}
	assert stats_usage(v1) == (0.0, 300)
	# First sample after a start has no previous reading: no CPU figure, not 0%.
	assert stats_usage({"cpu_stats": {}, "precpu_stats": {}, "memory_stats": {}}) == (None, None)


def test_stack_loads_sum_and_cap():
	rows = [
		{"stack": "arrstack", "cpu": 60.0},
		{"stack": "arrstack", "cpu": 70.0},
		{"stack": "infra", "cpu": 2.4},
		{"stack": None, "cpu": 9.0},
	]
	assert stack_loads(rows) == {"arrstack": 100, "infra": 2}


RUNNING = [
	{
		"Id": "j1",
		"Names": ["/jellyfin"],
		"State": "running",
		"Status": "Up 3 hours",
		"Labels": {"com.docker.compose.project": "arrstack"},
	},
	{
		"Id": "s1",
		"Names": ["/sonarr"],
		"State": "exited",
		"Status": "Exited (0) 2 hours ago",
		"Labels": {"com.docker.compose.project": "arrstack"},
	},
]


class FakePortainer:
	def __init__(self):
		self.stats_calls = []

	async def endpoints(self):
		return [{"Id": 4, "Name": "arrstack", "Status": 1}]

	async def stacks(self):
		return []

	async def containers(self, _):
		return RUNNING

	async def stats(self, env_id, cid):
		self.stats_calls.append((env_id, cid))
		return sample(1_100, 1_000, 2_000, 1_000)

	async def close(self):
		pass


async def test_collector_reads_stats_only_when_prometheus_cannot(app, monkeypatch):
	set_cfg(app, "portainer", environments=["arrstack"])
	col = pm.PortainerCollector(app)
	fake = FakePortainer()
	monkeypatch.setattr(col, "client", lambda: fake)

	# Prometheus on and answering with cAdvisor rows: no Docker stats calls.
	app.store.source_ok("prometheus", {"top_containers": [{"name": "x", "host": "h", "cpu": 1}]})
	data = await col.collect()
	assert fake.stats_calls == [] and data["container_stats"] is None and data["stack_load"] is None

	# Prometheus failing: only the running container is sampled.
	app.store.source_error("prometheus", "ConnectError")
	data = await col.collect()
	assert fake.stats_calls == [(4, "j1")]
	assert data["container_stats"] == [
		{"name": "jellyfin", "host": "arrstack", "stack": "arrstack", "cpu": 40.0, "mem_mb": 400}
	]
	assert data["stack_load"] == {"arrstack": 40}

	# Prometheus switched off, and the fallback switched off too.
	set_cfg(app, "prometheus", enabled=False)
	set_cfg(app, "portainer", container_stats=False)
	assert (await col.collect())["container_stats"] is None


async def test_collector_survives_a_failing_stats_call(app, monkeypatch):
	set_cfg(app, "prometheus", enabled=False)
	set_cfg(app, "portainer", environments=["arrstack"])

	class Broken(FakePortainer):
		async def stats(self, env_id, cid):
			raise RuntimeError("agent timeout")

	col = pm.PortainerCollector(app)
	monkeypatch.setattr(col, "client", lambda: Broken())
	data = await col.collect()
	assert data["container_stats"] == [] and data["services"]["total"] == 2


def test_container_rows_prefer_prometheus_then_portainer(app):
	prom_row = {"name": "plex", "host": "arrstack", "cpu": 5.0, "mem_mb": 300}
	px_row = {"name": "plex", "host": "arrstack", "stack": "arrstack", "cpu": 4.0, "mem_mb": 290}
	app.store.source_ok("portainer", {"container_stats": [px_row]})
	app.store.source_ok("prometheus", {"top_containers": [prom_row]})
	assert container_rows(app) == ([prom_row], "prometheus")
	app.store.source_error("prometheus", "ConnectError")  # stale rows are not used
	assert container_rows(app) == ([px_row], "portainer")
	set_cfg(app, "prometheus", enabled=False)
	app.store.source_ok("portainer", {"container_stats": None})
	assert container_rows(app) == ([], None)


def test_pinned_without_figures_says_what_portainer_sees():
	stacks = [
		{
			"environment": "arrstack",
			"containers": [
				{"name": "plex", "health": "up"},
				{"name": "radarr", "health": "stopped"},
			],
		},
		{"environment": "infra", "containers": [{"name": "kea", "health": "unknown"}]},
	]
	rows = [{"name": "pihole", "host": "infra", "cpu": 1.2, "mem_mb": 90}]
	out = _containers(
		rows,
		["plex@arrstack", "radarr@arrstack", "kea@infra", "gone@nas", "pihole@infra-node"],
		stacks,
	)
	assert [c.get("state") for c in out] == ["running", "stopped", "unknown", "stopped", None]
	assert all(c["missing"] for c in out[:4])
	# Pinned under its Prometheus host name, found under its Portainer environment.
	assert out[4] == rows[0]
	# No Portainer data at all: nothing is known about the state.
	assert _containers([], ["plex@arrstack"])[0]["state"] == "unknown"


def test_metrics_fall_back_to_proxmox():
	px = {"kind": "proxmox", "ok": True, "cpu": 12, "memory": 40, "storage": 55, "network": 3}
	src = {"devices": {"data": {"left": px, "right": {"kind": "node_exporter", "ok": True}}}}
	empty = {"cpu": None, "memory": None, "storage": None, "network": None}
	assert _metrics(empty, src) == {"cpu": 12, "memory": 40, "storage": 55, "network": 3}
	prom = {"cpu": 30, "memory": 50, "storage": 60, "network": 1}
	assert _metrics(prom, src) == prom
	assert _metrics(None, {"devices": {"data": {"left": {**px, "ok": False}}}}) is None


def test_snapshot_uses_portainer_and_proxmox_when_prometheus_is_off(app):
	set_cfg(app, "prometheus", enabled=False)
	set_cfg(app, "hud", containers_selected=["jellyfin@arrstack", "sonarr@arrstack"])
	app.store.source_ok(
		"portainer",
		{
			"stacks": [
				{
					"name": "arrstack",
					"stack": "arrstack",
					"environment": "arrstack",
					"state": "PARTIAL",
					"containers": [
						{"name": "jellyfin", "health": "up"},
						{"name": "sonarr", "health": "up"},
					],
				}
			],
			"services": {"up": 2, "total": 2},
			"container_stats": [
				{
					"name": "jellyfin",
					"host": "arrstack",
					"stack": "arrstack",
					"cpu": 7.5,
					"mem_mb": 800,
				}
			],
			"stack_load": {"arrstack": 8},
		},
	)
	app.store.source_ok(
		"devices",
		{
			"left": {
				"kind": "proxmox",
				"ok": True,
				"cpu": 9,
				"memory": 61,
				"storage": 47,
				"network": 2,
			}
		},
	)
	s = build(app)
	assert s["metrics"] == {"cpu": 9, "memory": 61, "storage": 47, "network": 2}
	assert s["containers_source"] == "portainer"
	assert s["containers"][0]["cpu"] == 7.5
	assert s["containers"][1]["state"] == "running"  # no figures, but Portainer has it up
	assert s["stacks"][0]["load"] == 8


def test_ticker_skips_containers_without_figures():
	base = {
		"services": {"up": 1, "total": 1},
		"stacks": [],
		"renovate": {"pending": 0, "ready": 0, "majors": 0},
		"brief": {},
		"actions": [],
		"requests": {"pending": 0, "items": []},
	}
	none = [{"name": "pihole", "host": "infra", "cpu": None, "mem_mb": None, "missing": True}]
	assert not any("busiest" in line for line in ticker_lines({**base, "containers": none}))
	pinned = none + [
		{"name": "plex", "host": "arrstack", "cpu": 3.0, "mem_mb": None},
		{"name": "sonarr", "host": "arrstack", "cpu": 9.0, "mem_mb": None},
	]
	lines = ticker_lines({**base, "containers": pinned})
	assert "The busiest container right now is sonarr on arrstack, using 9.0% CPU." in lines
