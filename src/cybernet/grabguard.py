"""Repeat-grab guard: stop Sonarr/Radarr fetching the same NZB over and over.

Indexers such as NZBFinder warn, then close, accounts that download the identical
NZB repeatedly. Every `media.grab_guard_minutes` this reads each app's grab history
for the last `repeat_grab_hours`:

- A release grabbed `repeat_grab_limit` times or more and still in the queue is
  removed and blocklisted, so the app picks a different release.
- A download waiting on an unavailable download client for `stuck_pending_minutes`
  is removed (not blocklisted): each retry fetches its NZB from the indexer again.

- The same NZB handed out by Prowlarr `repeat_grab_limit` times: that indexer is
  switched off in Prowlarr (`pause_indexer`). This is the one that catches a download
  client rejecting NZBs: Sonarr then never records a grab, but tries the next release
  and the same ones again on every search, and Prowlarr sees each download.

All go through the gateway (the Fix downloads mode), which re-reads Sonarr, Radarr
or Prowlarr before it removes or switches off anything. The owner gets one email per check that
stopped or found something; a removal that failed or was refused also opens a notice.

Code, not an agent: it works with the agents off or the Claude budget spent.
"""

import asyncio
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .collectors import prowlarr
from .collectors.media import (
	CLIENT_DOWN_STATES,
	KINDS,
	client_for,
	queued_release,
	repeat_grabs,
)
from .core import App
from .gateway.gateway import ALREADY_PAUSED, MEDIA_APP, NOT_QUEUED, WATCHDOG, Gateway

log = logging.getLogger(__name__)

SEEN_KEY = "media_repeat_grabs"
SOURCE = "grab_guard"  # the last check, shown with the data sources
SECRET = {"tv": "sonarr_api_key", "movie": "radarr_api_key"}
LINK = {"tv": "sonarr", "movie": "radarr"}


