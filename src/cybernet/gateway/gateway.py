"""The action gateway.

Agents never hold write credentials. They name an action; the gateway checks
it against the allowlist, the kill switch, the mode for that action and the
daily budget, then either executes it with its own tokens, records it as a
proposal, or refuses it and (where useful) opens a request for the owner.

There is deliberately no delete, prune, volume or force-push action. Adding
one means adding code here, not prompting an agent.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import reportsections, reportstyle, spend
from ..collectors.demo import demo_heal, demo_merge
from ..collectors.gitea import GiteaClient, ci_state, is_renovate
from ..collectors.portainer import PortainerClient
from ..core import HUMAN_ACTORS, App
from ..integrations import links, mailfmt
from ..integrations.links import LinkName
from ..overnight import diagnose as overnight_checks
from ..overnight import report as overnight_report
from ..semver import analyze_diff, changed_paths, overall
from ..store import now

log = logging.getLogger(__name__)

KILL_KEY = "killswitch"
PR_REF_RE = re.compile(r"(?:[\w.-]+/)?[\w.-]+#\d+")
REDEPLOY_KEY = "pending_redeploys"
WATCH_KEY = "restart_watch"
FAILED_KEY = "failed_after_restart"
PANEL_KEY = "hud_panel"
AUDIO_KEY = "hud_audio"


class MergeParams(BaseModel):
	repo: str
	number: int = Field(gt=0)


class StackParams(BaseModel):
	stack: str = Field(min_length=1, max_length=80)


class NoteParams(BaseModel):
	title: str = Field(min_length=1, max_length=120)
	body: str = Field(min_length=1, max_length=20000)
	kind: str = "note"


class ReportParams(BaseModel):
	# No recipient field on purpose: reports only ever go to the report account itself.
	title: str = Field(min_length=1, max_length=140)
	body: str = Field(min_length=1, max_length=20000)
	kind: Literal["daily", "incident"] = "daily"
	# Places to link at the foot of the email, by name; URLs come from config.
	links: list[LinkName] = Field(default_factory=list, max_length=8)


class PanelParams(BaseModel):
	kind: str = Field(pattern="^(pr|stack|graph|log|text|clear)$")
	title: str = Field(default="", max_length=80)
	ref: str = Field(default="", max_length=200)
	body: str = Field(default="", max_length=4000)
	seconds: int = Field(default=45, ge=5, le=600)


class MediaParams(BaseModel):
	kind: str = Field(pattern="^(tv|movie)$")
	id: int = Field(gt=0, description="tvdb id for TV, tmdb id for movies")
	title: str = Field(default="", max_length=200)


class IndexerTestParams(BaseModel):
	"""Test every Prowlarr indexer; no parameters."""


class DownloadFixParams(BaseModel):
	"""Restart NZBGet; no parameters (the container is fixed in media.nzbget_*)."""

	model_config = ConfigDict(extra="forbid")


class AppRestartParams(BaseModel):
	"""Restart Sonarr (tv) or Radarr (movie); the containers are fixed in media.*."""

	model_config = ConfigDict(extra="forbid")
	kind: Literal["tv", "movie"]


class StopDownloadParams(BaseModel):
	"""Stop a download that keeps fetching the same NZB. The gateway re-reads the app's
	history and queue itself, so only a release that really repeats (or a download
	really stuck on an unavailable client) can be removed."""

	model_config = ConfigDict(extra="forbid")
	kind: Literal["tv", "movie"]
	title: str = Field(min_length=1, max_length=300)
	indexer: str = Field(default="", max_length=120)
	# repeat: grabbed again and again -> remove and blocklist (the app picks another).
	# stuck: waiting on an unavailable download client -> remove only.
	why: Literal["repeat", "stuck"]


class PauseIndexerParams(BaseModel):
	"""Switch off one Prowlarr indexer because the same NZB keeps being downloaded from
	it. The gateway re-reads Prowlarr's grab history itself before it does."""

	model_config = ConfigDict(extra="forbid")
	indexer_id: int = Field(ge=1)
	title: str = Field(min_length=1, max_length=300)


class RenovateRunParams(BaseModel):
	"""Start a Renovate run now; no parameters (the container is fixed in config)."""


class NewsAudioParams(BaseModel):
	# No URL field on purpose: the audio always comes from the configured podcast feed,
	# so text an agent read somewhere can't make the HUD play anything else.
	model_config = ConfigDict(extra="forbid")
	action: Literal["play", "stop"] = "play"


class RefillParams(BaseModel):
	# No amount on purpose: it always comes from agents.budget_refill_usd, so whoever
	# opened the request can't choose how much money it releases.
	model_config = ConfigDict(extra="forbid")


class MaintenanceDoneParams(BaseModel):
	# A configured task only (slug or spoken name, matched in maintenance.find).
	model_config = ConfigDict(extra="forbid")
	task: str = Field(min_length=1, max_length=120)


class RequestParams(BaseModel):
	title: str = Field(min_length=1, max_length=140)
	detail: str = Field(default="", max_length=4000)


# action -> (params model, config mode attribute or None for always-on)
ACTIONS: dict[str, tuple[type[BaseModel], str | None]] = {
	"merge_renovate_pr": (MergeParams, "merge_mode"),
	"restart_stack": (StackParams, "restart_mode"),
	"redeploy_stack": (StackParams, "redeploy_mode"),
	"write_inbox_note": (NoteParams, "note_mode"),
	"email_report": (ReportParams, "report_mode"),
	"show_panel": (PanelParams, None),
	"play_news": (NewsAudioParams, None),
	"request_owner": (RequestParams, None),
	"add_media": (MediaParams, "media_mode"),
	"test_indexers": (IndexerTestParams, "prowlarr_mode"),
	"run_renovate": (RenovateRunParams, "renovate_mode"),
	"restart_download_client": (DownloadFixParams, "download_fix_mode"),
	"restart_media_app": (AppRestartParams, "download_fix_mode"),
	"stop_repeat_download": (StopDownloadParams, "download_fix_mode"),
	"pause_indexer": (PauseIndexerParams, "download_fix_mode"),
	# The owner only (see _check): approving a 'budget reached' request runs this.
	"refill_budget": (RefillParams, None),
	# Records a chore as done (dates only, nothing in the homelab changes).
	"maintenance_done": (MaintenanceDoneParams, None),
}
# Code-driven repairs (the media watchdog). Not an LLM, so the Claude budget and the
# agents switch don't apply; the kill switch, modes, cooldowns and limits still do.
WATCHDOG = "watchdog"
MEDIA_APP = {"tv": "Sonarr", "movie": "Radarr"}
# Actions with no effect outside the HUD/request queue: allowed even when stood down.
HARMLESS = {"show_panel", "request_owner", "play_news"}
# stop_repeat_download denies with this when the release already left the queue.
NOT_QUEUED = "It isn't in the queue any more, so there is nothing to stop."
# pause_indexer denies with this when the indexer is already switched off.
ALREADY_PAUSED = "That indexer is already switched off in Prowlarr."


