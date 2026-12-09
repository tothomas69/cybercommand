"""Sonarr (TV), Radarr (movies) and NZBGet: library status, search, adding titles,
and download health.

Reads happen here and in the agent tools; adding a title is a gateway action
(`add_media`), so it gets the same audit, mode and daily limit as any write.

Download health: every poll turns Sonarr/Radarr health, stuck queue items and
NZBGet's own status into `issues`. One that persists for `watch_polls` polls is
confirmed: stored under MEDIA_ISSUES_KEY (orb, overview, daily report) and
published as `media_unhealthy`, which the media watchdog acts on.
"""

import math
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .. import alertacks
from .base import Collector

KINDS = ("tv", "movie")
APP_NAME = {"tv": "Sonarr", "movie": "Radarr", "nzbget": "NZBGet"}
MEDIA_ISSUES_KEY = "media_issues"
# Queue states that mean "the download client isn't answering" (a restart can help).
CLIENT_DOWN_STATES = {"downloadClientUnavailable"}
# Queue states that need a person or an import fix, not a restart.
QUEUE_WARN_STATES = {"warning", "failed"}
GRAB_PAGE = 250
# Health checks for a provider the app is backing off after failed requests. Short
# backoffs are routine (a rate limit, a slow answer), so these need
# `backoff_alert_minutes` in a row, not just `watch_polls`.
BACKOFF_CHECKS = {"IndexerStatusCheck", "ImportListStatusCheck", "NotificationStatusCheck"}


def iso_ts(value: Any) -> float | None:
	"""Sonarr/Radarr ISO dates ("2026-11-11T18:32:55Z") as epoch seconds."""
	if not value:
		return None
	try:
		return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
	except ValueError:
		return None


def release_key(indexer: str, title: str) -> str:
	"""One NZB: the same release title from the same indexer."""
	return f"{indexer.strip().casefold()}|{title.strip().casefold()}"


def repeat_grabs(grabs: list[dict], limit: int) -> list[dict]:
	"""Releases grabbed at least `limit` times, most-grabbed first."""
	groups: dict[str, list[dict]] = {}
	for g in grabs:
		if g.get("title"):
			groups.setdefault(release_key(g.get("indexer", ""), g["title"]), []).append(g)
	out = [
		{
			"key": key,
			"title": gs[0]["title"],
			"indexer": gs[0].get("indexer", ""),
			"count": len(gs),
			"last": max(g["ts"] for g in gs),
		}
		for key, gs in groups.items()
		if len(gs) >= limit
	]
	return sorted(out, key=lambda r: (-r["count"], r["title"]))


def queued_release(queue: list[dict], indexer: str, title: str) -> dict | None:
	"""The queue item for that release, if it is still there."""
	want = title.strip().casefold()
	for q in queue:
		same_indexer = not indexer or not q["indexer"] or q["indexer"] == indexer
		if q["title"].strip().casefold() == want and same_indexer:
			return q
	return None


def failure(exc: Exception) -> dict[str, Any]:
	"""A failed call as data. `auth` marks cybercommand's own login being refused
	(wrong password or API key): the service is up, a restart can't help, the owner must
	fix the saved credential."""
	out: dict[str, Any] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
	if isinstance(exc, PermissionError) or (
		isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403)
	):
		out["auth"] = True
	return out


class NzbgetClient:
	"""NZBGet JSON-RPC (http://host:6789/jsonrpc), basic auth."""

	def __init__(self, url: str, username: str, password: str):
		self.http = httpx.AsyncClient(
			base_url=url.rstrip("/"), auth=(username, password), timeout=10
		)

	async def close(self) -> None:
		await self.http.aclose()

	async def call(self, method: str, *params: Any) -> Any:
		r = await self.http.post(
			"/jsonrpc", json={"method": method, "params": list(params), "id": 1}
		)
		if r.status_code == 401:
			raise PermissionError("NZBGet refused the username/password")
		r.raise_for_status()
		body = r.json()
		if body.get("error"):
			raise RuntimeError(f"NZBGet {method}: {body['error']}")
		return body.get("result")

	async def status(self) -> dict[str, Any]:
		s = await self.call("status")
		groups = await self.call("listgroups", 0)
		return {
			"paused": bool(s.get("DownloadPaused")),
			"rate_kbs": round((s.get("DownloadRate") or 0) / 1024),
			"free_gb": round((s.get("FreeDiskSpaceMB") or 0) / 1024),
			"remaining_mb": s.get("RemainingSizeMB") or 0,
			"queue": len(groups or []),
			"standby": bool(s.get("ServerStandBy")),
		}


