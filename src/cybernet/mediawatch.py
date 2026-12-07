"""Media watchdog: fix the download pipeline on its own, and tell the owner only if it can't.

Driven by `media_unhealthy` from the media collector (an issue seen on
`watch_polls` polls in a row). For issues a restart can clear (NZBGet, Sonarr or
Radarr not answering, the apps saying the download client is unavailable,
downloads stuck waiting on it), it works up a ladder and stops at the first
step that fixes it:

  1. Probe: NZBGet's own status, plus Sonarr's and Radarr's "test all download
     clients". If the clients test fine, ask the apps to re-run their health
     checks and re-read the client's queue: often the warning was just stale.
  2. A client test fails or NZBGet isn't answering: restart NZBGet, then verify.
  3. An app still not answering or still reporting stuck downloads: restart that
     app (Sonarr and/or Radarr), then verify.
  4. Still broken, or a restart was refused: escalate right away with a notice
     (orb amber) and an incident email with the evidence.

The owner is never asked to approve a restart: every restart is the watchdog's own, under
the gateway's mode, cooldown, daily limit and kill switch. He hears only when the
ladder ran out.

cybercommand's own login being refused (wrong NZBGet password, wrong API key) is
not a download problem: the service is up. It goes to the owner as "needs you" and
doesn't count against NZBGet; the apps' own client tests decide if it's healthy.

Issues a restart can't fix (a full disk, NZBGet paused, imports needing a person)
are escalated immediately without a restart.

Notices close themselves: when the collector reports an issue gone
(`media_recovered`), or the watchdog fixes it, the matching notice is resolved and
the orb calms down without the owner dismissing anything. A refused login is email only
(no notice, orb stays calm) and clears from the console when the login works.

This is code, not an agent: it works with the agents off or the Claude budget
spent. Every step lands in the audit log as actor "watchdog".
"""

import asyncio
import json
import logging
from typing import Any

from .collectors.media import (
	KINDS,
	MEDIA_ISSUES_KEY,
	client_for,
	failure,
	media_issues,
	nzbget_for,
	todo_for_key,
)
from .core import App
from .gateway.gateway import MEDIA_APP, WATCHDOG, Gateway

log = logging.getLogger(__name__)

SECRET = {"tv": "sonarr_api_key", "movie": "radarr_api_key"}
POLL_SECONDS = 10
# After asking the apps to re-check (step 1): CheckHealth and the queue refresh are
# queued commands, so give them a moment before deciding a restart is needed.
SETTLE_SECONDS = 30


def _short(data: Any) -> str:
	return json.dumps(data, default=str)[:1500]


async def probe(app: App) -> dict[str, Any]:
	"""NZBGet status and each app's download-client test, errors included."""
	out: dict[str, Any] = {}
	if app.config.media.nzbget_enabled:
		nz = nzbget_for(app)
		try:
			out["nzbget"] = await nz.status()
		except Exception as exc:  # noqa: BLE001 - the error is the finding
			out["nzbget"] = failure(exc)
		finally:
			await nz.close()
	for kind in KINDS:
		if not app.secret(SECRET[kind]):
			continue
		client = client_for(app, kind)
		try:
			out[kind] = await client.test_download_clients()
		except Exception as exc:  # noqa: BLE001
			out[kind] = failure(exc)
		finally:
			await client.close()
	return out


def _tests(probe: dict[str, Any]) -> dict[str, list[dict]]:
	"""The apps that answered their download-client test, with the results."""
	return {k: v for k, v in probe.items() if k in KINDS and isinstance(v, list)}


def nzbget_broken(probe: dict[str, Any]) -> bool:
	"""NZBGet itself looks down: it doesn't answer, or an app's client test fails.

	A refused login is cybercommand's password, not NZBGet: when the apps reach it,
	it's fine."""
	nz = probe.get("nzbget")
	if isinstance(nz, dict) and "error" in nz and not (nz.get("auth") and _tests(probe)):
		return True
	return any(not all(t["ok"] for t in r) for r in _tests(probe).values())


def app_down(probe: dict[str, Any], kind: str) -> bool:
	r = probe.get(kind)
	return isinstance(r, dict) and "error" in r and not r.get("auth")