@dataclass
class GatewayResult:
	status: str  # executed | proposed | denied | failed
	message: str
	audit_id: int | None = None
	request_id: int | None = None
	data: dict[str, Any] = field(default_factory=dict)

	def as_dict(self) -> dict[str, Any]:
		return {
			"status": self.status,
			"message": self.message,
			"audit_id": self.audit_id,
			"request_id": self.request_id,
			**({"data": self.data} if self.data else {}),
		}


class RuleDenied(Exception):
	"""Raised by a rule check. `escalate` describes a request to open for the owner."""

	def __init__(self, message: str, escalate: dict | None = None):
		super().__init__(message)
		self.escalate = escalate


class Gateway:
	def __init__(self, app: App, notes=None, mailer=None):
		self.app = app
		# Obsidian writer, injected to keep this module free of git details.
		self.notes = notes
		# Graph client that emails reports (send_report / report_recipient), injected likewise.
		self.mailer = mailer
		self._lock = asyncio.Lock()

	# ---------- kill switch ----------

	def kill_state(self) -> dict:
		return self.app.store.get(KILL_KEY, {"tripped": False})

	def stand_down(self, by: str, source: str, reason: str = "") -> dict:
		state = {"tripped": True, "by": by, "source": source, "ts": now(), "reason": reason}
		self.app.store.put(KILL_KEY, state)
		self.app.store.audit(
			actor=by,
			action="stand_down",
			decision="executed",
			trigger=source,
			reason=reason or "stand down",
			result="agents read-only",
		)
		self.app.bus.publish("killswitch", tripped=True)
		return state

	def rearm(self, by: str) -> dict:
		state = {"tripped": False, "by": by, "ts": now()}
		self.app.store.put(KILL_KEY, state)
		self.app.store.audit(actor=by, action="rearm", decision="executed", result="agents armed")
		self.app.bus.publish("killswitch", tripped=False)
		return state

	# ---------- entry points ----------

	async def call(
		self,
		actor: str,
		action: str,
		params: dict[str, Any],
		reason: str = "",
		trigger: str = "",
		origin: str = "",
	) -> GatewayResult:
		"""Called by agents (through tools) and by the UI for human-approved actions."""
		if action not in ACTIONS:
			self.app.store.audit(
				actor=actor,
				action=action,
				decision="denied",
				trigger=trigger,
				reason=reason,
				result="unknown action",
			)
			return GatewayResult("denied", f"'{action}' is not an action the gateway offers.")
		model, mode_attr = ACTIONS[action]
		try:
			p = model.model_validate(params)
		except ValidationError as exc:
			return GatewayResult("denied", f"invalid parameters: {exc.errors()[0]['msg']}")
		target = self._target(action, p)

		human = actor in HUMAN_ACTORS
		if not human and action not in HARMLESS:
			blocked = self._blocked(actor)
			if blocked:
				aid = self.app.store.audit(
					actor=actor,
					action=action,
					target=target,
					trigger=trigger,
					reason=reason,
					decision="denied",
					result=blocked,
				)
				return GatewayResult("denied", blocked, aid)

		async with self._lock:
			try:
				context = await self._check(action, p, human)
			except RuleDenied as exc:
				rid = None
				if exc.escalate and not human:
					rid = self.app.store.add_request(**exc.escalate)
					if rid:
						self.app.bus.publish("request", id=rid)
				aid = self.app.store.audit(
					actor=actor,
					action=action,
					target=target,
					trigger=trigger,
					reason=reason,
					decision="denied",
					result=str(exc),
					detail={"request_id": rid},
				)
				self.app.bus.publish("action", action=action, decision="denied")
				msg = str(exc) + (" A request has been opened for the owner." if rid else "")
				return GatewayResult("denied", msg, aid, rid)

			mode = getattr(self.app.config.gateway, mode_attr) if mode_attr else "execute"
			if human and mode == "propose":
				mode = "execute"  # The owner approving a request is the execution
			if mode == "off":
				aid = self.app.store.audit(
					actor=actor,
					action=action,
					target=target,
					trigger=trigger,
					reason=reason,
					decision="denied",
					result="action is switched off",
				)
				return GatewayResult(
					"denied", f"{action} is switched off in the gateway settings.", aid
				)
			if mode == "propose":
				aid = self.app.store.audit(
					actor=actor,
					action=action,
					target=target,
					trigger=trigger,
					reason=reason,
					decision="proposed",
					result="would execute",
					detail=params,
				)
				self.app.bus.publish("action", action=action, decision="proposed")
				return GatewayResult(
					"proposed",
					f"Proposed only: {action} is in propose mode. Logged for review.",
					aid,
				)

			try:
				# Which HUD/conversation asked (set by the toolkit, never by the model),
				# so HUD-side effects like the newscast land only on that device.
				context["origin"] = origin
				data = await self._execute(action, p, context, actor)
			except Exception as exc:  # noqa: BLE001 - report every execution failure to the agent and the log
				log.exception("gateway %s failed", action)
				aid = self.app.store.audit(
					actor=actor,
					action=action,
					target=target,
					trigger=trigger,
					reason=reason,
					decision="failed",
					result=f"{type(exc).__name__}: {exc}"[:300],
				)
				self.app.bus.publish("action", action=action, decision="failed")
				return GatewayResult("failed", f"{action} failed: {exc}", aid)

			aid = self.app.store.audit(
				actor=actor,
				action=action,
				target=target,
				trigger=trigger,
				reason=reason,
				decision="executed",
				result=data.get("result", "ok"),
				detail=data or None,
			)
			self.app.bus.publish("action", action=action, decision="executed", target=target)
			return GatewayResult("executed", data.get("result", "done"), aid, data=data)

	async def approve_request(self, rid: int, by: str) -> GatewayResult:
		req = next(
			(r for r in self.app.store.requests(status=None, limit=500) if r["id"] == rid), None
		)
		if not req or req["status"] != "pending":
			return GatewayResult("denied", "request not found or already resolved")
		act = req.get("action")
		if not act:
			self.app.store.resolve_request(rid, "approved", by, "acknowledged")
			self.app.bus.publish("request", id=rid)
			return GatewayResult("executed", "acknowledged")
		res = await self.call(
			by,
			act["action"],
			act["params"],
			reason=f"approved request #{rid}",
			trigger=f"request:{rid}",
		)
		self.app.store.resolve_request(
			rid, "approved" if res.status == "executed" else "failed", by, res.message
		)
		self.app.bus.publish("request", id=rid)
		return res

	def deny_request(self, rid: int, by: str) -> None:
		req = next((r for r in self.app.store.requests("pending") if r["id"] == rid), None)
		if req and req["kind"] == "budget":
			# The owner said no: agents stay read-only till midnight, but the HUD stops nagging.
			self.app.store.put(spend.ALERT_KEY, None)
		if req and req["kind"] == "maintenance" and (req.get("detail") or {}).get("task"):
			# Skip: restart the clock without doing it (mark resolves the request too).
			from .. import maintenance

			maintenance.mark(self.app, req["detail"]["task"], by, how="skipped")
			self.app.bus.publish("request", id=rid)
			return
		self.app.store.resolve_request(rid, "denied", by)
		self.app.store.audit(
			actor=by, action="deny_request", target=f"request:{rid}", decision="executed"
		)
		self.app.bus.publish("request", id=rid)

	# ---------- helpers ----------

	def _blocked(self, actor: str = "") -> str | None:
		if self.kill_state().get("tripped"):
			return "Stood down: agents are read-only until the owner re-arms."
		if actor == WATCHDOG:
			return None
		if not self.app.config.agents.enabled:
			return "Agents are disabled in settings."
		if spend.budget_exhausted(self.app):
			return (
				"Daily Claude budget reached: agents are read-only until midnight or until "
				"the owner approves a refill."
			)
		return None

	@staticmethod
	def _target(action: str, p: BaseModel) -> str:
		if isinstance(p, MergeParams):
			return f"{p.repo}#{p.number}"
		if isinstance(p, StackParams):
			return p.stack
		if isinstance(p, NoteParams | RequestParams):
			return p.title
		if isinstance(p, PanelParams):
			return p.kind
		if isinstance(p, NewsAudioParams):
			return f"news:{p.action}"
		if isinstance(p, MediaParams):
			return f"{p.kind}:{p.title or p.id}"
		if isinstance(p, IndexerTestParams):
			return "Prowlarr indexers"
		if isinstance(p, RenovateRunParams):
			return "renovate"
		if isinstance(p, RefillParams):
			return "claude budget"
		if isinstance(p, DownloadFixParams):
			return "nzbget"
		if isinstance(p, AppRestartParams):
			return MEDIA_APP[p.kind]
		if isinstance(p, PauseIndexerParams):
			return f"Prowlarr indexer #{p.indexer_id}"
		if isinstance(p, StopDownloadParams):
			return f"{MEDIA_APP[p.kind]}: {p.title}"[:200]
		return action

	def _stack(self, name: str) -> dict:
		data = (self.app.store.source("portainer") or {}).get("data") or {}
		stacks = data.get("stacks", [])
		for s in stacks:
			if s["name"] == name or s["stack"] == name:
				return s
		# Portainer hides what the token's user can't access, so a missing stack is
		# usually a role problem, not a typo. Say so, with what the token does see.
		seen = ", ".join(s["name"] for s in stacks[:8]) or "none"
		more = f" and {len(stacks) - 8} more" if len(stacks) > 8 else ""
		raise RuleDenied(
			f"Unknown stack '{name}'. Portainer shows the read token {len(stacks)} "
			f"stack(s): {seen}{more}. If '{name}' exists, the token's user can't see it: "
			"give that user the Helpdesk role on each environment (Read-only user sees "
			"only resources assigned to it)."
		)

	def _portainer(self) -> PortainerClient:
		cfg = self.app.config.portainer
		token = self.app.secret("portainer_write_token")
		if not token:
			raise RuntimeError("portainer_write_token is not set")
		return PortainerClient(cfg.url, token, cfg.verify_tls)

	# ---------- rules ----------

	async def _check(self, action: str, p: BaseModel, human: bool) -> dict:
		if action == "maintenance_done":
			from .. import maintenance

			assert isinstance(p, MaintenanceDoneParams)
			task = maintenance.find(self.app, p.task)
			if task is None:
				names = ", ".join(t.name for t in maintenance.tasks(self.app))
				raise RuleDenied(f"No maintenance task matches '{p.task}'. Tasks: {names}.")
			return {"task": task}
		if action == "merge_renovate_pr":
			return await self._check_merge(p, human)  # type: ignore[arg-type]
		if action == "restart_stack":
			return self._check_restart(p, human)  # type: ignore[arg-type]
		if action == "redeploy_stack":
			return self._check_redeploy(p)  # type: ignore[arg-type]
		if action == "add_media":
			return await self._check_media(p, human)  # type: ignore[arg-type]
		if action == "test_indexers":
			return self._check_indexer_test(human)
		if action == "run_renovate":
			return self._check_renovate_run(human)
		if action == "restart_download_client":
			return self._check_download_fix(human)
		if action == "restart_media_app":
			return self._check_app_restart(p, human)  # type: ignore[arg-type]
		if action == "stop_repeat_download":
			return await self._check_stop_download(p, human)  # type: ignore[arg-type]
		if action == "pause_indexer":
			return await self._check_pause_indexer(p, human)  # type: ignore[arg-type]
		if action == "email_report":
			return self._check_report(p, human)  # type: ignore[arg-type]
		if action == "refill_budget" and not human:
			# Money: never an agent's or watchdog's call. Auto-refill is BudgetGuard's own path.
			raise RuleDenied("Only the owner can refill the Claude budget.")
		if (
			action == "write_inbox_note"
			and not self.app.config.obsidian.enabled
			and not self.app.demo
		):
			raise RuleDenied("The Obsidian integration is not enabled.")
		return {}

	async def _check_merge(self, p: MergeParams, human: bool) -> dict:
		cfg, gw = self.app.config.gitea, self.app.config.gateway
		if p.repo not in cfg.repos:
			raise RuleDenied(f"{p.repo} is not a watched repository.")
		pr = await self._live_pr(p)
		target = f"{p.repo}#{p.number}"
		escalate = {
			"kind": "merge",
			"title": f"Review {target}: {pr['title'][:90]}",
			"detail": {
				"repo": p.repo,
				"number": p.number,
				"bump": pr["bump"],
				"url": pr.get("url"),
				"changes": pr.get("changes", [])[:10],
			},
			"action": {
				"action": "merge_renovate_pr",
				"params": {"repo": p.repo, "number": p.number},
			},
			"dedupe": f"merge:{target}",
		}
		if not is_renovate(pr["author"], pr.get("head_ref"), cfg):
			raise RuleDenied(
				f"{target} is not a Renovate PR (author {pr['author']}, branch {pr.get('head_ref')}); "
				f"needs author {cfg.renovate_author} and a {cfg.renovate_branch_prefix} branch."
			)
		if not human:
			haystack = " ".join(
				[pr.get("title", "")] + [c.get("line", "") for c in pr.get("changes", [])]
			).lower()
			pinned = [n for n in gw.never_auto_merge if n.strip() and n.strip().lower() in haystack]
			if pinned:
				raise RuleDenied(
					f"{target} touches {', '.join(pinned)}, which is on the never-auto-merge list.",
					escalate,
				)
			ok_bumps = {"patch", "minor"} | ({"digest"} if gw.allow_digest_updates else set())
			if pr["bump"] not in ok_bumps:
				raise RuleDenied(
					f"{target} is a {pr['bump']} change; only {sorted(ok_bumps)} merge automatically.",
					escalate,
				)
			if pr["ci"] != "success" and not (cfg.allow_merge_without_ci and pr["ci"] == "none"):
				raise RuleDenied(f"{target} CI is {pr['ci']}, not green.")
			done = self.app.store.count_executed(
				"merge_renovate_pr", spend.start_of_day_ts(self.app)
			)
			if done >= gw.merge_daily_limit:
				raise RuleDenied(
					f"Daily merge limit reached ({done}/{gw.merge_daily_limit}).", escalate
				)
		elif pr["ci"] == "failure":
			raise RuleDenied(f"{target} CI is failing; fix CI before merging.")
		return pr

	async def _live_pr(self, p: MergeParams) -> dict:
		"""Re-read the PR at decision time, never trusting an agent's or a cache's view of it."""
		if self.app.demo:
			data = (self.app.store.source("gitea") or {}).get("data") or {}
			for pr in data.get("prs", []):
				if pr["repo"] == p.repo and pr["number"] == p.number:
					return pr
			raise RuleDenied(f"{p.repo}#{p.number} is not an open PR.")
		cfg = self.app.config.gitea
		client = GiteaClient(cfg.url, self.app.secret("gitea_read_token"))
		try:
			raw = await client.pull(p.repo, p.number)
			if raw.get("state") != "open":
				raise RuleDenied(f"{p.repo}#{p.number} is not open.")
			sha = raw["head"]["sha"]
			diff = await client.diff(p.repo, p.number)
			changes = analyze_diff(diff, self.app.config.gateway.treat_zero_minor_as_major)
			status = await client.status(p.repo, sha)
		finally:
			await client.close()
		return {
			"repo": p.repo,
			"number": p.number,
			"title": raw.get("title", ""),
			"author": (raw.get("user") or {}).get("login"),
			"head_ref": (raw.get("head") or {}).get("ref"),
			"head_sha": sha,
			"url": raw.get("html_url"),
			"bump": overall(changes),
			"paths": changed_paths(diff),
			"ci": ci_state(status, cfg.required_checks),
			"changes": [
				{"old": c.old, "new": c.new, "bump": c.bump, "line": c.line_after.strip()[:160]}
				for c in changes[:20]
			],
		}

	async def _check_media(self, p: MediaParams, human: bool) -> dict:
		cfg = self.app.config.media
		if not cfg.enabled:
			raise RuleDenied("The Sonarr/Radarr integration is switched off.")
		if not human:
			done = self.app.store.count_executed("add_media", spend.start_of_day_ts(self.app))
			if done >= cfg.add_daily_limit:
				raise RuleDenied(f"Daily add limit reached ({done}/{cfg.add_daily_limit}).")
		if self.app.demo:
			return {"record": {"title": p.title or f"#{p.id}", "year": None}}
		from ..collectors.media import client_for

		client = client_for(self.app, p.kind)
		try:
			record = await client.find(p.id)
		finally:
			await client.close()
		if not record:
			raise RuleDenied(
				f"No {'show' if p.kind == 'tv' else 'movie'} with id {p.id} was found."
			)
		if record.get("id"):
			raise RuleDenied(
				f"{record.get('title')} ({record.get('year')}) is already in the library."
			)
		return {"record": record}

	async def _check_stop_download(self, p: StopDownloadParams, human: bool) -> dict:
		from ..collectors import media

		cfg = self.app.config.media
		if not cfg.enabled:
			raise RuleDenied("The Sonarr/Radarr integration is switched off.")
		if not human:
			done = self.app.store.count_executed(
				"stop_repeat_download", spend.start_of_day_ts(self.app)
			)
			if done >= cfg.stop_daily_limit:
				raise RuleDenied(
					f"Daily limit for stopping downloads reached ({done}/{cfg.stop_daily_limit})."
				)
		if self.app.demo:
			return {"item": {"id": 0, "title": p.title}, "blocklist": p.why == "repeat"}
		client = media.client_for(self.app, p.kind)
		try:
			queue = await client.queue_items()
			item = media.queued_release(queue, p.indexer, p.title)
			if item is None:
				raise RuleDenied(NOT_QUEUED)
			if p.why == "repeat":
				since = now() - cfg.repeat_grab_hours * 3600
				key = media.release_key(p.indexer, p.title)
				n = sum(
					1
					for g in await client.grabs(since)
					if media.release_key(g["indexer"], g["title"]) == key
				)
				if n < cfg.repeat_grab_limit and not human:
					raise RuleDenied(
						f"{MEDIA_APP[p.kind]} grabbed it {n} time(s) in the last "
						f"{cfg.repeat_grab_hours} h, under the limit of {cfg.repeat_grab_limit}."
					)
			else:
				waited = now() - (item["added"] or now())
				if item["state"] not in media.CLIENT_DOWN_STATES:
					raise RuleDenied("It isn't waiting on an unavailable download client.")
				if not human and (
					not cfg.stuck_pending_minutes or waited < cfg.stuck_pending_minutes * 60
				):
					raise RuleDenied(f"It has only waited {int(waited // 60)} minutes.")
		finally:
			await client.close()
		return {"item": item, "blocklist": p.why == "repeat"}

	async def _check_pause_indexer(self, p: PauseIndexerParams, human: bool) -> dict:
		from ..collectors import prowlarr
		from ..collectors.media import release_key

		cfg = self.app.config.media
		if not self.app.config.prowlarr.enabled:
			raise RuleDenied("The Prowlarr integration is switched off.")
		if not human:
			done = self.app.store.count_executed("pause_indexer", spend.start_of_day_ts(self.app))
			if done >= cfg.stop_daily_limit:
				raise RuleDenied(
					f"Daily limit for pausing indexers reached ({done}/{cfg.stop_daily_limit})."
				)
		if self.app.demo:
			return {"indexer": {"id": p.indexer_id, "name": f"#{p.indexer_id}"}}
		client = prowlarr.client_for(self.app)
		try:
			ix = await client.indexer(p.indexer_id)
			if not ix.get("enable"):
				raise RuleDenied(ALREADY_PAUSED)
			if not human:
				since = now() - cfg.repeat_grab_hours * 3600
				key = release_key("", p.title)
				n = sum(
					1
					for g in await client.grabs(since)
					if g["indexer_id"] == p.indexer_id and release_key("", g["title"]) == key
				)
				if n < cfg.repeat_grab_limit:
					raise RuleDenied(
						f"Prowlarr handed out that NZB {n} time(s) in the last "
						f"{cfg.repeat_grab_hours} h, under the limit of {cfg.repeat_grab_limit}."
					)
		finally:
			await client.close()
		return {"indexer": {"id": p.indexer_id, "name": ix.get("name") or f"#{p.indexer_id}"}}

	def _check_report(self, p: ReportParams, human: bool) -> dict:
		if self.app.demo and not self.app.config.graph.enabled:
			return {}  # demo: _do_report keeps it locally
		if not self.app.config.graph.enabled:
			raise RuleDenied("The Microsoft Graph integration is not enabled.")
		if self.mailer is None:
			raise RuleDenied("No mailer is wired into the gateway.")
		if not human:
			limit = self.app.config.gateway.report_daily_limit
			done = self.app.store.count_executed("email_report", spend.start_of_day_ts(self.app))
			if done >= limit:
				# The report rides along in the request, so the owner can still read it.
				raise RuleDenied(
					f"Daily report limit reached ({done}/{limit}).",
					{
						"kind": "report",
						"title": f"Report not emailed (limit {limit}/day): {p.title[:90]}",
						"detail": {"kind": p.kind, "title": p.title, "body": p.body[:4000]},
						"dedupe": f"report:{p.kind}:{p.title[:90]}",
					},
				)
		try:
			to = self.mailer.report_recipient()
		except RuntimeError as exc:
			raise RuleDenied(str(exc)) from exc
		return {"to": to}

	def _check_indexer_test(self, human: bool) -> dict:
		cfg = self.app.config.prowlarr
		if not cfg.enabled:
			raise RuleDenied("The Prowlarr integration is switched off.")
		if not human:
			done = self.app.store.count_executed("test_indexers", spend.start_of_day_ts(self.app))
			if done >= cfg.test_daily_limit:
				raise RuleDenied(
					f"Daily indexer test limit reached ({done}/{cfg.test_daily_limit})."
				)
		if not self.app.demo and not self.app.secret("prowlarr_api_key"):
			raise RuleDenied("The Prowlarr API key is not set.")
		return {}

	def _check_renovate_run(self, human: bool) -> dict:
		"""Find the Renovate job container and apply the agent limits.

		The running check here uses the snapshot; Docker's 304 on start is the live
		backstop, so two runs can never overlap even if the snapshot is stale."""
		gw = self.app.config.gateway
		s = self._stack(gw.renovate_stack)
		c = next((c for c in s["containers"] if c["name"] == gw.renovate_container), None)
		if c is None:
			raise RuleDenied(f"No '{gw.renovate_container}' container in the {s['name']} stack.")
		if c["health"] in ("up", "starting", "unhealthy", "restarting"):
			raise RuleDenied("Renovate is already running; its PRs will show up when it finishes.")
		if not human:
			since = spend.start_of_day_ts(self.app)
			done = self.app.store.count_executed("run_renovate", since)
			if done >= gw.renovate_daily_limit:
				raise RuleDenied(
					f"Daily Renovate run limit reached ({done}/{gw.renovate_daily_limit})."
				)
			if self.app.store.count_executed(
				"run_renovate", now() - gw.renovate_cooldown_minutes * 60
			):
				raise RuleDenied(
					f"Renovate ran in the last {gw.renovate_cooldown_minutes} minutes; let it finish first."
				)
		return {"stack": s, "container": c}

	def _check_download_fix(self, human: bool) -> dict:
		cfg = self.app.config.media
		if not cfg.nzbget_enabled:
			raise RuleDenied("NZBGet monitoring is switched off.")
		return self._check_media_container(
			"restart_download_client", "NZBGet", cfg.nzbget_stack, cfg.nzbget_container, human
		)

	def _check_app_restart(self, p: AppRestartParams, human: bool) -> dict:
		cfg = self.app.config.media
		if not cfg.enabled:
			raise RuleDenied("Sonarr/Radarr monitoring is switched off.")
		container = cfg.sonarr_container if p.kind == "tv" else cfg.radarr_container
		return self._check_media_container(
			"restart_media_app", MEDIA_APP[p.kind], cfg.arr_stack, container, human
		)

	def _check_media_container(
		self, action: str, label: str, stack: str, container: str, human: bool
	) -> dict:
		"""Only the one configured container, at most once per cooldown and N a day each.

		Unlike restart_stack this doesn't need Docker to call the container unhealthy:
		NZBGet or Sonarr can be "up" and still stuck."""
		cfg = self.app.config.media
		s = self._stack(stack)
		c = next((c for c in s["containers"] if c["name"] == container), None)
		if c is None:
			raise RuleDenied(
				f"No '{container}' container in the {s['name']} stack "
				f"(it has {', '.join(x['name'] for x in s['containers']) or 'none'})."
			)
		if not human:  # The owner asking for it is deliberate: no cooldown
			target = None if action == "restart_download_client" else label
			since = now() - cfg.fix_cooldown_minutes * 60
			if self.app.store.count_executed(action, since, target):
				raise RuleDenied(
					f"{label} was already restarted in the last {cfg.fix_cooldown_minutes} minutes."
				)
			done = self.app.store.count_executed(action, spend.start_of_day_ts(self.app), target)
			if done >= cfg.fix_daily_limit:
				raise RuleDenied(
					f"Daily {label} restart limit reached ({done}/{cfg.fix_daily_limit})."
				)
		return {"stack": s, "container": c}

	def _check_restart(self, p: StackParams, human: bool) -> dict:
		gw = self.app.config.gateway
		s = self._stack(p.stack)
		name = s["name"]
		if s["stack"] in gw.excluded_stacks or name in gw.excluded_stacks:
			raise RuleDenied(
				f"{name} is excluded from automatic restarts.",
				{
					"kind": "stack",
					"title": f"{name} is {s['state']} and excluded from auto-restart",
					"detail": {"stack": name, "state": s["state"]},
					"action": None,
					"dedupe": f"excluded:{name}",
				},
			)
		bad = [c for c in s["containers"] if c["health"] in ("unhealthy", "down", "restarting")]
		if not bad:
			raise RuleDenied(f"{name} has no unhealthy containers (state {s['state']}).")
		if human:
			return {"stack": s, "containers": bad}
		if s.get("unhealthy_streak", 0) < gw.unhealthy_checks:
			raise RuleDenied(
				f"{name} has been unhealthy for {s.get('unhealthy_streak', 0)} checks; "
				f"the rule needs {gw.unhealthy_checks}."
			)
		young = [
			c["name"]
			for c in bad
			if c.get("age_seconds") is not None and c["age_seconds"] < gw.startup_grace_seconds
		]
		if young:
			raise RuleDenied(
				f"{', '.join(young)} started under {gw.startup_grace_seconds}s ago; still in startup grace."
			)
		if self._recently_deployed(s):
			raise RuleDenied(
				f"{name} was deployed within the last {gw.deploy_window_seconds}s; not restarting mid-deploy."
			)
		since = now() - gw.restart_cooldown_minutes * 60
		if self.app.store.count_executed("restart_stack", since, target=name):
			raise RuleDenied(
				f"{name} was already restarted in the last {gw.restart_cooldown_minutes} minutes.",
				{
					"kind": "stack",
					"title": f"{name} still failing after restart",
					"detail": {
						"stack": name,
						"state": s["state"],
						"containers": [c["name"] for c in bad],
					},
					"action": {"action": "restart_stack", "params": {"stack": name}},
					"dedupe": f"restart:{name}",
				},
			)
		return {"stack": s, "containers": bad}

	def _recently_deployed(self, s: dict) -> bool:
		window = self.app.config.gateway.deploy_window_seconds
		updated = s.get("updated")
		if isinstance(updated, int | float) and updated > 0 and now() - updated < window:
			return True
		recent = self.app.store.audit_rows(limit=20, action="redeploy_stack", since=now() - window)
		return any(r["target"] == s["name"] and r["decision"] == "executed" for r in recent)

	def _check_redeploy(self, p: StackParams) -> dict:
		gw = self.app.config.gateway
		if gw.redeploy_owner != "gateway":
			raise RuleDenied(
				"Portainer GitOps owns redeploys after a merge; the gateway does not redeploy."
			)
		s = self._stack(p.stack)
		pending = self.app.store.get(REDEPLOY_KEY, [])
		match = next((r for r in pending if r["stack"] in (s["name"], s["stack"])), None)
		if not match:
			raise RuleDenied(f"No merge to {s['name']}'s repo path is waiting for a redeploy.")
		if not s.get("stack_id"):
			raise RuleDenied(f"{s['name']} is not a Portainer git stack.")
		return {"stack": s, "pending": match}

	# ---------- execution ----------

	async def _execute(self, action: str, p: BaseModel, ctx: dict, actor: str) -> dict:
		if action == "merge_renovate_pr":
			return await self._do_merge(p, ctx)  # type: ignore[arg-type]
		if action == "restart_stack":
			return await self._do_restart(ctx)
		if action == "redeploy_stack":
			return await self._do_redeploy(ctx)
		if action == "write_inbox_note":
			return await self._do_note(p, actor)  # type: ignore[arg-type]
		if action == "email_report":
			return await self._do_report(p)  # type: ignore[arg-type]
		if action == "refill_budget":
			usd = self.app.config.agents.budget_refill_usd
			cap = spend.add_refill(self.app, usd, by=actor)
			self.app.store.put(spend.ALERT_KEY, None)  # handled: clear the HUD alert
			return {"result": f"added ${usd:.2f}; today's cap is now ${cap:.2f}"}
		if action == "maintenance_done":
			from .. import maintenance

			task = ctx["task"]
			maintenance.mark(self.app, task.slug, actor)
			return {"result": f"{task.name} marked done"}
		if action == "show_panel":
			return self._do_panel(p)  # type: ignore[arg-type]
		if action == "play_news":
			return await self._do_news_audio(p, ctx.get("origin", ""))  # type: ignore[arg-type]
		if action == "add_media":
			return await self._do_media(p, ctx)  # type: ignore[arg-type]
		if action == "test_indexers":
			return await self._do_indexer_test()
		if action == "run_renovate":
			return await self._do_renovate_run(ctx)
		if action in ("restart_download_client", "restart_media_app"):
			return await self._do_download_fix(ctx)
		if action == "stop_repeat_download":
			return await self._do_stop_download(p, ctx)  # type: ignore[arg-type]
		if action == "pause_indexer":
			return await self._do_pause_indexer(ctx)
		if action == "request_owner":
			assert isinstance(p, RequestParams)
			# One open request per PR or stack, however the agent words the title.
			refs = sorted(set(PR_REF_RE.findall(p.title + " " + p.detail)))
			dedupe = f"agent-ref:{','.join(refs)}" if refs else f"agent:{p.title}"
			if refs and any(
				set(PR_REF_RE.findall(r["title"])) & set(refs) for r in self.app.store.requests()
			):
				return {"result": "a request about this is already open"}
			# A request about one watched PR can carry the merge, so Approve does the merge in one click.
			action = None
			prs = [r for r in refs if "/" in r and r.split("#")[0] in self.app.config.gitea.repos]
			if len(prs) == 1:
				repo, number = prs[0].split("#")
				action = {
					"action": "merge_renovate_pr",
					"params": {"repo": repo, "number": int(number)},
				}
			rid = self.app.store.add_request(
				"agent", p.title, {"text": p.detail, "from": actor}, action=action, dedupe=dedupe
			)
			self.app.bus.publish("request", id=rid)
			return {
				"result": f"request #{rid} opened"
				if rid
				else "an identical request is already open"
			}
		raise RuntimeError(f"no executor for {action}")

	async def _do_merge(self, p: MergeParams, pr: dict) -> dict:
		if self.app.demo:
			demo_merge(self.app, p.number)
		else:
			token = self.app.secret("gitea_write_token")
			if not token:
				raise RuntimeError("gitea_write_token is not set")
			client = GiteaClient(self.app.config.gitea.url, token)
			try:
				await client.merge(p.repo, p.number, pr["head_sha"])
			finally:
				await client.close()
		stacks = sorted(
			{
				stack
				for path in pr.get("paths", [])
				for prefix, stack in self.app.config.gateway.stack_paths.items()
				if path.startswith(prefix)
			}
		)
		pending = self.app.store.get(REDEPLOY_KEY, [])
		for stack in stacks:
			pending.append({"stack": stack, "repo": p.repo, "number": p.number, "ts": now()})
		self.app.store.put(REDEPLOY_KEY, pending[-50:])
		self.app.bus.publish("merged", repo=p.repo, number=p.number, stacks=stacks)
		return {
			"result": f"merged {p.repo}#{p.number}" + (" (simulated)" if self.app.demo else ""),
			"stacks": stacks,
			"bump": pr.get("bump"),
		}

	async def _do_restart(self, ctx: dict) -> dict:
		s, containers = ctx["stack"], ctx["containers"]
		if self.app.demo:
			demo_heal(self.app, s["name"])
		else:
			client = self._portainer()
			try:
				for c in containers:
					await client.restart_container(s["endpoint_id"], c["id"])
			finally:
				await client.close()
		watch = self.app.store.get(WATCH_KEY, {})
		watch[s["name"]] = now()
		self.app.store.put(WATCH_KEY, watch)
		names = ", ".join(c["name"] for c in containers)
		return {
			"result": f"restarted {names}" + (" (simulated)" if self.app.demo else ""),
			"containers": [c["name"] for c in containers],
		}

	async def _do_redeploy(self, ctx: dict) -> dict:
		s, match = ctx["stack"], ctx["pending"]
		if not self.app.demo:
			client = self._portainer()
			try:
				await client.redeploy_git_stack(s["stack_id"], s["endpoint_id"], s.get("git_ref"))
			finally:
				await client.close()
		pending = [r for r in self.app.store.get(REDEPLOY_KEY, []) if r is not match and r != match]
		self.app.store.put(REDEPLOY_KEY, pending)
		return {"result": f"redeployed {s['name']} after {match['repo']}#{match['number']}"}

	async def _do_download_fix(self, ctx: dict) -> dict:
		s, c = ctx["stack"], ctx["container"]
		if self.app.demo:
			return {"result": f"restarted {c['name']} (simulated)", "container": c["name"]}
		client = self._portainer()
		try:
			await client.restart_container(s["endpoint_id"], c["id"])
		finally:
			await client.close()
		return {"result": f"restarted {c['name']} on {s['name']}", "container": c["name"]}

	async def _do_stop_download(self, p: StopDownloadParams, ctx: dict) -> dict:
		item, blocklist = ctx["item"], ctx["blocklist"]
		app = MEDIA_APP[p.kind]
		done = f"removed {item['title']} from {app}'s queue" + (
			" and blocklisted it" if blocklist else ""
		)
		if self.app.demo:
			return {"result": done + " (simulated)"}
		from ..collectors.media import client_for

		client = client_for(self.app, p.kind)
		try:
			await client.remove_queued(item["id"], blocklist)
		finally:
			await client.close()
		return {"result": done, "queue_id": item["id"], "blocklist": blocklist}

	async def _do_pause_indexer(self, ctx: dict) -> dict:
		ix = ctx["indexer"]
		done = f"switched off {ix['name']} in Prowlarr"
		if self.app.demo:
			return {"result": done + " (simulated)"}
		from ..collectors.prowlarr import client_for

		client = client_for(self.app)
		try:
			await client.set_indexer_enabled(ix["id"], False)
		finally:
			await client.close()
		return {"result": done, "indexer": ix["name"]}

	async def _do_renovate_run(self, ctx: dict) -> dict:
		s, c = ctx["stack"], ctx["container"]
		if self.app.demo:
			return {"result": "started Renovate (simulated)"}
		client = self._portainer()
		try:
			started = await client.start_container(s["endpoint_id"], c["id"])
		finally:
			await client.close()
		if not started:
			# Raising keeps it out of the 'executed' count, so it doesn't eat the daily limit.
			raise RuntimeError("Renovate is already running")
		return {
			"result": "started Renovate; new PRs and automerges land in a few minutes",
			"container": c["name"],
		}

	async def _do_note(self, p: NoteParams, actor: str) -> dict:
		if self.notes is None or (self.app.demo and not self.app.config.obsidian.enabled):
			notes = self.app.store.get("demo_notes", [])
			notes.append({"title": p.title, "body": p.body[:2000], "ts": now()})
			self.app.store.put("demo_notes", notes[-20:])
			return {"result": f"note '{p.title}' saved (demo, not pushed)"}
		path = await self.notes.write_note(p.title, p.body, p.kind, actor)
		return {"result": f"wrote {path}", "path": path}

	async def _do_report(self, p: ReportParams) -> dict:
		if self.mailer is None or (self.app.demo and not self.app.config.graph.enabled):
			reports = self.app.store.get("demo_reports", [])
			reports.append({"title": p.title, "kind": p.kind, "body": p.body[:2000], "ts": now()})
			self.app.store.put("demo_reports", reports[-20:])
			return {"result": f"report '{p.title}' kept (demo, not emailed)"}
		subject = self._report_subject(p)
		body = mailfmt.render(p.body, p.title)
		footer = mailfmt.links(links.resolve(self.app, p.links))  # last, after any sections
		if p.kind == "daily":
			# Overnight cameras: built here from our own data, never from the agent's text.
			# Thumbnailing is CPU work (Pillow), so it runs off the event loop.
			section, attachments = await asyncio.to_thread(overnight_report.build, self.app)
			if attachments:
				cams = f"with {len(attachments)} camera photo(s)"
			else:
				# No photos: prove whether that's a quiet night or a broken pipeline.
				checks = await overnight_checks.run_checks(self.app)
				section += overnight_checks.render(checks)
				cams = "with no camera photos; " + overnight_checks.summary(checks)
			# Scribe's summary always leads; right under it the weather bullet (no heading),
			# then appointments, then what needs the owner. Spend goes after the cameras. All built
			# from the store, with links from config (no agent URLs).
			# Headlines and My teams follow Needs your action, each only when its toggle is on.
			news_html, sports_html = await asyncio.gather(
				reportsections.news_section(self.app), reportsections.sports_section(self.app)
			)
			top = (
				reportsections.weather_section(self.app)
				+ reportsections.today_section(self.app)
				+ reportsections.action_needed(self.app)
				+ news_html
				+ sports_html
			)
			body = reportsections.after_summary(body, top)
			spent = reportsections.spend_section(self.app)
			body = body.removesuffix("</div>") + section + spent + "</div>"
			# Icons and status bars on every section; the link footer stays plain, last.
			body = reportstyle.decorate(body).removesuffix("</div>") + footer + "</div>"
			to = await self.mailer.send_report(subject[:200], body, attachments)
			log.info("daily report: %s", cams)
			return {"result": f"emailed '{p.title}' to {to} {cams}", "to": to}
		# Incidents often escalate into a request, so carry the same decide-it links,
		# right after the summary.
		body = reportsections.after_summary(
			body, reportsections.action_needed(self.app, always=False)
		)
		body = reportstyle.decorate(body).removesuffix("</div>") + footer + "</div>"
		to = await self.mailer.send_report(subject[:200], body)
		return {"result": f"emailed '{p.title}' to {to}", "to": to}

	def _report_subject(self, p: ReportParams) -> str:
		"""Email subject for a report.

		Daily: built here from today's local date, e.g. "Daily Report: Friday; 4 December 2026".
		Scribe's own title is ignored for the subject, so the agent's wording can't drift
		it (e.g. into "Daily report: Daily report, Friday ..."). The console's Test
		report button also sends kind=daily, so it keeps a "Test Report" label.
		Incident: "[<assistant name>] Incident: <title>".
		"""
		if p.kind == "incident":
			return f"[{self.app.config.general.assistant_name}] Incident: {p.title}"
		d = datetime.now(spend.tz(self.app))
		label = "Test Report" if p.title.lower().startswith("test report") else "Daily Report"
		# d.day rather than %-d: no leading zero, and portable (%-d is glibc/BSD only).
		return f"{label}: {d:%A}; {d.day} {d:%B %Y}"

	async def _do_media(self, p: MediaParams, ctx: dict) -> dict:
		record = ctx["record"]
		label = (
			f"{record.get('title')} ({record.get('year')})"
			if record.get("year")
			else str(record.get("title"))
		)
		if self.app.demo:
			return {"result": f"added {label} (simulated)"}
		from ..collectors.media import client_for

		cfg = self.app.config.media
		client = client_for(self.app, p.kind)
		try:
			profile_name = (
				cfg.sonarr_quality_profile if p.kind == "tv" else cfg.radarr_quality_profile
			)
			root_name = cfg.sonarr_root_folder if p.kind == "tv" else cfg.radarr_root_folder
			profile_id, root = await client.defaults(profile_name, root_name)
			await client.add(record, profile_id, root, cfg.search_on_add)
		finally:
			await client.close()
		app_name = "Sonarr" if p.kind == "tv" else "Radarr"
		return {
			"result": f"added {label} to {app_name}"
			+ (" and started a search" if cfg.search_on_add else ""),
			"root": root,
		}

	async def _do_indexer_test(self) -> dict:
		if self.app.demo:
			return {"result": "tested all indexers (simulated)"}
		from ..collectors.prowlarr import client_for

		client = client_for(self.app)
		try:
			results = await client.test_all()
			names = {ix.get("id"): ix.get("name") for ix in await client.get("/indexer")}
		finally:
			await client.close()
		failed = [
			{
				"name": names.get(r.get("id"), f"#{r.get('id')}"),
				"error": "; ".join(
					f.get("errorMessage") or "" for f in r.get("validationFailures") or []
				)[:200],
			}
			for r in results
			if not r.get("isValid")
		]
		passed = len(results) - len(failed)
		text = f"{passed} of {len(results)} indexers passed"
		if failed:
			text += "; failed: " + ", ".join(f["name"] for f in failed)
		return {"result": text, "failed": failed}

	async def _do_news_audio(self, p: NewsAudioParams, origin: str = "") -> dict:
		"""Tell the HUD that asked (origin = its voice or chat session id) to play or stop
		the newest newscast; with no origin, every HUD does. Each command gets a new id
		so a HUD acts on it once, even if the same episode is asked for twice."""
		if p.action == "stop":
			self.app.store.put(AUDIO_KEY, {"id": now(), "stop": True, "origin": origin})
			self.app.bus.publish("panel")
			return {"result": "news stopped"}
		from ..integrations import news

		cfg = self.app.config.news
		if not cfg.enabled or not cfg.podcast_feed:
			raise RuntimeError("the news podcast is turned off in the console")
		ep = await news.latest_episode(cfg.podcast_feed)
		if not ep:
			raise RuntimeError("the podcast feed has no playable episode")
		self.app.store.put(AUDIO_KEY, {"id": now(), "origin": origin, **ep})
		self.app.bus.publish("panel")
		mins = f", about {round(ep['seconds'] / 60)} minutes" if ep.get("seconds") else ""
		return {"result": f"playing {ep['show']}: {ep['title']}{mins}"}

	def _do_panel(self, p: PanelParams) -> dict:
		if p.kind == "clear":
			self.app.store.put(PANEL_KEY, None)
		else:
			self.app.store.put(PANEL_KEY, {**p.model_dump(), "until": now() + p.seconds})
		self.app.bus.publish("panel")
		return {"result": "panel shown" if p.kind != "clear" else "panel cleared"}

	# ---------- watchers ----------

	async def watch_restarts(self) -> None:
		"""After a restart, check the stack once it has had time to start. Still bad -> ask the owner."""
		while True:
			await asyncio.sleep(30)
			try:
				self.check_restart_outcomes()
			except Exception:  # noqa: BLE001
				log.exception("restart watcher failed")

	def check_restart_outcomes(self) -> None:
		gw = self.app.config.gateway
		wait = gw.startup_grace_seconds + 2 * self.app.config.portainer.interval_seconds
		watch = self.app.store.get(WATCH_KEY, {})
		failed = self.app.store.get(FAILED_KEY, {})
		changed = False
		for name, ts in list(watch.items()):
			if now() - ts < wait:
				continue
			del watch[name]
			changed = True
			try:
				s = self._stack(name)
			except RuleDenied:
				continue
			if s["state"] in ("DEGRADED", "DOWN"):
				failed[name] = now()
				rid = self.app.store.add_request(
					"stack",
					f"{name} still {s['state']} after restart",
					{
						"stack": name,
						"state": s["state"],
						"containers": [c["name"] for c in s["containers"] if c["health"] != "up"],
					},
					{"action": "restart_stack", "params": {"stack": name}},
					dedupe=f"restart:{name}",
				)
				self.app.store.audit(
					actor="gateway",
					action="escalate",
					target=name,
					decision="executed",
					result=f"still {s['state']} after restart; request #{rid}",
				)
				self.app.bus.publish("request", id=rid)
			else:
				failed.pop(name, None)
				self.app.bus.publish("stack_recovered_after_restart", stack=name)
		# A stack that later recovers on its own clears its failed flag.
		for name in list(failed):
			try:
				if self._stack(name)["state"] not in ("DEGRADED", "DOWN"):
					del failed[name]
					changed = True
			except RuleDenied:
				del failed[name]
				changed = True
		if changed:
			self.app.store.put(WATCH_KEY, watch)
		self.app.store.put(FAILED_KEY, failed)
