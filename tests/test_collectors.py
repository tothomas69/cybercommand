import time

import httpx
import respx

from cybernet.collectors.gitea import ci_state
from cybernet.collectors.kea import KeaCollector, summarize
from cybernet.collectors.portainer import (
	container_health,
	demux_docker_logs,
	env_summary,
	normalize,
	stack_state,
)
from cybernet.collectors.prometheus import PrometheusCollector


def test_container_health():
	assert container_health({"State": "running", "Status": "Up 2 hours (healthy)"}) == "up"
	assert container_health({"State": "running", "Status": "Up 2 hours (unhealthy)"}) == "unhealthy"
	assert (
		container_health({"State": "running", "Status": "Up 5 seconds (health: starting)"})
		== "starting"
	)
	# Exit 0: a job (Renovate) is "completed"; any other service was stopped.
	assert container_health({"State": "exited", "Status": "Exited (0) 3 hours ago"}) == "stopped"
	job = {"State": "exited", "Status": "Exited (0) 3 hours ago", "Names": ["/renovate"]}
	assert container_health(job) == "completed"
	labelled = {**job, "Names": ["/nightly"], "Labels": {"cybercommand.oneshot": "true"}}
	assert container_health(labelled) == "completed"
	assert container_health({"State": "created", "Status": "Created"}) == "stopped"
	assert container_health({"State": "exited", "Status": "Exited (137) 3 hours ago"}) == "down"
	assert container_health({"State": "restarting", "Status": "Restarting (1)"}) == "restarting"


def test_stack_state():
	assert stack_state(["up", "up"], 1) == "ONLINE"
	assert stack_state(["up", "unhealthy"], 1) == "DEGRADED"
	assert stack_state(["down", "restarting"], 1) == "DOWN"
	assert stack_state(["completed"], 1) == "ONLINE"
	assert stack_state(["up", "starting"], 1) == "STARTING"
	assert stack_state([], 2) == "STOPPED"


def test_normalize_groups_by_compose_project():
	endpoints = [{"Id": 1, "Name": "local", "Status": 1}, {"Id": 9, "Name": "other", "Status": 1}]
	stacks = [
		{
			"Id": 5,
			"Name": "monitoring",
			"EndpointId": 1,
			"Status": 1,
			"GitConfig": {"ConfigFilePath": "core/monitoring/docker-compose.yml"},
		}
	]
	now = int(time.time())
	containers = {
		1: [
			{
				"Id": "a",
				"Names": ["/prometheus"],
				"State": "running",
				"Status": "Up (healthy)",
				"Created": now - 100,
				"Labels": {"com.docker.compose.project": "monitoring"},
			},
			{
				"Id": "b",
				"Names": ["/grafana"],
				"State": "running",
				"Status": "Up (unhealthy)",
				"Created": now - 100,
				"Labels": {"com.docker.compose.project": "monitoring"},
			},
			{
				"Id": "c",
				"Names": ["/renovate"],
				"State": "exited",
				"Status": "Exited (0) 1 hour ago",
				"Created": now,
				"Labels": {"com.docker.compose.project": "renovate"},
			},
			{"Id": "d", "Names": ["/loose"], "State": "running", "Status": "Up", "Labels": {}},
		]
	}
	out = normalize(endpoints, stacks, containers, ["local"])
	names = {s["name"]: s for s in out["stacks"]}
	assert set(names) == {"monitoring", "renovate"}
	assert names["monitoring"]["state"] == "DEGRADED"
	assert names["monitoring"]["stack_id"] == 5
	assert names["renovate"]["state"] == "ONLINE"
	assert out["services"] == {"up": 1, "total": 2}
	assert [e["name"] for e in out["environments"]] == ["local"]
	env = out["environments"][0]
	# live counts: prometheus + grafana + loose running (grafana unhealthy); renovate is a
	# finished job, not a stopped service
	assert (env["running"], env["unhealthy"], env["stopped"], env["stacks"]) == (3, 1, 0, 2)
	assert env["status"] == "UP" and env["docker_version"] is None  # no snapshot given


