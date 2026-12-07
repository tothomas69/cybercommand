"""Prometheus: the four HUD arcs plus optional per-stack CPU load."""

from typing import Any

from ..core import App
from .base import Collector, http_client


class PrometheusClient:
	def __init__(self, url: str):
		self.http = http_client(url)

	async def close(self) -> None:
		await self.http.aclose()

	async def query(self, promql: str) -> list[dict[str, Any]]:
		"""Instant query. Returns [{"metric": {...}, "value": float}]."""
		r = await self.http.get("/api/v1/query", params={"query": promql})
		r.raise_for_status()
		body = r.json()
		if body.get("status") != "success":
			raise RuntimeError(body.get("error", "query failed"))
		result = body["data"]["result"]
		if body["data"].get("resultType") == "scalar":
			return [{"metric": {}, "value": float(result[1])}]
		return [{"metric": s["metric"], "value": float(s["value"][1])} for s in result]

	async def query_range(self, promql: str, start: float, end: float, step: str) -> list[dict]:
		r = await self.http.get(
			"/api/v1/query_range",
			params={"query": promql, "start": start, "end": end, "step": step},
		)
		r.raise_for_status()
		return r.json()["data"]["result"]


def clamp_pct(v: float | None) -> int | None:
	if v is None or v != v:  # NaN
		return None
	return int(round(max(0.0, min(100.0, v))))


async def first_value(client: PrometheusClient, promql: str) -> float | None:
	rows = await client.query(promql)
	return rows[0]["value"] if rows else None


async def top_containers(client: PrometheusClient, cfg) -> list[dict]:
	"""Busiest containers by CPU, with their memory. Optional: empty if cAdvisor is absent."""
	try:
		cpu = await client.query(cfg.top_containers_cpu_query)
		mem = (
			await client.query(cfg.top_containers_memory_query)
			if cfg.top_containers_memory_query.strip()
			else []
		)
	except Exception:  # noqa: BLE001 - decoration, never fail the arcs for it
		return []
	mem_by = {(m["metric"].get("name"), m["metric"].get("instance")): m["value"] for m in mem}
	out = []
	for row in sorted(cpu, key=lambda r: r["value"], reverse=True)[:80]:
		name, host = row["metric"].get("name"), row["metric"].get("instance")
		if not name:
			continue
		mb = mem_by.get((name, host))
		out.append(
			{
				"name": name,
				"host": host or "",
				"cpu": round(max(0.0, row["value"]), 1),
				"mem_mb": round(mb / 1e6) if mb is not None else None,
			}
		)
	return out


class PrometheusCollector(Collector):
	name = "prometheus"

	@property
	def interval(self) -> int:
		return self.app.config.prometheus.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.app.config.prometheus.enabled

	def __init__(self, app: App):
		super().__init__(app)

	async def collect(self) -> dict:
		cfg = self.app.config.prometheus
		client = PrometheusClient(cfg.url)
		try:
			cpu = await first_value(client, cfg.cpu_query)
			mem = await first_value(client, cfg.memory_query)
			disk = await first_value(client, cfg.storage_query)
			net_bps = await first_value(client, cfg.network_query)
			top = await top_containers(client, cfg)
			# Scrape targets Prometheus can't reach (node_exporter, cAdvisor...): None means
			# the query itself failed, [] means every target is up.
			try:
				down = [
					{
						"job": r["metric"].get("job", "?"),
						"instance": r["metric"].get("instance", "?"),
					}
					for r in await client.query(cfg.down_targets_query)
				]
			except Exception:  # noqa: BLE001 - optional; the gauges still work
				down = None
			loads: dict[str, int] = {}
			if cfg.stack_load_query.strip():
				try:
					for row in await client.query(cfg.stack_load_query):
						stack = row["metric"].get("stack")
						if stack:
							loads[stack] = clamp_pct(row["value"]) or 0
				except Exception:  # noqa: BLE001 - per-stack load is optional decoration
					loads = {}
		finally:
			await client.close()
		capacity_bps = max(1, cfg.network_capacity_mbps) * 1_000_000
		return {
			"metrics": {
				"cpu": clamp_pct(cpu),
				"memory": clamp_pct(mem),
				"storage": clamp_pct(disk),
				"network": clamp_pct(net_bps / capacity_bps * 100 if net_bps is not None else None),
			},
			"network_mbps": round(net_bps / 1_000_000, 1) if net_bps is not None else None,
			"stack_load": loads,
			"top_containers": top,
			"down_targets": down,
		}