def nzbget_for(app) -> NzbgetClient:
	cfg = app.config.media
	return NzbgetClient(cfg.nzbget_url, cfg.nzbget_username, app.secret("nzbget_password") or "")


class ArrClient:
	"""Sonarr and Radarr share the v3 API shape; `kind` picks the differences."""

	def __init__(self, kind: str, url: str, api_key: str):
		assert kind in KINDS, f"unknown media kind {kind!r}"
		self.kind = kind
		self.http = httpx.AsyncClient(
			base_url=url.rstrip("/"), headers={"X-Api-Key": api_key}, timeout=20
		)

	async def close(self) -> None:
		await self.http.aclose()

	async def get(self, path: str, **params: Any) -> Any:
		r = await self.http.get(f"/api/v3{path}", params=params or None)
		r.raise_for_status()
		return r.json()

	@property
	def item(self) -> str:
		return "series" if self.kind == "tv" else "movie"

	async def status(self) -> dict[str, Any]:
		queue = await self.get(
			"/queue",
			pageSize=50,
			**(
				{"includeSeries": "true", "includeEpisode": "true"}
				if self.kind == "tv"
				else {"includeMovie": "true"}
			),
		)
		library = await self.get(f"/{self.item}")
		if self.kind == "tv":
			missing = (await self.get("/wanted/missing", pageSize=1)).get("totalRecords", 0)
		else:
			missing = sum(
				1
				for m in library
				if m.get("monitored") and not m.get("hasFile") and m.get("isAvailable", True)
			)
		now = datetime.now(UTC)
		calendar = await self.get(
			"/calendar",
			start=now.isoformat(),
			end=(now + timedelta(days=7)).isoformat(),
			**({"includeSeries": "true"} if self.kind == "tv" else {}),
		)
		recent = await self.recent()
		health = await self.get("/health")
		disks = await self.get("/diskspace")
		records = queue.get("records") or []
		stuck = [self._queue_item(q) for q in records if self._state(q) in CLIENT_DOWN_STATES]
		warned = [
			self._queue_item(q)
			for q in records
			if self._state(q) not in CLIENT_DOWN_STATES
			and (
				q.get("status") in QUEUE_WARN_STATES
				or q.get("trackedDownloadStatus") in ("warning", "error")
			)
		]
		return {
			"library": len(library),
			"missing": missing,
			"queue": [self._queue_item(q) for q in records][:10],
			"queue_total": queue.get("totalRecords", 0),
			# Watchdog inputs: waiting on an unreachable client, and items needing a person.
			"queue_stuck": {"count": len(stuck), "titles": [q["title"] for q in stuck][:5]},
			"queue_warned": {"count": len(warned), "titles": [q["title"] for q in warned][:5]},
			"upcoming": [self._calendar_item(c) for c in calendar][:8],
			"recent": recent,
			"health": [
				{"type": h.get("type"), "source": h.get("source"), "message": h.get("message")}
				for h in health
			][:8],
			"disks": [
				{
					"path": d.get("path"),
					"free_gb": round((d.get("freeSpace") or 0) / 1e9),
					"total_gb": round((d.get("totalSpace") or 0) / 1e9),
				}
				for d in disks
			],
		}

	async def recent(self, limit: int = 30) -> list[dict]:
		"""Recently imported titles, newest first. Episodes of one show imported together
		(a season pack, a binge catch-up) become one entry."""
		extra = (
			{"includeSeries": "true", "includeEpisode": "true"}
			if self.kind == "tv"
			else {"includeMovie": "true"}
		)
		body = await self.get(
			"/history",
			page=1,
			pageSize=limit,
			sortKey="date",
			sortDirection="descending",
			eventType=3,
			**extra,
		)
		out: list[dict] = []
		for r in body.get("records") or []:
			item = r.get("series") or r.get("movie") or {}
			poster = next(
				(
					i.get("remoteUrl")
					for i in item.get("images") or []
					if i.get("coverType") == "poster"
				),
				None,
			)
			if poster and "image.tmdb.org" in poster:
				poster = poster.replace("/original/", "/w342/")  # a wall poster, not a 4K original
			quality = ((r.get("quality") or {}).get("quality") or {}).get("name")
			if self.kind == "tv":
				ep = r.get("episode") or {}
				code = (ep.get("seasonNumber"), ep.get("episodeNumber"))
				# One card per show and season, however the imports were interleaved.
				same = next(
					(
						e
						for e in out
						if e["kind"] == "tv"
						and e["title"] == item.get("title")
						and e["season"] == code[0]
					),
					None,
				)
				if same:
					same["episodes"].append(code[1])
					continue
				out.append(
					{
						"kind": "tv",
						"title": item.get("title"),
						"season": code[0],
						"episodes": [code[1]],
						"episode_title": ep.get("title"),
						"quality": quality,
						"when": r.get("date"),
						"poster": poster,
					}
				)
			else:
				out.append(
					{
						"kind": "movie",
						"title": item.get("title"),
						"year": item.get("year"),
						"quality": quality,
						"when": r.get("date"),
						"poster": poster,
					}
				)
		for e in out:
			if e["kind"] == "tv":
				eps = sorted(
					{x for x in e.pop("episodes") if x is not None}
				)  # re-imports/upgrades count once
				season = e.pop("season") or 0
				if len(eps) == 1:
					e["detail"] = f"S{season:02d}E{eps[0]:02d}" + (
						f" · {e['episode_title']}" if e.get("episode_title") else ""
					)
				elif eps:
					e["detail"] = f"S{season:02d}E{eps[0]:02d}–E{eps[-1]:02d} · {len(eps)} episodes"
				else:
					e["detail"] = f"Season {season}"
				e.pop("episode_title", None)
			else:
				e["detail"] = str(e.get("year") or "")
		return out[:12]

	@staticmethod
	def _state(q: dict) -> str | None:
		"""Sonarr/Radarr put 'download client unavailable' in status or trackedDownloadState."""
		s = q.get("status")
		return s if s in CLIENT_DOWN_STATES else q.get("trackedDownloadState") or s

	async def test_download_clients(self) -> list[dict]:
		"""Ask the app to test every download client it has (read-only on the client side)."""
		names = {c.get("id"): c.get("name") for c in await self.get("/downloadclient")}
		r = await self.http.post("/api/v3/downloadclient/testall")
		r.raise_for_status()
		return [
			{
				"name": names.get(t.get("id"), f"#{t.get('id')}"),
				"ok": bool(t.get("isValid")),
				"error": "; ".join(
					f.get("errorMessage") or "" for f in t.get("validationFailures") or []
				)[:200],
			}
			for t in r.json()
		]

	async def check_health(self) -> None:
		"""Re-run the app's own health checks now, so a fixed client stops being flagged."""
		r = await self.http.post("/api/v3/command", json={"name": "CheckHealth"})
		r.raise_for_status()

	async def refresh_downloads(self) -> None:
		"""Re-read the download client's queue now, so items marked "download client
		unavailable" pick up again once the client answers."""
		r = await self.http.post("/api/v3/command", json={"name": "RefreshMonitoredDownloads"})
		r.raise_for_status()

	async def grabs(self, since: float, pages: int = 4) -> list[dict]:
		"""Releases the app grabbed since `since` (epoch seconds), newest first.

		Each grab is one NZB fetched from the indexer, which is what indexers count."""
		out: list[dict] = []
		for page in range(1, pages + 1):
			body = await self.get(
				"/history",
				page=page,
				pageSize=GRAB_PAGE,
				sortKey="date",
				sortDirection="descending",
				eventType=1,  # grabbed
			)
			records = body.get("records") or []
			for r in records:
				ts = iso_ts(r.get("date"))
				if ts is None or ts < since:
					return out
				out.append(
					{
						"title": r.get("sourceTitle") or "",
						"indexer": (r.get("data") or {}).get("indexer") or "",
						"ts": ts,
					}
				)
			if len(records) < GRAB_PAGE:
				break
		return out

	async def queue_items(self) -> list[dict]:
		"""Everything in the queue, pending releases included, with its id and state."""
		body = await self.get("/queue", page=1, pageSize=500)
		return [
			{
				"id": q.get("id"),
				"title": q.get("title") or "",
				"indexer": q.get("indexer") or "",
				"state": self._state(q),
				"added": iso_ts(q.get("added")),
			}
			for q in body.get("records") or []
			if q.get("id") is not None
		]

	async def remove_queued(self, queue_id: int, blocklist: bool) -> None:
		"""Remove one queue item (also from NZBGet). blocklist=True also stops the app
		grabbing that exact release again, and it searches for another one."""
		r = await self.http.delete(
			f"/api/v3/queue/{queue_id}",
			params={
				"removeFromClient": "true",
				"blocklist": "true" if blocklist else "false",
				"skipRedownload": "false",
			},
		)
		r.raise_for_status()

	def _queue_item(self, q: dict) -> dict:
		size, left = q.get("size") or 0, q.get("sizeleft") or 0
		if self.kind == "tv":
			ep = q.get("episode") or {}
			title = f"{(q.get('series') or {}).get('title', q.get('title'))} S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"
		else:
			m = q.get("movie") or {}
			title = f"{m.get('title', q.get('title'))} ({m.get('year', '')})"
		return {
			"title": title,
			"status": q.get("status"),
			"state": q.get("trackedDownloadState"),
			"pct": int(round((1 - left / size) * 100)) if size else 0,
			"eta": q.get("timeleft"),
		}

	def _calendar_item(self, c: dict) -> dict:
		if self.kind == "tv":
			return {
				"title": f"{(c.get('series') or {}).get('title', '')} S{c.get('seasonNumber', 0):02d}E{c.get('episodeNumber', 0):02d}",
				"when": c.get("airDateUtc"),
				"has_file": c.get("hasFile"),
			}
		return {
			"title": f"{c.get('title')} ({c.get('year', '')})",
			"when": c.get("digitalRelease") or c.get("physicalRelease") or c.get("inCinemas"),
			"has_file": c.get("hasFile"),
		}

	async def lookup(self, term: str) -> list[dict]:
		results = await self.get(f"/{self.item}/lookup", term=term)
		out = []
		for r in results[:6]:
			out.append(
				{
					"kind": self.kind,
					"title": r.get("title"),
					"year": r.get("year"),
					"id": r.get("tvdbId") if self.kind == "tv" else r.get("tmdbId"),
					"in_library": bool(r.get("id")),
					"overview": (r.get("overview") or "")[:240],
					"network": r.get("network") if self.kind == "tv" else r.get("studio"),
					"seasons": len(r.get("seasons") or []) if self.kind == "tv" else None,
				}
			)
		return out

	async def find(self, external_id: int) -> dict | None:
		"""The full lookup record for a tvdb/tmdb id (what the add endpoint needs)."""
		term = f"tvdb:{external_id}" if self.kind == "tv" else f"tmdb:{external_id}"
		results = await self.get(f"/{self.item}/lookup", term=term)
		key = "tvdbId" if self.kind == "tv" else "tmdbId"
		return next((r for r in results if r.get(key) == external_id), None)

	async def defaults(self, profile_name: str, root_path: str) -> tuple[int, str]:
		"""Quality profile and root folder for a new title: an explicit setting if given,
		otherwise whatever most of the existing library uses, so new titles land with the rest."""
		profiles = await self.get("/qualityprofile")
		roots = await self.get("/rootfolder")
		if not profiles or not roots:
			raise RuntimeError(f"{self.item}: no quality profile or root folder configured")
		profile = (
			next((p for p in profiles if p.get("name") == profile_name), None)
			if profile_name
			else None
		)
		root = next((r for r in roots if r.get("path") == root_path), None) if root_path else None
		if profile is None or root is None:
			library = await self.get(f"/{self.item}")
			if profile is None:
				counts = Counter(
					i.get("qualityProfileId") for i in library if i.get("qualityProfileId")
				)
				top = counts.most_common(1)[0][0] if counts else None
				profile = next((p for p in profiles if p["id"] == top), profiles[0])
			if root is None:

				def root_of(item: dict) -> str | None:
					path = item.get("rootFolderPath") or item.get("path") or ""
					return next((r["path"] for r in roots if path.startswith(r["path"])), None)

				counts = Counter(r for r in (root_of(i) for i in library) if r)
				top = counts.most_common(1)[0][0] if counts else None
				root = next((r for r in roots if r["path"] == top), roots[0])
		return profile["id"], root["path"]

	async def add(self, record: dict, profile_id: int, root: str, search: bool) -> dict:
		body = {**record, "qualityProfileId": profile_id, "rootFolderPath": root, "monitored": True}
		if self.kind == "tv":
			body["addOptions"] = {"monitor": "all", "searchForMissingEpisodes": search}
			body.setdefault("languageProfileId", 1)
			body["seasonFolder"] = True
		else:
			body["addOptions"] = {"searchForMovie": search}
			body["minimumAvailability"] = "released"
		r = await self.http.post(f"/api/v3/{self.item}", json=body)
		if r.status_code >= 400:
			raise RuntimeError(f"{self.item} add refused ({r.status_code}): {r.text[:200]}")
		return r.json()