def test_env_summary_reads_portainer_snapshot():
	"""Docker version, CPU/RAM, images and volumes come from Portainer's snapshot."""
	e = {
		"Id": 2,
		"Name": "arrstack",
		"Status": 2,
		"Agent": {"Version": "2.43.0"},
		"Snapshots": [
			{
				"DockerVersion": "28.5.1",
				"TotalCPU": 8,
				"TotalMemory": 16 * 2**30,
				"RunningContainerCount": 12,
				"StoppedContainerCount": 2,
				"UnhealthyContainerCount": 1,
				"ImageCount": 30,
				"VolumeCount": 9,
				"PerformanceMetrics": {"CPUUsage": 23.4, "MemoryUsage": 61.6},
			}
		],
	}
	env = env_summary(e, None, [])  # offline: no live container list
	assert env["status"] == "DOWN" and not env["up"]
	assert (env["agent_version"], env["docker_version"], env["cpus"], env["memory_gb"]) == (
		"2.43.0",
		"28.5.1",
		8,
		16.0,
	)
	# DOWN: the snapshot is from before Portainer lost it, so counts are unknown and the
	# old ones only appear as last_seen (11-21: Jarvis said "5 running" on a stopped LXC).
	assert (env["running"], env["stopped"], env["unhealthy"]) == (None, None, None)
	assert env["last_seen"]["running"] == 12 and env["last_seen"]["stopped"] == 2
	up = env_summary({**e, "Status": 1}, None, [])  # up but skipped: snapshot is current
	assert (up["running"], up["stopped"], up["unhealthy"]) == (12, 2, 1) and up["last_seen"] is None
	assert (env["images"], env["volumes"], env["cpu_pct"], env["mem_pct"]) == (30, 9, 23, 62)


def test_demux_docker_logs():
	frame = lambda s: b"\x01\x00\x00\x00" + len(s).to_bytes(4, "big") + s  # noqa: E731
	assert demux_docker_logs(frame(b"hello\n") + frame(b"world\n")) == "hello\nworld\n"
	assert demux_docker_logs(b"plain text") == "plain text"


def test_kea_summarize():
	stats = {
		"subnet[1].assigned-addresses": [[150, "t"], [149, "t0"]],
		"subnet[1].total-addresses": [[200, "t"]],
		"subnet[1].pool[0].assigned-addresses": [[150, "t"]],
		"subnet[2].assigned-addresses": [[50, "t"]],
		"subnet[2].total-addresses": [[100, "t"]],
	}
	s = summarize(stats)
	assert s["leases"] == 200 and s["pool_size"] == 300 and s["utilization"] == 67


def test_ci_state():
	assert ci_state({"statuses": []}, []) == "none"
	assert (
		ci_state({"state": "success", "statuses": [{"context": "ci", "status": "success"}]}, [])
		== "success"
	)
	assert (
		ci_state({"state": "pending", "statuses": [{"context": "ci", "status": "pending"}]}, [])
		== "pending"
	)
	both = {
		"state": "failure",
		"statuses": [
			{"context": "ci", "status": "success"},
			{"context": "lint", "status": "failure"},
		],
	}
	assert ci_state(both, ["ci"]) == "success"
	assert ci_state(both, ["ci", "lint"]) == "failure"


@respx.mock
async def test_kea_collector_posts_without_service_key(app):
	route = respx.post("http://kea:8004/").mock(
		return_value=httpx.Response(
			200,
			json=[
				{
					"result": 0,
					"arguments": {
						"subnet[1].assigned-addresses": [[12, "t"]],
						"subnet[1].total-addresses": [[20, "t"]],
					},
				}
			],
		)
	)
	data = await KeaCollector(app).collect()
	assert data["leases"] == 12
	import json

	assert "service" not in json.loads(route.calls[0].request.content)


@respx.mock
async def test_prometheus_collector(app):
	def respond(request):
		q = request.url.params["query"]
		val = "123000000" if "network" in q else "41.6"
		if "container_label" in q:
			return httpx.Response(
				200,
				json={
					"status": "success",
					"data": {
						"resultType": "vector",
						"result": [{"metric": {"stack": "monitoring"}, "value": [0, "12.2"]}],
					},
				},
			)
		return httpx.Response(
			200,
			json={
				"status": "success",
				"data": {"resultType": "vector", "result": [{"metric": {}, "value": [0, val]}]},
			},
		)

	respx.get("http://prometheus:9090/api/v1/query").mock(side_effect=respond)
	data = await PrometheusCollector(app).collect()
	assert data["metrics"]["cpu"] == 42
	assert data["metrics"]["network"] == 12  # 123 Mbps of 1000
	assert data["stack_load"] == {"monitoring": 12}


async def test_failed_collect_keeps_last_data(app):
	c = KeaCollector(app)
	app.store.source_ok("kea", {"leases": 5})
	app.configs.update_section("kea", {"url": "http://127.0.0.1:9"}, actor="test")
	assert await c.run_once() is False
	row = app.store.source("kea")
	assert row["ok"] == 0 and row["data"] == {"leases": 5} and row["error"]


def test_weather_summary():
	from cybernet.collectors.weather import describe, summarize

	body = {
		"current": {
			"temperature_2m": 47.6,
			"apparent_temperature": 43.2,
			"weather_code": 3,
			"wind_speed_10m": 9.4,
		},
		"daily": {
			"temperature_2m_max": [52.1],
			"temperature_2m_min": [38.9],
			"precipitation_probability_max": [20],
		},
	}
	w = summarize(body, "fahrenheit")
	assert (w["temp"], w["high"], w["low"], w["rain_chance"], w["text"], w["unit"]) == (
		48,
		52,
		39,
		20,
		"Overcast",
		"°F",
	)
	assert describe(None)[0] == "—"


