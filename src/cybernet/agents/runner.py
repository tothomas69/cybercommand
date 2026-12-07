"""Agent orchestration: event triggers, schedules, Chief conversations, the brief."""

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from .. import spend
from ..core import App, Event
from ..gateway import Gateway
from ..snapshot import build, status_sentence
from . import prompts
from .llm import LLM, BudgetExceeded, NoApiKey
from .tools import ToolKit, tool_defs

log = logging.getLogger(__name__)

SESSION_IDLE_SECONDS = 600
SESSION_MAX_MESSAGES = 40
TRIGGER_COOLDOWN_SECONDS = 600
PR_BATCH_SECONDS = 20


class Agents:
	def __init__(self, app: App, gateway: Gateway, notes=None, graph=None, icloud=None):
		self.app, self.gateway, self.notes, self.graph = app, gateway, notes, graph
		self.icloud = icloud
		self.llm = LLM(app)
		self.sessions: dict[str, dict[str, Any]] = {}
		self._last_trigger: dict[str, float] = {}
		self._pr_batch: set[tuple[str, int]] = set()
		self._pr_task: asyncio.Task | None = None
		self._running: set[str] = set()

	# ---------- availability ----------

	def can_act(self) -> str | None:
		"""Why autonomous runs are off right now, or None if they may run."""
		if not self.app.config.agents.enabled:
			return "agents disabled"
		if self.gateway.kill_state().get("tripped"):
			return "stood down"
		if not self.llm.available:
			return "no API key"
		if spend.budget_exhausted(self.app):
			return "budget reached"
		return None

	def _model(self, role: str) -> tuple[str, str]:
		a = self.app.config.agents
		if role == "voice":  # the Chief, answering out loud: latency matters most
			return a.voice_model, a.voice_effort
		if role == "chief":
			return a.chief_model, a.chief_effort
		return a.triage_model, a.triage_effort

	def _now_text(self) -> str:
		return datetime.now(spend.tz(self.app)).strftime("%A %d %B %Y, %H:%M")

	# ---------- runs ----------

	async def run_role(self, role: str, task: str, trigger: str = "", depth: int = 0) -> str:
		model, effort = self._model(role)
		kit = ToolKit(
			self.app,
			self.gateway,
			role,
			trigger=trigger,
			notes=self.notes,
			graph=self.graph,
			icloud=self.icloud,
			delegate=(lambda a, t: self.run_role(a, t, f"delegated by {role}", depth + 1))
			if depth < 1
			else None,
		)
		messages: list[Any] = [
			{"role": "user", "content": f"Current time: {self._now_text()}.\n\n{task}"}
		]
		self.app.bus.publish("agent", role=role, state="running", task=task[:120])
		try:
			res = await self.llm.run(
				agent=role,
				model=model,
				effort=effort,
				system=prompts.PROMPTS[role](self.app.config),
				messages=messages,
				tools=tool_defs(role, self.app.config),
				execute=kit,
			)
		except (BudgetExceeded, NoApiKey) as exc:
			return str(exc)
		finally:
			self.app.bus.publish("agent", role=role, state="idle")
		log.info(
			"%s run: %d turns, $%.4f, %d tool calls", role, res.turns, res.usd, len(res.tool_calls)
		)
		return res.text

	async def _guarded(self, key: str, role: str, task: str, trigger: str) -> None:
		if key in self._running:
			return
		self._running.add(key)
		try:
			await self.run_role(role, task, trigger)
		except Exception:  # noqa: BLE001 - one failed run must not stop the trigger loop
			log.exception("%s run failed", role)
		finally:
			self._running.discard(key)

	# ---------- Chief conversation ----------

	async def converse(
		self,
		session_id: str,
		text: str,
		on_text: Callable[[str], Awaitable[None]],
		source: str = "text",
	) -> str:
		snap = build(self.app)
		reason = None
		if not self.llm.available:
			reason = "no_key"
		elif spend.budget_exhausted(self.app) and not self.app.config.agents.voice_after_budget:
			reason = "budget"
		if reason:
			prefix = (
				"Claude isn't configured yet, so I can only read the board. "
				if reason == "no_key"
				else "Today's budget is spent, so I'm keeping this brief. "
			)
			reply = prefix + status_sentence(snap)
			await on_text(reply)
			return reply

		self._expire_sessions()
		sess = self.sessions.setdefault(session_id, {"messages": [], "ts": time.time()})
		if len(sess["messages"]) > SESSION_MAX_MESSAGES:
			sess["messages"] = []
		sess["ts"] = time.time()
		sess["messages"].append(
			{"role": "user", "content": f"[{self._now_text()} · via {source}] {text}"}
		)
		model, effort = self._model("voice" if source == "voice" else "chief")
		kit = ToolKit(
			self.app,
			self.gateway,
			"chief",
			trigger=f"conversation:{source}",
			notes=self.notes,
			graph=self.graph,
			icloud=self.icloud,
			delegate=lambda a, t: self.run_role(a, t, "delegated by chief", 1),
			origin=session_id,
		)
		self.app.bus.publish("agent", role="chief", state="running", task=text[:120])
		try:
			res = await self.llm.run(
				agent="chief",
				model=model,
				effort=effort,
				system=prompts.chief(self.app.config),
				messages=sess["messages"],
				tools=tool_defs("chief", self.app.config),
				execute=kit,
				on_text=on_text,
				ignore_budget=self.app.config.agents.voice_after_budget,
			)
		except BudgetExceeded:
			reply = "That's today's budget spent. " + status_sentence(snap)
			await on_text(reply)
			return reply
		finally:
			self.app.bus.publish("agent", role="chief", state="idle")
		if source == "voice":  # typed chats stay off the TV
			self.app.store.put(
				"last_exchange",
				{"q": text[:300], "a": res.text[:600], "source": source, "ts": time.time()},
			)
		self.app.store.audit(
			actor="chief",
			action="converse",
			decision="executed",
			trigger=source,
			reason=text[:200],
			result=res.text[:300],
			detail={"usd": round(res.usd, 4), "tools": len(res.tool_calls)},
		)
		return res.text

	def _expire_sessions(self) -> None:
		cutoff = time.time() - SESSION_IDLE_SECONDS
		for sid in [s for s, v in self.sessions.items() if v["ts"] < cutoff]:
			del self.sessions[sid]

	# ---------- brief ----------

	async def make_brief(self) -> dict:
		owner = self.app.config.general.owner_name
		hour = datetime.now(spend.tz(self.app)).hour
		greeting = (
			f"Good {'morning' if hour < 12 else 'afternoon' if hour < 18 else 'evening'}, {owner}."
		)
		text = ""
		if not self.can_act():
			out = await self.run_role(
				"chief",
				prompts.brief_request(owner, self._now_text(), self.app.config.agents.reply_length),
				"schedule:brief",
			)
			if "---" in out:
				g, _, body = out.partition("---")
				greeting, text = g.strip() or greeting, body.strip()
			else:
				text = out.strip()
		if not text:
			snap = build(self.app)
			nothing = snap["requests"]["pending"] == 0 and snap["mood"] != "alert"
			text = status_sentence(snap) + (" Nothing needs you before coffee." if nothing else "")
		brief = {"greeting": greeting, "text": text, "ts": time.time()}
		self.app.store.put("brief", brief)
		self.app.bus.publish("brief")
		return brief

	# ---------- triggers ----------

	def _cooldown_ok(self, key: str) -> bool:
		t = time.time()
		if t - self._last_trigger.get(key, 0) < TRIGGER_COOLDOWN_SECONDS:
			return False
		self._last_trigger[key] = t
		return True

	async def handle(self, ev: Event) -> None:
		cfg = self.app.config.agents
		if self.app.demo and not self.llm.available:
			await self.autopilot(ev)
			return
		if self.can_act():
			return
		if ev.kind == "stack_unhealthy" and cfg.ops_enabled:
			stack = ev.data["stack"]
			if self._cooldown_ok(f"ops:{stack}"):
				task = (
					f"Stack {stack} has been {ev.data['state']} for {ev.data['streak']} consecutive checks. "
					"Investigate and act within the rules."
				)
				asyncio.create_task(
					self._guarded(f"ops:{stack}", "ops", task, f"stack_unhealthy:{stack}")
				)
		elif ev.kind == "pr_ready" and cfg.updates_enabled:
			self._pr_batch.add((ev.data["repo"], ev.data["number"]))
			if not self._pr_task or self._pr_task.done():
				self._pr_task = asyncio.create_task(self._flush_prs())
		elif ev.kind == "stack_recovered_after_restart" and cfg.scribe_enabled:
			stack = ev.data["stack"]
			task = (
				f"Stack {stack} recovered after an automatic restart. Email a short incident report: "
				"what failed, the evidence in recent actions, what was done, and the outcome."
			)
			asyncio.create_task(
				self._guarded(f"scribe:{stack}", "scribe", task, f"incident:{stack}")
			)

	async def _flush_prs(self) -> None:
		await asyncio.sleep(PR_BATCH_SECONDS)
		batch, self._pr_batch = sorted(self._pr_batch), set()
		if not batch:
			return
		listing = ", ".join(f"{r}#{n}" for r, n in batch)
		await self._guarded(
			"updates",
			"updates",
			f"These Renovate PRs have green CI: {listing}. Triage each one.",
			"pr_ready",
		)

	async def autopilot(self, ev: Event) -> None:
		"""Demo without an API key: act the way the agents would, so the flow is visible."""
		if ev.kind == "stack_unhealthy" and self._cooldown_ok(f"auto:{ev.data['stack']}"):
			await self.gateway.call(
				"ops",
				"restart_stack",
				{"stack": ev.data["stack"]},
				reason=f"[autopilot] {ev.data['stack']} {ev.data['state']} for {ev.data['streak']} checks",
				trigger="stack_unhealthy",
			)
		elif ev.kind == "pr_ready" and self._cooldown_ok(
			f"auto:{ev.data['repo']}#{ev.data['number']}"
		):
			await self.gateway.call(
				"updates",
				"merge_renovate_pr",
				{"repo": ev.data["repo"], "number": ev.data["number"]},
				reason=f"[autopilot] Renovate {ev.data.get('bump')} bump with green CI",
				trigger="pr_ready",
			)

	async def trigger_loop(self) -> None:
		q = self.app.bus.subscribe()
		try:
			while True:
				ev = await q.get()
				try:
					await self.handle(ev)
				except Exception:  # noqa: BLE001
					log.exception("trigger handling failed for %s", ev.kind)
		finally:
			self.app.bus.unsubscribe(q)

	# ---------- schedules ----------

	async def schedule_loop(self) -> None:
		if not self.app.store.get("brief"):
			with contextlib.suppress(Exception):
				await self.make_brief()
		while True:
			await asyncio.sleep(30)
			try:
				await self._tick()
			except Exception:  # noqa: BLE001
				log.exception("schedule tick failed")

	async def _tick(self) -> None:
		cfg = self.app.config.agents
		now = datetime.now(spend.tz(self.app))
		hhmm, day = now.strftime("%H:%M"), now.strftime("%Y-%m-%d")
		if hhmm >= cfg.brief_time and self.app.store.get("last_brief_day") != day:
			self.app.store.put("last_brief_day", day)
			await self.make_brief()
		if (
			cfg.scribe_enabled
			and hhmm >= cfg.daily_note_time
			and self.app.store.get("last_daily_note_day") != day
			and not self.can_act()
		):
			self.app.store.put("last_daily_note_day", day)
			await self._guarded(
				"scribe:daily",
				"scribe",
				f"Email today's daily report ({day}) covering the last 24 hours.",
				"schedule:daily_note",
			)