def client_for(app, kind: str) -> ArrClient:
	cfg = app.config.media
	url, secret = (
		(cfg.sonarr_url, "sonarr_api_key") if kind == "tv" else (cfg.radarr_url, "radarr_api_key")
	)
	key = app.secret(secret)
	if not key:
		raise RuntimeError(f"{'Sonarr' if kind == 'tv' else 'Radarr'} API key is not set")
	return ArrClient(kind, url, key)


# What the owner does about each Sonarr/Radarr health check a restart can't fix, keyed by
# the check's `source`. {app} is Sonarr or Radarr. Unknown checks get GENERIC_STEP.
HEALTH_STEPS = {
	"UpdateCheck": (
		"Nothing to do in {app} itself: it runs from the linuxserver.io image, so the update "
		"comes as a new image. Update the arrstack stack (merge Renovate's homelab-stacks PR "
		"for it, or re-pull and redeploy arrstack in Portainer)."
	),
	"IndexerStatusCheck": (
		"The indexer is refusing or failing requests, so {app} backs off from it. Check the "
		"indexer's own site or email (API limit, account problem), then run Test All "
		"Indexers on the Prowlarr card in the console."
	),
	"IndexerLongTermStatusCheck": (
		"The indexer has failed for over 6 hours. Check your account on the indexer's site; "
		"if it's gone for good, disable it in Prowlarr → Indexers."
	),
	"IndexerRssCheck": (
		"No indexer has RSS on. In Prowlarr → Indexers, enable RSS on at least one, then "
		"let Prowlarr sync to {app}."
	),
	"IndexerSearchCheck": (
		"No indexer has search on. In Prowlarr → Indexers, enable search on at least one."
	),
	"RootFolderCheck": (
		"A root folder is missing. Check the NAS share is mounted in the arrstack containers, "
		"or fix the path in {app} → Settings → Media Management → Root Folders."
	),
	"MountCheck": (
		"A media folder is mounted read-only. Fix the arrstack volume mount (it must be "
		"read-write), then redeploy arrstack."
	),
	"RemotePathMappingCheck": (
		"{app} can't find NZBGet's finished downloads. Make the NZBGet and {app} containers "
		"see the same download path, or add a mapping in {app} → Settings → Download "
		"Clients → Remote Path Mappings."
	),
	"DownloadClientRootFolderCheck": (
		"NZBGet saves downloads inside a {app} root folder. Change NZBGet's DestDir or "
		"category folder so it's outside the library."
	),
	"ImportMechanismCheck": (
		"Turn on Completed Download Handling in {app} → Settings → Download Clients."
	),
	"ImportListStatusCheck": (
		"An import list is failing. Check it in {app} → Settings → Import Lists."
	),
	"NotificationStatusCheck": (
		"A notification (Connect) is failing. Check it in {app} → Settings → Connect."
	),
	"ApiKeyValidationCheck": (
		"{app}'s API key is invalid. Generate a new one in {app} → Settings → General, then "
		"update it in Prowlarr and in the console (Data sources → {app})."
	),
	"SystemTimeCheck": "The clock on the arrstack host is wrong. Fix its time sync (NTP).",
	"ProxyCheck": "{app} can't reach its proxy. Check {app} → Settings → General → Proxy.",
	"RecyclingBinCheck": (
		"{app} can't write to its recycling bin. Fix the folder's permissions or clear it in "
		"{app} → Settings → Media Management."
	),
}
GENERIC_STEP = "Open {app} → System → Status: the message there links to {app}'s wiki page for it."
QUEUE_WARNED_STEP = (
	"Open {app} → Activity → Queue and hover the warning on each item to see why. It's "
	"usually an import problem (a name {app} couldn't match, or a path or permission "
	"issue): use Manual Import, or remove the item and search again."
)