class GrabGuard:
	def __init__(self, app: App, gateway: Gateway):
		self.app, self.gateway = app, gateway

	def _clock(self, ts: float) -> str:
		try:
			zone = ZoneInfo(self.app.config.general.timezone)
		except Exception:  # noqa: BLE001 - a bad timezone setting shouldn't stop the guard
			zone = None
		return datetime.fromtimestamp(ts, zone).strftime("%a %H:%M")

	async def _stop(self, kind: str, title: str, indexer: str, why: str) -> tuple[str, str]:
		"""('stopped' | 'gone' | 'failed', message)."""
		res = await self.gateway.call(
			WATCHDOG,
			"stop_repeat_download",
			{"kind": kind, "title": title, "indexer": indexer, "why": why},
			reason=f"repeat-grab guard: {why}",
			trigger="repeat_grab",
		)
		if res.status == "executed":
			return "stopped", res.message
		if res.status == "denied" and NOT_QUEUED in res.message:
			return "gone", res.message
		return "failed", f"{res.status}: {res.message}"

	async def check(self) -> None:
		cfg = self.app.config.media
		if self.app.demo or not cfg.enabled or not cfg.grab_guard_enabled:
			return
		now = time.time()
		seen: dict[str, dict] = self.app.store.get(SEEN_KEY, {})
		stopped: list[str] = []
		dropped: list[str] = []
		gone: list[str] = []
		failed: list[str] = []
		kinds: set[str] = set()
		read: list[str] = []
		errors: list[str] = []

		for kind in KINDS:
			if not self.app.secret(SECRET[kind]):
				continue
			app_name = MEDIA_APP[kind]
			client = client_for(self.app, kind)
			try:
				grabs = await client.grabs(now - cfg.repeat_grab_hours * 3600)
				queue = await client.queue_items()
			except Exception as exc:  # noqa: BLE001 - the media collector reports an app that's down
				log.warning("repeat-grab guard: %s unreadable: %s", app_name, exc)
				errors.append(f"{app_name}: {type(exc).__name__}: {exc}"[:240])
				continue
			finally:
				await client.close()

			repeats = repeat_grabs(grabs, cfg.repeat_grab_limit)
			waiting = sum(1 for q in queue if q["state"] in CLIENT_DOWN_STATES)
			read.append(
				f"{app_name}: {len(grabs)} grabs in {cfg.repeat_grab_hours} h, "
				f"{len(repeats)} repeated, {waiting} waiting on the download client"
			)
			for rep in repeats:
				key = f"{kind}|{rep['key']}"
				if seen.get(key, {}).get("count", 0) >= rep["count"]:
					continue  # already handled at this count
				seen[key] = {"count": rep["count"], "ts": now}
				kinds.add(kind)
				line = (
					f"{app_name}: {rep['title']} ({rep['indexer'] or 'unknown indexer'}), "
					f"grabbed {rep['count']} times, last {self._clock(rep['last'])}"
				)
				if not queued_release(queue, rep["indexer"], rep["title"]):
					gone.append(line)
					continue
				outcome, msg = await self._stop(kind, rep["title"], rep["indexer"], "repeat")
				{"stopped": stopped, "gone": gone, "failed": failed}[outcome].append(
					line if outcome != "failed" else f"{line}: {msg}"
				)

			if cfg.stuck_pending_minutes:
				for q in queue:
					waited = now - (q["added"] or now)
					if (
						q["state"] not in CLIENT_DOWN_STATES
						or waited < cfg.stuck_pending_minutes * 60
					):
						continue
					key = f"{kind}|stuck|{q['id']}"
					if key in seen:
						continue
					seen[key] = {"count": 1, "ts": now}
					kinds.add(kind)
					line = (
						f"{app_name}: {q['title']}, waiting on an unavailable download "
						f"client for {int(waited // 60)} minutes"
					)
					outcome, msg = await self._stop(kind, q["title"], q["indexer"], "stuck")
					if outcome == "stopped":
						dropped.append(line)
					elif outcome == "failed":
						failed.append(f"{line}: {msg}")

		paused: list[str] = []
		if self.app.config.prowlarr.enabled and self.app.secret("prowlarr_api_key"):
			await self._check_prowlarr(now, seen, read, errors, paused, failed)

		self._status(read, errors)
		keep = now - 2 * cfg.repeat_grab_hours * 3600
		self.app.store.put(SEEN_KEY, {k: v for k, v in seen.items() if v["ts"] >= keep})
		if paused or stopped or dropped or gone or failed:
			await self._tell(paused, stopped, dropped, gone, failed, sorted(kinds))

	async def _check_prowlarr(
		self,
		now: float,
		seen: dict[str, dict],
		read: list[str],
		errors: list[str],
		paused: list[str],
		failed: list[str],
	) -> None:
		"""Prowlarr records every NZB it hands out, including ones the download client
		then rejects (which Sonarr never records). The same NZB again: switch the
		indexer off before the indexer bans the account."""
		cfg = self.app.config.media
		client = prowlarr.client_for(self.app)
		try:
			grabs = await client.grabs(now - cfg.repeat_grab_hours * 3600)
		except Exception as exc:  # noqa: BLE001 - reported as the guard's status
			log.warning("repeat-grab guard: Prowlarr unreadable: %s", exc)
			errors.append(f"Prowlarr: {type(exc).__name__}: {exc}"[:240])
			return
		finally:
			await client.close()
		repeats = repeat_grabs(grabs, cfg.repeat_grab_limit)
		read.append(
			f"Prowlarr: {len(grabs)} downloads in {cfg.repeat_grab_hours} h, "
			f"{len(repeats)} repeated"
		)
		by_indexer: dict[str, list[dict]] = {}
		for rep in repeats:
			key = f"prowlarr|{rep['key']}"
			if seen.get(key, {}).get("count", 0) >= rep["count"]:
				continue
			seen[key] = {"count": rep["count"], "ts": now}
			by_indexer.setdefault(rep["indexer"], []).append(rep)
		ids = {g["indexer"]: g["indexer_id"] for g in grabs}
		for name, reps in by_indexer.items():
			sources = sorted({g["source"] for g in grabs if g["indexer"] == name and g["source"]})
			nzbs = "; ".join(
				f"{r['title']} x{r['count']} (last {self._clock(r['last'])})" for r in reps[:8]
			) + (f"; and {len(reps) - 8} more" if len(reps) > 8 else "")
			line = (
				f"{name}: {len(reps)} NZB(s) downloaded again"
				f" by {', '.join(sources) or 'unknown'}: {nzbs}"
			)
			res = await self.gateway.call(
				WATCHDOG,
				"pause_indexer",
				{"indexer_id": ids[name], "title": reps[0]["title"]},
				reason="repeat-grab guard: the same NZB downloaded again",
				trigger="repeat_grab",
			)
			if res.status == "executed":
				paused.append(line)
			elif res.status == "denied" and ALREADY_PAUSED in res.message:
				paused.append(f"{line} (it was already switched off)")
			else:
				failed.append(f"{line}: {res.status}: {res.message}")

	def _status(self, read: list[str], errors: list[str]) -> None:
		"""The check's outcome as a data source, so a quiet guard is visibly working."""
		if errors or not read:
			self.app.store.source_error(
				SOURCE, "; ".join(errors) or "No Sonarr or Radarr API key is set."
			)
		else:
			self.app.store.source_ok(SOURCE, {"summary": "; ".join(read)})

	async def _tell(
		self,
		paused: list[str],
		stopped: list[str],
		dropped: list[str],
		gone: list[str],
		failed: list[str],
		kinds: list[str],
	) -> None:
		cfg = self.app.config.media
		lines = [
			"Indexers such as NZBFinder warn, then close, accounts that fetch the same "
			"NZB again and again. Each grab and each retry below fetched one.",
		]
		sections = [
			(
				"Switched off in Prowlarr: the same NZB was downloaded again. Find out why "
				"the download client refused it (NZBGet's Messages), then switch the "
				"indexer back on in Prowlarr → Indexers",
				paused,
			),
			(
				"Stopped: removed from the queue and blocklisted, so the app picks another release",
				stopped,
			),
			(
				"Dropped: each retry fetches the NZB again. Search for these once NZBGet is fixed",
				dropped,
			),
			(
				f"Grabbed repeatedly in the last {cfg.repeat_grab_hours} h, but already "
				"out of the queue (nothing to stop)",
				gone,
			),
			("Couldn't stop (needs you)", failed),
		]
		for heading, items in sections:
			if items:
				lines += ["", f"{heading}:", *(f"- {i}" for i in items)]
		parts = []
		if paused:
			parts.append(f"switched off {len(paused)} indexer(s)")
		if stopped:
			parts.append(f"stopped {len(stopped)}")
		if dropped:
			parts.append(f"dropped {len(dropped)}")
		title = f"Repeating downloads: {', '.join(parts)}" if parts else "Repeating downloads found"
		self.app.store.audit(
			actor=WATCHDOG,
			action="grab_guard:report",
			target="downloads",
			decision="executed",
			trigger="repeat_grab",
			result=f"{title}; {len(gone)} already gone; {len(failed)} failed",
		)
		if failed:
			title = "Repeating downloads need you"
			rid = self.app.store.add_request(
				"media",
				title,
				{
					"text": "\n".join(lines),
					"links": [*(["prowlarr"] if paused else []), *(LINK[k] for k in kinds)],
				},
				None,
				dedupe="media:repeat_grabs",
			)
			if rid:
				self.app.bus.publish("request", id=rid)
		res = await self.gateway.call(
			WATCHDOG,
			"email_report",
			{
				"title": title[:140],
				"body": "\n".join(lines),
				"kind": "incident",
				"links": ["console", *(["prowlarr"] if paused else []), *(LINK[k] for k in kinds)],
			},
			reason="repeat-grab guard",
			trigger="repeat_grab",
		)
		if res.status != "executed":
			log.warning("repeat-grab guard: email %s: %s", res.status, res.message)

	async def loop(self) -> None:
		await asyncio.sleep(60)  # let the collectors read the apps first
		while True:
			try:
				await self.check()
			except Exception as exc:  # noqa: BLE001 - never let one check kill the loop
				log.exception("repeat-grab guard failed")
				self.app.store.source_error(SOURCE, f"check failed: {type(exc).__name__}: {exc}")
			await asyncio.sleep(self.app.config.media.grab_guard_minutes * 60)