@respx.mock
async def test_weather_collector_needs_a_place(app):
	import pytest

	from cybernet.collectors.weather import WeatherCollector

	c = WeatherCollector(app)
	assert c.enabled is False  # no place yet
	with pytest.raises(RuntimeError):
		await c.collect()
	app.configs.update_section(
		"weather",
		{"place": "Chicago, Illinois, US", "latitude": 42.33, "longitude": -83.05},
		actor="test",
	)
	respx.get("https://api.open-meteo.com/v1/forecast").mock(
		return_value=httpx.Response(
			200, json={"current": {"temperature_2m": 50, "weather_code": 0}, "daily": {}}
		)
	)
	data = await c.collect()
	assert data["temp"] == 50 and data["text"] == "Clear" and data["place"].startswith("Chicago")


@respx.mock
async def test_top_containers(app):
	from cybernet.collectors.prometheus import PrometheusClient, top_containers

	def respond(request):
		q = request.url.params["query"]
		if "cpu" in q:
			result = [
				{"metric": {"name": "nzbget", "instance": "arrstack"}, "value": [0, "5.61"]},
				{"metric": {"name": "grafana", "instance": "core"}, "value": [0, "0.8"]},
			]
		else:
			result = [
				{"metric": {"name": "nzbget", "instance": "arrstack"}, "value": [0, "386000000"]}
			]
		return httpx.Response(
			200, json={"status": "success", "data": {"resultType": "vector", "result": result}}
		)

	respx.get("http://prometheus:9090/api/v1/query").mock(side_effect=respond)
	client = PrometheusClient(app.config.prometheus.url)
	top = await top_containers(client, app.config.prometheus)
	await client.close()
	assert top[0] == {"name": "nzbget", "host": "arrstack", "cpu": 5.6, "mem_mb": 386}
	assert top[1]["mem_mb"] is None


@respx.mock
async def test_zip_lookup_falls_back_to_zip_service():
	from cybernet.collectors.weather import geocode

	respx.get("https://api.zippopotam.us/us/62701").mock(
		return_value=httpx.Response(
			200,
			json={
				"places": [
					{
						"place name": "Springfield",
						"state": "Illinois",
						"latitude": "42.6871",
						"longitude": "-83.914",
					}
				]
			},
		)
	)
	results = await geocode("62701")
	assert results == [
		{
			"label": "Springfield, Illinois, US (62701)",
			"latitude": 42.6871,
			"longitude": -83.914,
			"timezone": None,
		}
	]
	respx.get("https://api.zippopotam.us/us/00000").mock(return_value=httpx.Response(404))
	respx.get("https://geocoding-api.open-meteo.com/v1/search").mock(
		return_value=httpx.Response(200, json={})
	)
	assert await geocode("00000") == []


@respx.mock
async def test_requests_close_when_pr_merged_elsewhere(app):
	from cybernet.collectors.gitea import GiteaCollector

	app.configs.update_section("general", {"demo_mode": False}, actor="test")
	rid = app.store.add_request(
		"merge",
		"Review homelab/stacks#34",
		action={
			"action": "merge_renovate_pr",
			"params": {"repo": "homelab/stacks", "number": 34},
		},
	)
	keep = app.store.add_request(
		"merge",
		"Review homelab/stacks#35",
		action={
			"action": "merge_renovate_pr",
			"params": {"repo": "homelab/stacks", "number": 35},
		},
	)
	respx.get("http://gitea:3000/api/v1/repos/homelab/stacks/pulls/34").mock(
		return_value=httpx.Response(
			200, json={"state": "closed", "merged": True, "merged_by": {"login": "cybernet"}}
		)
	)
	await GiteaCollector(app).close_stale_requests(
		{"prs": [{"repo": "homelab/stacks", "number": 35}]}
	)
	pending = [r["id"] for r in app.store.requests()]
	assert pending == [keep]
	done = app.store.requests("resolved")[0]
	assert (
		done["id"] == rid and done["result"] == "homelab/stacks#34 was merged in Gitea by cybernet"
	)


@respx.mock
async def test_portainer_start_container_304_means_running():
	from cybernet.collectors.portainer import PortainerClient

	url = "https://p.test/api/endpoints/4/docker/containers/r1/start"
	route = respx.post(url).mock(side_effect=[httpx.Response(204), httpx.Response(304)])
	c = PortainerClient("https://p.test", "t")
	assert await c.start_container(4, "r1") is True
	assert await c.start_container(4, "r1") is False
	await c.close()
	assert route.call_count == 2