NZBGET_PAUSED_STEP = (
	"Resume it in NZBGet (the pause button at the top). If it paused itself, check its "
	"Messages first: it pauses when the disk is nearly full."
)
NZBGET_DISK_STEP = (
	"Free up space on the volume NZBGet downloads to, or clear finished "
	"downloads it couldn't import (NZBGet → History)."
)


def todo_for_key(key: str) -> str:
	"""The next step for an issue key, so older notices can be given one too."""
	kind, _, rest = key.partition(":")
	if kind in KINDS and rest.startswith("health:"):
		return next_step(kind, rest.removeprefix("health:"))
	if kind in KINDS and rest == "queue_warned":
		return QUEUE_WARNED_STEP.format(app=APP_NAME[kind])
	return {"nzbget:paused": NZBGET_PAUSED_STEP, "nzbget:disk": NZBGET_DISK_STEP}.get(key, "")


def next_step(kind: str, source: str | None) -> str:
	"""What the owner should do about a health check that a restart won't fix."""
	return HEALTH_STEPS.get(source or "", GENERIC_STEP).format(app=APP_NAME[kind])


def _download_related(h: dict) -> bool:
	return (h.get("source") or "").startswith("DownloadClient") or "download client" in (
		h.get("message") or ""
	).lower()


def media_issues(data: dict, cfg: Any) -> dict[str, dict]:
	"""Everything wrong with downloads right now, keyed so a repeat is the same issue.

	`fixable` means restarting NZBGet, Sonarr or Radarr might clear it; anything else
	goes straight to the owner, because restarting wouldn't help. A refused login is never
	fixable: the service is up and cybercommand's saved password or key is wrong.
	"""
	out: dict[str, dict] = {}

	def add(key: str, app: str, message: str, fixable: bool, todo: str = "") -> None:
		out[key] = {"key": key, "app": APP_NAME[app], "message": message, "fixable": fixable}
		if todo:
			out[key]["todo"] = todo
		if key.endswith(":login"):
			# cybercommand's own credential, not downloads failing: the owner gets an email,
			# the orb stays calm (alert False), and it clears when the login works.
			out[key]["alert"] = False

	for kind in KINDS:
		d = data.get(kind)
		if d is None:
			continue
		name = APP_NAME[kind]
		if d.get("auth"):
			add(
				f"{kind}:login",
				kind,
				f"{name} refused cybercommand's API key ({d['error']}). Update it in the console:"
				f" Data sources → {name} ({name} → Settings → General → API Key).",
				False,
			)
			continue
		if "error" in d:
			add(f"{kind}:unreachable", kind, f"{name} isn't answering: {d['error']}", True)
			continue
		for h in d.get("health") or []:
			if h.get("type") not in ("warning", "error"):
				continue
			fix = _download_related(h)
			add(
				f"{kind}:health:{h.get('source')}",
				kind,
				f"{name}: {h.get('message')}",
				fix,
				"" if fix else next_step(kind, h.get("source")),
			)
		stuck = d.get("queue_stuck") or {}
		if stuck.get("count"):
			add(
				f"{kind}:queue_stuck",
				kind,
				f"{name}: {stuck['count']} download(s) waiting on an unavailable download client"
				f" ({', '.join(stuck.get('titles') or [])})",
				True,
			)
		warned = d.get("queue_warned") or {}
		if warned.get("count"):
			add(
				f"{kind}:queue_warned",
				kind,
				f"{name}: {warned['count']} download(s) need attention"
				f" ({', '.join(warned.get('titles') or [])})",
				False,
				QUEUE_WARNED_STEP.format(app=name),
			)
	nz = data.get("nzbget")
	if nz is not None:
		if nz.get("auth"):
			# NZBGet is up; only cybercommand's own login failed. Sonarr and Radarr may
			# still reach it fine, so this says nothing about downloads by itself.
			add(
				"nzbget:login",
				"nzbget",
				"NZBGet refused cybercommand's username/password, so its status can't be read."
				" Set it in the console: Data sources → NZBGet (NZBGet → Settings → Security"
				" → ControlUsername / ControlPassword).",
				False,
			)
		elif "error" in nz:
			add("nzbget:unreachable", "nzbget", f"NZBGet isn't answering: {nz['error']}", True)
		else:
			if nz.get("paused") and nz.get("queue"):
				add(
					"nzbget:paused",
					"nzbget",
					f"NZBGet is paused with {nz['queue']} in its queue",
					False,
					NZBGET_PAUSED_STEP,
				)
			if nz.get("free_gb", 1e9) < cfg.low_disk_gb:
				add(
					"nzbget:disk",
					"nzbget",
					f"NZBGet has only {nz['free_gb']} GB free",
					False,
					NZBGET_DISK_STEP,
				)
	return out


