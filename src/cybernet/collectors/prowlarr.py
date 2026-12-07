"""Prowlarr: indexer health and stats, plus the two things worth doing with it.

Reads: indexers, their failure/back-off status, per-indexer stats for the last
few days, Prowlarr's own health warnings and the apps it syncs to. Search is a
read-only agent tool; "test all indexers" is a gateway action (`test_indexers`).
Grabbing a release directly is deliberately not offered: adds go through
Sonarr/Radarr so their quality rules apply.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .base import Collector
from .media import iso_ts

# Newznab top-level categories.
CATEGORIES = {"movie": 2000, "tv": 5000}
GRAB_PAGE = 500


class ProwlarrClient:
	def __init__(self, url: str, api_key: str):
		self.http = httpx.AsyncClient(
			base_url=url.rstrip("/"), headers={"X-Api-Key": api_key}, timeout=30
		)

	async def close(self) -> None:
		await self.http.aclose()

	async def get(self, path: str, **params: Any) -> Any:
		r = await self.http.get(f"/api/v1{path}", params=params or None)
		r.raise_for_status()
		return r.json()

	async def status(self, stats_days: int) -> dict[str, Any]:
		system = await self.get("/system/status")
		indexers = await self.get("/indexer")
		statuses = {s.get("indexerId"): s for s in await self.get("/indexerstatus")}
		end = datetime.now(UTC)
		stats_body = await self.get(
			"/indexerstats",
			startDate=(end - timedelta(days=stats_days)).isoformat(),
			endDate=end.isoformat(),
		)
		stats = {s.get("indexerId"): s for s in (stats_body or {}).get("indexers") or []}
		health = await self.get("/health")
		apps = await self.get("/applications")
		return summarize(system, indexers, statuses, stats, health, apps, stats_days, end)

	async def search(self, query: str, kind: str = "any", limit: int = 10) -> list[dict]:
		params: dict[str, Any] = {"query": query, "type": "search", "limit": 100}
		if kind in CATEGORIES:
			params["categories"] = CATEGORIES[kind]
		results = await self.get("/search", **params)
		rows = [
			{
				"title": r.get("title"),
				"indexer": r.get("indexer"),
				"protocol": r.get("protocol"),
				"size_gb": round((r.get("size") or 0) / 1e9, 1),
				"age_days": r.get("age"),
				"seeders": r.get("seeders"),
				"grabs": r.get("grabs"),
				"category": ((r.get("categories") or [{}])[0] or {}).get("name"),
			}
			for r in results or []
		]
		# Most-available first: seeders for torrents, grabs for usenet.
		rows.sort(key=lambda r: (r["seeders"] or 0) + (r["grabs"] or 0), reverse=True)
		return rows[:limit]

	async def grabs(self, since: float, pages: int = 4) -> list[dict]:
		"""Every NZB/torrent Prowlarr handed out since `since` (epoch), newest first.

		This is what the indexer sees: Sonarr records a grab only when the download
		client takes it, but Prowlarr records every download, rejected ones included."""
		names = {i.get("id"): i.get("name") for i in await self.get("/indexer")}
		out: list[dict] = []
		for page in range(1, pages + 1):
			body = await self.get(
				"/history",
				page=page,
				pageSize=GRAB_PAGE,
				sortKey="date",
				sortDirection="descending",
				eventType=1,  # releaseGrabbed
			)
			records = body.get("records") or []
			for r in records:
				ts = iso_ts(r.get("date"))
				if ts is None or ts < since:
					return out
				data = r.get("data") or {}
				out.append(
					{
						"indexer_id": r.get("indexerId"),
						"indexer": names.get(r.get("indexerId"), f"#{r.get('indexerId')}"),
						"title": data.get("grabTitle") or data.get("title") or "",
						"source": data.get("source") or "",
						"ts": ts,
					}
				)
			if len(records) < GRAB_PAGE:
				break
		return out

	async def indexer(self, indexer_id: int) -> dict:
		return await self.get(f"/indexer/{indexer_id}")

	async def set_indexer_enabled(self, indexer_id: int, enabled: bool) -> None:
		"""Switch one indexer on or off (Prowlarr → Indexers → Enable)."""
		body = await self.indexer(indexer_id)
		body["enable"] = enabled
		r = await self.http.put(f"/api/v1/indexer/{indexer_id}", json=body)
		r.raise_for_status()

	async def test_all(self) -> list[dict]:
		"""Prowlarr answers 400 when any indexer fails, with the per-indexer results as the body."""
		r = await self.http.post("/api/v1/indexer/testall")
		if r.status_code not in (200, 400):
			r.raise_for_status()
		body = r.json()
		if not isinstance(body, list):
			raise RuntimeError(f"unexpected testall response ({r.status_code}): {str(body)[:200]}")
		return body


def summarize(
	system: dict,
	indexers: list[dict],
	statuses: dict[Any, dict],
	stats: dict[Any, dict],
	health: list[dict],
	apps: list[dict],
	stats_days: int,
	now: datetime,
) -> dict[str, Any]:
	rows = []
	for ix in indexers:
		st = statuses.get(ix.get("id")) or {}
		sx = stats.get(ix.get("id")) or {}
		until = st.get("disabledTill")
		backing_off = bool(until) and _parse(until) > now
		if not ix.get("enable"):
			state = "disabled"
		elif backing_off:
			state = "backing_off"
		elif st.get("mostRecentFailure") and _parse(st["mostRecentFailure"]) > now - timedelta(
			hours=6
		):
			state = "failing"
		else:
			state = "ok"
		rows.append(
			{
				"id": ix.get("id"),
				"name": ix.get("name"),
				"protocol": ix.get("protocol"),
				"priority": ix.get("priority"),
				"state": state,
				"disabled_until": until if backing_off else None,
				"last_failure": st.get("mostRecentFailure"),
				"queries": sx.get("numberOfQueries", 0) + sx.get("numberOfRssQueries", 0),
				"grabs": sx.get("numberOfGrabs", 0),
				"failed_queries": sx.get("numberOfFailedQueries", 0),
				"failed_grabs": sx.get("numberOfFailedGrabs", 0),
				"avg_ms": sx.get("averageResponseTime"),
			}
		)
	rows.sort(key=lambda r: (r["state"] == "ok", (r["name"] or "").lower()))
	enabled = [r for r in rows if r["state"] != "disabled"]
	return {
		"version": system.get("version"),
		"indexers": rows,
		"counts": {
			"total": len(rows),
			"enabled": len(enabled),
			"ok": sum(1 for r in enabled if r["state"] == "ok"),
			"problems": sum(1 for r in enabled if r["state"] != "ok"),
		},
		"totals": {
			"queries": sum(r["queries"] for r in rows),
			"grabs": sum(r["grabs"] for r in rows),
			"days": stats_days,
		},
		"health": [
			{"type": h.get("type"), "source": h.get("source"), "message": h.get("message")}
			for h in health or []
		][:5],
		"apps": [
			{"name": a.get("name"), "kind": a.get("implementation"), "sync": a.get("syncLevel")}
			for a in apps or []
		],
	}


def _parse(ts: str) -> datetime:
	dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
	return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def client_for(app) -> ProwlarrClient:
	key = app.secret("prowlarr_api_key")
	if not key:
		raise RuntimeError("Prowlarr API key is not set")
	return ProwlarrClient(app.config.prowlarr.url, key)


class ProwlarrCollector(Collector):
	name = "prowlarr"

	@property
	def interval(self) -> int:
		return self.app.config.prowlarr.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.app.config.prowlarr.enabled and bool(self.app.secret("prowlarr_api_key"))

	async def collect(self) -> dict:
		client = client_for(self.app)
		try:
			return await client.status(self.app.config.prowlarr.stats_days)
		finally:
			await client.close()
