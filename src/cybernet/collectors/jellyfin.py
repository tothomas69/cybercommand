"""Jellyfin: what's playing right now, and library size. Read-only."""

from typing import Any

import httpx

from .base import Collector

TICKS_PER_SECOND = 10_000_000


class JellyfinClient:
	def __init__(self, url: str, api_key: str):
		self.http = httpx.AsyncClient(
			base_url=url.rstrip("/"),
			timeout=15,
			headers={"Authorization": f'MediaBrowser Token="{api_key}"'},
		)

	async def close(self) -> None:
		await self.http.aclose()

	async def get(self, path: str, **params: Any) -> Any:
		r = await self.http.get(path, params=params or None)
		r.raise_for_status()
		return r.json()

	async def image(self, item_id: str, max_height: int = 300) -> httpx.Response:
		return await self.http.get(
			f"/Items/{item_id}/Images/Primary", params={"maxHeight": max_height}
		)


def now_playing(sessions: list[dict]) -> list[dict]:
	out = []
	for s in sessions:
		item = s.get("NowPlayingItem")
		if not item:
			continue
		play = s.get("PlayState") or {}
		runtime, pos = item.get("RunTimeTicks") or 0, play.get("PositionTicks") or 0
		kind = item.get("Type")
		if kind == "Episode":
			title = item.get("SeriesName") or item.get("Name")
			detail = f"S{item.get('ParentIndexNumber') or 0:02d}E{item.get('IndexNumber') or 0:02d} · {item.get('Name')}"
			poster_id = item.get("SeriesId") or item.get("Id")
		elif kind == "Movie":
			title, detail, poster_id = (
				item.get("Name"),
				str(item.get("ProductionYear") or ""),
				item.get("Id"),
			)
		else:
			title = item.get("Name")
			detail = " · ".join(
				x for x in (item.get("AlbumArtist") or "", item.get("Album") or "") if x
			)
			poster_id = item.get("AlbumId") or item.get("Id")
		out.append(
			{
				"user": s.get("UserName"),
				"title": title,
				"detail": detail,
				"kind": kind,
				"pct": int(pos / runtime * 100) if runtime else None,
				"left_min": int((runtime - pos) / TICKS_PER_SECOND / 60) if runtime else None,
				"paused": bool(play.get("IsPaused")),
				"device": s.get("DeviceName"),
				"client": s.get("Client"),
				"transcoding": (play.get("PlayMethod") == "Transcode")
				or bool(s.get("TranscodingInfo")),
				"poster_id": poster_id,
			}
		)
	return out


class JellyfinCollector(Collector):
	name = "jellyfin"

	@property
	def interval(self) -> int:
		return self.app.config.jellyfin.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.app.config.jellyfin.enabled and bool(self.app.secret("jellyfin_api_key"))

	def client(self) -> JellyfinClient:
		key = self.app.secret("jellyfin_api_key")
		if not key:
			raise RuntimeError("Jellyfin API key is not set")
		return JellyfinClient(self.app.config.jellyfin.url, key)

	async def collect(self) -> dict:
		client = self.client()
		try:
			info = await client.get("/System/Info")
			sessions = await client.get("/Sessions", activeWithinSeconds=960)
			counts = await client.get("/Items/Counts")
		finally:
			await client.close()
		return {
			"server": info.get("ServerName"),
			"version": info.get("Version"),
			"now_playing": now_playing(sessions),
			"counts": {
				"movies": counts.get("MovieCount"),
				"series": counts.get("SeriesCount"),
				"episodes": counts.get("EpisodeCount"),
			},
		}