class MediaCollector(Collector):
	name = "media"

	def __init__(self, app):
		super().__init__(app)
		self._streaks: dict[str, int] = {}

	@property
	def interval(self) -> int:
		return self.app.config.media.interval_seconds

	@property
	def enabled(self) -> bool:
		return self.app.config.media.enabled and bool(
			self.app.secret("sonarr_api_key") or self.app.secret("radarr_api_key")
		)

	async def collect(self) -> dict:
		out: dict[str, Any] = {}
		errors = []
		for kind, secret in (("tv", "sonarr_api_key"), ("movie", "radarr_api_key")):
			if not self.app.secret(secret):
				continue
			client = client_for(self.app, kind)
			try:
				out[kind] = await client.status()
			except Exception as exc:  # noqa: BLE001 - keep the other app's data
				errors.append(f"{kind}: {type(exc).__name__}: {exc}")
				out[kind] = failure(exc)
			finally:
				await client.close()
		if errors and len(errors) == len(out):
			raise RuntimeError("; ".join(errors))
		cfg = self.app.config.media
		if cfg.nzbget_enabled:
			nz = nzbget_for(self.app)
			try:
				out["nzbget"] = await nz.status()
			except Exception as exc:  # noqa: BLE001 - NZBGet being down is the thing we watch for
				out["nzbget"] = failure(exc)
			finally:
				await nz.close()
		return out

	def polls_needed(self, key: str) -> int:
		"""Polls in a row an issue must show before it is confirmed."""
		cfg = self.app.config.media
		if key.partition(":health:")[2] in BACKOFF_CHECKS:
			return max(cfg.watch_polls, math.ceil(cfg.backoff_alert_minutes * 60 / self.interval))
		return cfg.watch_polls

	async def after(self, data: dict) -> None:
		"""Confirm issues that persist, clear ones that are gone, and tell the watchdog."""
		now_issues = media_issues(data, self.app.config.media)
		confirmed = {i["key"]: i for i in self.app.store.get(MEDIA_ISSUES_KEY, [])}
		self._streaks = {k: self._streaks.get(k, 0) + 1 for k in now_issues}
		new = []
		for key, issue in now_issues.items():
			if key in confirmed:
				confirmed[key] |= issue  # latest wording and flags; `since` stays
			elif self._streaks[key] >= self.polls_needed(key):
				confirmed[key] = issue | {"since": time.time()}
				new.append(confirmed[key])
		cleared = [confirmed.pop(k) for k in list(confirmed) if k not in now_issues]
		self.app.store.put(MEDIA_ISSUES_KEY, list(confirmed.values()))
		alertacks.drop(self.app, "media", [i["key"] for i in cleared])
		if new:
			self.app.bus.publish("media_unhealthy", issues=new)
		if cleared:
			self.app.bus.publish("media_recovered", issues=cleared)
