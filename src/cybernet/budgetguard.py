"""BudgetGuard: what happens when today's Claude budget runs out.

Every check (every 30 s) compares today's spend with today's cap (the daily budget plus
any refills today). Once spend reaches the cap, exactly one of these happens:

- Auto-refill ON and today's auto refills < budget_auto_refills_per_day:
  add budget_refill_usd by itself, then alert the owner (email + HUD) that it did.
- Otherwise: open a 'budget' request whose Approve runs refill_budget (the owner only),
  and alert the owner (email with the decide link + HUD) that agents are read-only.

Both are alerts, so the owner always knows money moved or is waiting. Each cap level is
handled once (the "handled" key remembers day + cap), so a spent budget can't spam.
This is code, not an LLM: it runs and emails even while the budget is spent.
"""

import asyncio
import logging

from . import spend
from .core import App
from .gateway.gateway import WATCHDOG, Gateway
from .store import now

log = logging.getLogger(__name__)

HANDLED_KEY = "budget_guard"  # {"day": "YYYY-MM-DD", "cap": float}: last cap we acted on
ALERT_KEY = spend.ALERT_KEY  # HUD alert; read back by spend.hud_reason for the snapshot
CHECK_SECONDS = 30


class BudgetGuard:
	def __init__(self, app: App, gateway: Gateway):
		self.app, self.gateway = app, gateway

	def _drivers(self) -> list[str]:
		"""Today's top spenders, so the alert says what burned the money."""
		rows = self.app.store.spend_breakdown(spend.today(self.app))[:3]
		return [
			f"- {r['agent']} ({r['model'].replace('claude-', '')}): "
			f"{int(r['calls'])} calls, ${r['usd']:.2f}"
			for r in rows
		]

	async def _email(self, title: str, lines: list[str]) -> None:
		res = await self.gateway.call(
			WATCHDOG,
			"email_report",
			{
				"title": title[:140],
				"body": "\n".join(lines),
				"kind": "incident",
				"links": ["console"],
			},
			reason="budget guard",
			trigger="budget",
		)
		if res.status != "executed":
			log.warning("budget guard: email %s: %s", res.status, res.message)

	async def check(self) -> str | None:
		"""One pass. Returns 'refilled', 'requested' or None (nothing to do), for tests."""
		cfg = self.app.config.agents
		day = spend.today(self.app)
		spent, cap = spend.spent_today(self.app), spend.effective_budget(self.app)
		if spent < cap:
			return None
		handled = self.app.store.get(HANDLED_KEY) or {}
		if handled.get("day") == day and handled.get("cap") == cap:
			return None  # already acted at this cap; wait for the owner or midnight
		self.app.store.put(HANDLED_KEY, {"day": day, "cap": cap})
		drivers = self._drivers()

		if (
			cfg.budget_auto_refill
			and spend.auto_refills_today(self.app) < cfg.budget_auto_refills_per_day
		):
			new_cap = spend.add_refill(self.app, cfg.budget_refill_usd, by="auto")
			left = cfg.budget_auto_refills_per_day - spend.auto_refills_today(self.app)
			text = f"Claude budget auto-refilled +${cfg.budget_refill_usd:.2f} (cap ${new_cap:.2f})"
			self.app.store.put(ALERT_KEY, {"day": day, "ts": now(), "text": text, "pending": False})
			self.app.store.audit(
				actor=WATCHDOG,
				action="budget:auto_refill",
				target="claude budget",
				decision="executed",
				trigger="budget",
				result=f"spent ${spent:.2f} of ${cap:.2f}; cap now ${new_cap:.2f}",
			)
			await self._email(
				text,
				[
					f"Today's Claude spend reached ${spent:.2f} of ${cap:.2f}, so auto-refill "
					f"added ${cfg.budget_refill_usd:.2f}. Today's cap is now ${new_cap:.2f}.",
					f"Automatic refills left today: {left}. After that I'll ask you first.",
					"",
					"## What spent it",
					*(drivers or ["- no calls recorded"]),
				],
			)
			self.app.bus.publish("budget", event="refilled", cap=new_cap)
			return "refilled"

		# Off (or out of auto refills): the owner decides. Approve runs refill_budget.
		title = f"Claude budget reached (${spent:.2f} of ${cap:.2f}): approve +${cfg.budget_refill_usd:.2f}?"
		why = (
			"Auto-refill is off."
			if not cfg.budget_auto_refill
			else "Today's automatic refill is used up."
		)
		rid = self.app.store.add_request(
			"budget",
			title,
			{"text": "\n".join([why, *drivers])},
			{"action": "refill_budget", "params": {}},
			dedupe=f"budget:{day}",
		)
		if rid:
			self.app.bus.publish("request", id=rid)
		text = f"Claude budget reached: agents read-only until you approve +${cfg.budget_refill_usd:.2f}"
		self.app.store.put(ALERT_KEY, {"day": day, "ts": now(), "text": text, "pending": True})
		self.app.store.audit(
			actor=WATCHDOG,
			action="budget:request",
			target="claude budget",
			decision="executed",
			trigger="budget",
			result=f"spent ${spent:.2f} of ${cap:.2f}; request #{rid}",
		)
		await self._email(
			"Claude budget reached: your approval needed",
			[
				f"Today's Claude spend reached ${spent:.2f} of ${cap:.2f}. {why}",
				f"Agents are read-only until you approve +${cfg.budget_refill_usd:.2f} "
				"(link above) or the cap resets at midnight.",
				"",
				"## What spent it",
				*(drivers or ["- no calls recorded"]),
			],
		)
		return "requested"

	async def loop(self) -> None:
		while True:
			try:
				await self.check()
			except Exception:  # noqa: BLE001 - never let one check kill the loop
				log.exception("budget guard failed")
			await asyncio.sleep(CHECK_SECONDS)