class MediaWatch:
	def __init__(self, app: App, gateway: Gateway, collector: Any):
		self.app, self.gateway, self.collector = app, gateway, collector
		self._busy = False
		self._refused: list[str] = []  # restarts the gateway refused in the current repair
		self._tasks: set[asyncio.Task] = set()  # keep repairs referenced until done
		self.sleep = asyncio.sleep  # tests replace this

	# ---------- probes ----------

	async def probe(self) -> dict[str, Any]:
		return await probe(self.app)

	@staticmethod
	def healthy(probe: dict[str, Any]) -> bool:
		return not nzbget_broken(probe) and not any(app_down(probe, k) for k in KINDS)

	async def recheck_apps(self) -> None:
		"""Ask each app to re-run its health checks and re-read the client's queue."""
		for kind in KINDS:
			if not self.app.secret(SECRET[kind]):
				continue
			client = client_for(self.app, kind)
			try:
				await client.check_health()
				await client.refresh_downloads()
			except Exception as exc:  # noqa: BLE001 - best effort; the verify step decides
				log.warning("media watch: %s re-check failed: %s", kind, exc)
			finally:
				await client.close()

	async def fixed(self) -> tuple[bool, dict, list[dict]]:
		"""Fresh probe and fresh collect: no failing client and no fixable issue left."""
		probe = await self.probe()
		if not self.healthy(probe):
			return False, probe, []
		await self.recheck_apps()
		try:
			data = await self.collector.collect()
		except Exception as exc:  # noqa: BLE001
			return False, probe, [{"message": f"media poll failed: {exc}"}]
		left = [i for i in media_issues(data, self.app.config.media).values() if i["fixable"]]
		return not left, probe, left

	async def wait_until_fixed(self, seconds: int | None = None) -> tuple[bool, dict, list[dict]]:
		limit = seconds or self.app.config.media.fix_wait_seconds
		waited, result = 0, (False, {}, [])
		while waited < limit:
			await self.sleep(POLL_SECONDS)
			waited += POLL_SECONDS
			result = await self.fixed()
			if result[0]:
				break
		return result

	# ---------- the flow ----------

	async def handle(self, issues: list[dict]) -> None:
		if self.app.demo:
			return
		for issue in (i for i in issues if not i["fixable"]):
			await self.escalate(
				f"{issue['app']}: needs you",
				issue["message"]
				+ (f"\n\nWhat to do: {issue['todo']}" if issue.get("todo") else "")
				+ "\n\nA restart won't fix this, so the watchdog didn't try one.",
				dedupe=f"media:{issue['key']}",
				notice=issue.get("alert", True),
			)
		fixable = [i for i in issues if i["fixable"]]
		if not fixable or self._busy:
			return
		self._busy = True
		try:
			await self.repair(fixable)
		except Exception as exc:  # noqa: BLE001 - a crash here must still reach the owner
			log.exception("media watch repair failed")
			await self.escalate(
				"Download repair crashed",
				f"{'; '.join(i['message'] for i in fixable)}\nWatchdog error: {exc}",
			)
		finally:
			self._busy = False

	@staticmethod
	def _apps_to_restart(issues: list[dict], probe: dict, left: list[dict]) -> list[str]:
		"""Apps that are down, fail their client test, or still report a fixable issue."""
		keys = [i.get("key", "") for i in (left or issues)]
		return [
			k
			for k in KINDS
			if app_down(probe, k)
			or any(key.startswith(f"{k}:") for key in keys)
			or not all(t["ok"] for t in _tests(probe).get(k, []))
		]

	async def _restart(self, action: str, params: dict, why: str, probe: dict) -> bool:
		"""Restart through the gateway. False if refused (kept for the escalation)."""
		res = await self.gateway.call(
			WATCHDOG,
			action,
			params,
			reason=f"{why} | probe: {_short(probe)}"[:500],
			trigger="media_unhealthy",
		)
		if res.status == "executed":
			return True
		self._refused.append(f"{action}{' ' + json.dumps(params) if params else ''}: {res.message}")
		return False

	async def repair(self, issues: list[dict]) -> None:
		cfg = self.app.config.media
		what = "; ".join(i["message"] for i in issues)
		self._audit("detected", what)
		self._refused = []
		restarted: list[str] = []
		before = await self.probe()
		after, left = before, issues

		# 1. Clients test fine: the warning may be stale. Re-check before restarting.
		if self.healthy(before):
			ok, after, left = await self.wait_until_fixed(SETTLE_SECONDS)
			if ok:
				self._audit("cleared", "download clients test OK; Sonarr/Radarr re-checked")
				return

		# 2. NZBGet itself looks down.
		if nzbget_broken(after) and await self._restart("restart_download_client", {}, what, after):
			restarted.append(cfg.nzbget_container)
			ok, after, left = await self.wait_until_fixed()
			if ok:
				return self._fixed(issues, restarted, what)

		# 3. The apps still in trouble.
		kinds = self._apps_to_restart(issues, after, left)
		for kind in kinds:
			if await self._restart("restart_media_app", {"kind": kind}, what, after):
				restarted.append(cfg.sonarr_container if kind == "tv" else cfg.radarr_container)
		if any(c in restarted for c in (cfg.sonarr_container, cfg.radarr_container)):
			ok, after, left = await self.wait_until_fixed()
			if ok:
				return self._fixed(issues, restarted, what)

		# 4. Out of steps.
		still = (
			"; ".join(i["message"] for i in left)
			or "; ".join(
				(["download client tests still failing"] if nzbget_broken(after) else [])
				+ [f"{MEDIA_APP[k]} isn't answering" for k in KINDS if app_down(after, k)]
			)
			or "still broken"
		)
		lines = [f"Before: {what}"]
		if restarted:
			lines.append(
				f"Restarted {', '.join(restarted)}; after {cfg.fix_wait_seconds} s: {still}"
			)
		else:
			lines.append(f"Nothing could be restarted: {still}")
		lines += [f"Refused: {r}" for r in self._refused]
		lines.append(f"Probe: {_short(after)}")
		title = (
			f"Downloads still broken after restarting {', '.join(restarted)}"
			if restarted
			else "Downloads broken: restart not allowed"
		)
		await self.escalate(title, "\n".join(lines))

	def _fixed(self, issues: list[dict], restarted: list[str], what: str) -> None:
		self._audit("fixed", f"restarted {', '.join(restarted)}; downloads OK again ({what})")
		self.app.bus.publish("media_fixed", issues=issues)
		self.close_notices(["media:downloads"], f"fixed by restarting {', '.join(restarted)}")

	def recovered(self, issues: list[dict]) -> None:
		"""Issues the collector no longer sees: close their notices. The general
		"downloads broken" notice closes once no fixable issue is left at all."""
		keys = [f"media:{i['key']}" for i in issues]
		if not any(i.get("fixable") for i in self.app.store.get(MEDIA_ISSUES_KEY, [])):
			keys.append("media:downloads")
		self.close_notices(keys, "cleared: " + "; ".join(i["message"] for i in issues))

	def add_next_steps(self) -> None:
		"""Notices opened before escalations said what to do: add the step in place."""
		old_tail = "\nA restart won't fix this, so nothing was tried."
		for req in self.app.store.requests():
			text = (req.get("detail") or {}).get("text") or ""
			dedupe = req.get("dedupe") or ""
			if not dedupe.startswith("media:") or "What to do:" in text:
				continue
			todo = todo_for_key(dedupe.removeprefix("media:"))
			if not todo:
				continue
			body = text.removesuffix(old_tail)
			self.app.store.update_request_detail(
				req["id"],
				{
					**req["detail"],
					"text": f"{body}\n\nWhat to do: {todo}"
					"\n\nA restart won't fix this, so the watchdog didn't try one.",
				},
			)

	def close_notices(self, dedupes: list[str], why: str) -> None:
		for dedupe in dedupes:
			for rid in self.app.store.pending_request_ids(dedupe):
				self.app.store.resolve_request(rid, "resolved", WATCHDOG, why[:300])
				self.app.store.audit(
					actor=WATCHDOG,
					action="request_resolved",
					target=f"request:{rid}",
					decision="executed",
					result=why[:300],
				)
				self.app.bus.publish("request", id=rid)

	# ---------- telling the owner ----------

	def _audit(self, step: str, text: str) -> None:
		self.app.store.audit(
			actor=WATCHDOG,
			action=f"media_watch:{step}",
			target="downloads",
			decision="executed",
			trigger="media_unhealthy",
			result=text[:300],
		)

	async def escalate(
		self, title: str, detail: str, dedupe: str = "media:downloads", notice: bool = True
	) -> None:
		"""A notice (orb amber, no Approve: the watchdog already did every restart it
		could) plus an incident email, once per open notice. notice=False: email only."""
		self._audit("escalated", f"{title}: {detail}")
		footer = "It clears by itself once fixed."
		if notice:
			rid = self.app.store.add_request(
				"media", title, {"text": detail, "links": self._links(detail)}, None, dedupe=dedupe
			)
			if not rid:
				return  # already open: the owner has it, don't email again
			self.app.bus.publish("request", id=rid)
			footer = f"Notice #{rid} is open in the console; it closes by itself once fixed."
		res = await self.gateway.call(
			WATCHDOG,
			"email_report",
			{
				"title": title[:140],
				"body": f"{detail}\n\n{footer}",
				"kind": "incident",
				"links": ["console", *self._links(detail)],
			},
			reason="media watchdog escalation",
			trigger="media_unhealthy",
		)
		if res.status != "executed":
			log.warning("media watch: escalation email %s: %s", res.status, res.message)

	@staticmethod
	def _links(detail: str) -> list[str]:
		"""The apps an escalation is about; all three when it doesn't say."""
		text = detail.lower()
		named = [n for n in ("sonarr", "radarr", "nzbget", "prowlarr") if n in text]
		return named or ["sonarr", "radarr", "nzbget"]

	# ---------- loop ----------

	async def loop(self) -> None:
		q = self.app.bus.subscribe()
		# Login problems are email only now: close notices older versions opened for them.
		self.close_notices(
			[f"media:{k}:login" for k in ("nzbget", *KINDS)], "login problems are email only"
		)
		self.add_next_steps()
		try:
			while True:
				ev = await q.get()
				if ev.kind == "media_unhealthy":
					task = asyncio.create_task(self.handle(ev.data["issues"]))
					self._tasks.add(task)
					task.add_done_callback(self._tasks.discard)
				elif ev.kind == "media_recovered":
					try:
						self.recovered(ev.data["issues"])
					except Exception:  # noqa: BLE001 - never let this kill the loop
						log.exception("media watch: closing notices failed")
		finally:
			self.app.bus.unsubscribe(q)
