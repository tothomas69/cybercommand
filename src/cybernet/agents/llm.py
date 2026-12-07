"""Claude tool-use loop with budget enforcement and spend accounting.

A manual loop rather than the SDK tool runner: every tool call is routed to our
own executor (which sends writes through the gateway), and the budget is
checked before every request, not just at the start of a run.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anthropic

from .. import spend
from ..core import App
from .safety import redact

log = logging.getLogger(__name__)

ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[str]]
TextSink = Callable[[str], Awaitable[None]]

# Models that accept the server-side refusal fallback (Haiku has none).
FALLBACK_MODELS = ("claude-opus-", "claude-sonnet-5-5", "claude-fable-")
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class BudgetExceeded(Exception):
	pass


class NoApiKey(Exception):
	pass


@dataclass
class RunResult:
	text: str
	messages: list[Any]
	turns: int = 0
	usd: float = 0.0
	stop_reason: str | None = None
	tool_calls: list[dict] = field(default_factory=list)


class LLM:
	def __init__(self, app: App):
		self.app = app
		self._client: anthropic.AsyncAnthropic | None = None
		self._key: str | None = None

	def client(self) -> anthropic.AsyncAnthropic:
		key = self.app.secret("anthropic_api_key")
		if not key:
			raise NoApiKey("No Anthropic API key is configured.")
		if self._client is None or key != self._key:
			self._client = anthropic.AsyncAnthropic(api_key=key, max_retries=2, timeout=120)
			self._key = key
		return self._client

	@property
	def available(self) -> bool:
		return bool(self.app.secret("anthropic_api_key"))

	def _record(self, agent: str, model: str, usage: Any) -> float:
		inp = getattr(usage, "input_tokens", 0) or 0
		out = getattr(usage, "output_tokens", 0) or 0
		cread = getattr(usage, "cache_read_input_tokens", 0) or 0
		cwrite = getattr(usage, "cache_creation_input_tokens", 0) or 0
		usd = spend.cost_usd(self.app, model, inp, out, cread, cwrite)
		# Server-side web search is billed per search ($10 per 1,000) on top of tokens.
		searches = getattr(getattr(usage, "server_tool_use", None), "web_search_requests", 0) or 0
		usd += searches * spend.WEB_SEARCH_USD
		self.app.store.add_spend(
			day=spend.today(self.app),
			agent=agent,
			model=model,
			input_tokens=inp,
			output_tokens=out,
			cache_read=cread,
			cache_write=cwrite,
			usd=usd,
		)
		self.app.bus.publish("spend", agent=agent, usd=usd)
		return usd

	async def run(
		self,
		*,
		agent: str,
		model: str,
		effort: str,
		system: str,
		messages: list[Any],
		tools: list[dict],
		execute: ToolExecutor,
		max_turns: int | None = None,
		on_text: TextSink | None = None,
		ignore_budget: bool = False,
		max_tokens: int = 8000,
	) -> RunResult:
		client = self.client()
		max_turns = max_turns or self.app.config.agents.max_tool_turns
		result = RunResult(text="", messages=messages)
		use_fallback = self.app.config.agents.server_fallbacks and model.startswith(FALLBACK_MODELS)

		for turn in range(max_turns):
			if not ignore_budget and spend.budget_exhausted(self.app):
				raise BudgetExceeded(
					f"Daily budget of ${spend.effective_budget(self.app):.2f} reached."
				)
			kwargs: dict[str, Any] = {
				"model": model,
				"max_tokens": max_tokens,
				"system": system,
				"messages": messages,
				"output_config": {"effort": effort},
				# Tools + system prompt are stable, so the prefix caches across turns and runs.
				"cache_control": {"type": "ephemeral"},
			}
			if tools:
				kwargs["tools"] = tools
			if use_fallback:
				kwargs["betas"] = [FALLBACK_BETA]
				kwargs["fallbacks"] = "default"
			async with client.beta.messages.stream(**kwargs) as stream:
				if on_text:
					async for text in stream.text_stream:
						await on_text(text)
				msg = await stream.get_final_message()
			result.usd += self._record(agent, msg.model or model, msg.usage)
			result.turns = turn + 1
			result.stop_reason = msg.stop_reason

			if msg.stop_reason == "refusal":
				result.text = "I can't help with that one."
				log.warning("%s: refusal (%s)", agent, getattr(msg, "stop_details", None))
				return result

			messages.append({"role": "assistant", "content": msg.content})
			text = "".join(b.text for b in msg.content if b.type == "text")
			if text:
				result.text = text

			if msg.stop_reason == "pause_turn":
				continue
			tool_uses = [b for b in msg.content if b.type == "tool_use"]
			if msg.stop_reason != "tool_use" or not tool_uses:
				return result

			for tu in tool_uses:
				result.tool_calls.append({"name": tu.name, "input": tu.input})

			async def run_one(tu: Any) -> dict:
				try:
					out = await execute(
						tu.name, tu.input if isinstance(tu.input, dict) else json.loads(tu.input)
					)
					return {"type": "tool_result", "tool_use_id": tu.id, "content": out}
				except Exception as exc:  # noqa: BLE001 - tool errors go back to the model, not up the stack
					err = redact(str(exc))
					log.info("%s tool %s error: %s", agent, tu.name, err)
					return {
						"type": "tool_result",
						"tool_use_id": tu.id,
						"content": f"Error: {err}",
						"is_error": True,
					}

			# Reads (weather, calendar, overview...) run together: one tool's latency
			# instead of the sum. Writes run afterwards, one at a time, in the order
			# the model asked for them. Results keep the model's original order.
			safe = getattr(execute, "parallel_safe", lambda _name: False)
			by_id: dict[str, dict] = {}
			reads = [tu for tu in tool_uses if safe(tu.name)]
			for tu, res in zip(
				reads, await asyncio.gather(*(run_one(tu) for tu in reads)), strict=True
			):
				by_id[tu.id] = res
			for tu in tool_uses:
				if tu.id not in by_id:
					by_id[tu.id] = await run_one(tu)
			results = [by_id[tu.id] for tu in tool_uses]
			# All results in one user message keeps parallel tool use working.
			messages.append({"role": "user", "content": results})

		result.text = result.text or "I ran out of steps before finishing."
		return result
