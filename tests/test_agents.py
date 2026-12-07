"""The tool-use loop against a fake Anthropic client: tools route through the
gateway, spend is recorded, and the budget stops runs."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from cybernet.agents.llm import LLM, BudgetExceeded
from cybernet.agents.runner import Agents, status_sentence
from cybernet.agents.tools import ToolKit, tool_defs
from cybernet.gateway import Gateway
from cybernet.snapshot import build

from .conftest import pr, put_prs, set_cfg


def msg(content, stop="end_turn"):
	return SimpleNamespace(
		content=content,
		stop_reason=stop,
		model="claude-haiku-5-5",
		usage=SimpleNamespace(
			input_tokens=1000,
			output_tokens=200,
			cache_read_input_tokens=0,
			cache_creation_input_tokens=0,
		),
	)


def text(t):
	return SimpleNamespace(type="text", text=t)


def tool_use(name, inp, id_="tu1"):
	return SimpleNamespace(type="tool_use", name=name, input=inp, id=id_)


class FakeStream:
	def __init__(self, m):
		self.m = m

	async def __aenter__(self):
		return self

	async def __aexit__(self, *a):
		return False

	@property
	def text_stream(self):
		async def gen():
			for b in self.m.content:
				if b.type == "text":
					yield b.text

		return gen()

	async def get_final_message(self):
		return self.m


class FakeClient:
	def __init__(self, script):
		self.script = list(script)
		self.calls = []
		self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

	def _stream(self, **kw):
		self.calls.append(kw)
		return FakeStream(self.script.pop(0))


@pytest.fixture
def fake_llm(demo_app, monkeypatch):
	demo_app.vault.set("anthropic_api_key", "test-key", actor="test")

	def install(script):
		client = FakeClient(script)
		monkeypatch.setattr(LLM, "client", lambda self: client)
		return client

	return install


async def test_loop_routes_actions_through_gateway(demo_app, fake_llm):
	set_cfg(demo_app, "gateway", merge_mode="execute")
	put_prs(demo_app, pr(41, "patch"), pr(43, "major"))
	client = fake_llm(
		[
			msg(
				[
					tool_use(
						"merge_renovate_pr",
						{"repo": "homelab/stacks", "number": 41, "reason": "patch"},
						"a",
					),
					tool_use(
						"merge_renovate_pr",
						{"repo": "homelab/stacks", "number": 43, "reason": "try"},
						"b",
					),
				],
				"tool_use",
			),
			msg([text("Merged 41; 43 needs Alex.")]),
		]
	)
	agents = Agents(demo_app, Gateway(demo_app))
	out = await agents.run_role("updates", "Triage PRs 41 and 43.")
	assert out == "Merged 41; 43 needs Alex."
	results = client.calls[1]["messages"][2]["content"]  # user, assistant(tool_use), user(results)
	assert len(results) == 2  # both tool results in one user message
	assert '"executed"' in results[0]["content"] and '"denied"' in results[1]["content"]
	decisions = {
		r["target"]: r["decision"]
		for r in demo_app.store.audit_rows()
		if not r["action"].startswith("secret_")  # saving secrets is audited too
	}
	assert decisions == {
		"homelab/stacks#41": "executed",
		"homelab/stacks#43": "denied",
	}
	assert (
		demo_app.store.spend_for_day(
			__import__("cybernet.spend", fromlist=["today"]).today(demo_app)
		)
		> 0
	)


async def test_request_shape(demo_app, fake_llm):
	client = fake_llm([msg([text("ok")])])
	await Agents(demo_app, Gateway(demo_app)).run_role("ops", "check")
	kw = client.calls[0]
	assert kw["model"] == "claude-sonnet-5-5"
	assert kw["output_config"] == {"effort": "medium"}
	assert kw["fallbacks"] == "default"
	assert kw["cache_control"] == {"type": "ephemeral"}
	assert all(
		t.get("strict") for t in kw["tools"] if t["name"] in ("restart_stack", "request_owner")
	)


async def test_chief_uses_fallbacks(demo_app, fake_llm):
	client = fake_llm([msg([text("Fine.")])])
	got = []

	async def sink(t):
		got.append(t)

	reply = await Agents(demo_app, Gateway(demo_app)).converse("s1", "how are we?", sink, "voice")
	assert reply == "Fine." and got == ["Fine."]
	kw = client.calls[0]
	# Spoken turns go to the faster voice model (Sonnet still gets server fallbacks).
	assert kw["model"] == "claude-sonnet-5-5" and kw["fallbacks"] == "default"
	assert kw["output_config"] == {"effort": "low"}


async def test_typed_chat_stays_on_chief_model(demo_app, fake_llm):
	client = fake_llm([msg([text("Fine.")])])

	async def sink(_t):
		pass

	await Agents(demo_app, Gateway(demo_app)).converse("s2", "how are we?", sink, "text")
	assert client.calls[0]["model"] == "claude-opus-5-5"


async def test_reads_run_in_parallel_writes_in_order(demo_app, fake_llm):
	"""Two slow reads overlap; the write waits for them; results keep the model's order."""
	fake_llm(
		[
			msg(
				[
					tool_use("restart_stack", {}, "w1"),
					tool_use("get_weather", {}, "r1"),
					tool_use("calendar_today", {}, "r2"),
				],
				stop="tool_use",
			),
			msg([text("done")]),
		]
	)
	log: list[str] = []

	class Exec:
		def parallel_safe(self, name):
			return name != "restart_stack"

		async def __call__(self, name, _args):
			log.append("start " + name)
			await asyncio.sleep(0.2)
			log.append("end " + name)
			return name

	messages: list = [{"role": "user", "content": "hi"}]
	t0 = time.monotonic()
	await LLM(demo_app).run(
		agent="chief",
		model="claude-sonnet-5-5",
		effort="low",
		system="s",
		messages=messages,
		tools=[],
		execute=Exec(),
	)
	elapsed = time.monotonic() - t0
	assert elapsed < 0.55  # sequential would be ~0.6 s
	assert log[:2] == ["start get_weather", "start calendar_today"]  # reads overlap
	assert log[-2:] == ["start restart_stack", "end restart_stack"]  # write runs alone, last
	results = messages[2]["content"]
	assert [r["tool_use_id"] for r in results] == ["w1", "r1", "r2"]


async def test_role_cannot_use_other_roles_tools(demo_app):
	kit = ToolKit(demo_app, Gateway(demo_app), "scribe")
	out = await kit("merge_renovate_pr", {"repo": "x", "number": 1, "reason": ""})
	assert "not available" in out
	assert {t["name"] for t in tool_defs("scribe")}.isdisjoint(
		{"merge_renovate_pr", "restart_stack"}
	)


def test_scribe_emails_reports_and_never_writes_the_vault():
	names = {t["name"] for t in tool_defs("scribe")}
	assert "email_report" in names and "write_inbox_note" not in names
	assert {"vault_search", "vault_read"} <= names


async def test_budget_stops_loop(demo_app, fake_llm):
	set_cfg(demo_app, "agents", daily_budget_usd=0.0001)
	fake_llm([msg([tool_use("get_overview", {})], "tool_use"), msg([text("never")])])
	with pytest.raises(BudgetExceeded):
		await LLM(demo_app).run(
			agent="ops",
			model="claude-haiku-5-5",
			effort="low",
			system="s",
			messages=[{"role": "user", "content": "x"}],
			tools=[],
			execute=lambda n, a: None,
		)


async def test_refusal_handled(demo_app, fake_llm):
	fake_llm([msg([], "refusal")])
	res = await LLM(demo_app).run(
		agent="chief",
		model="claude-opus-5-5",
		effort="low",
		system="s",
		messages=[{"role": "user", "content": "x"}],
		tools=[],
		execute=None,
	)
	assert res.stop_reason == "refusal" and res.text


async def test_converse_without_key_reads_board(demo_app):
	got = []

	async def sink(t):
		got.append(t)

	reply = await Agents(demo_app, Gateway(demo_app)).converse("s", "status", sink)
	assert "isn't configured" in reply and got


def test_status_sentence(demo_app):
	s = build(demo_app)
	assert status_sentence(s).endswith(".")


async def test_haiku_triage_has_no_fallback(demo_app, fake_llm):
	set_cfg(demo_app, "agents", triage_model="claude-haiku-5-5")
	client = fake_llm([msg([text("ok")])])
	await Agents(demo_app, Gateway(demo_app)).run_role("ops", "check")
	assert "fallbacks" not in client.calls[0]  # Haiku has no server-side fallback


def test_reply_length_shapes_voice_style_and_brief(app):
	from cybernet.agents import prompts

	from .conftest import set_cfg

	assert app.config.agents.reply_length == "terse"
	assert "one short sentence" in prompts.chief(app.config)
	assert "at most two sentences" in prompts.brief_request("Alex", "now")
	set_cfg(app, "agents", reply_length="normal")
	assert "short paragraph" in prompts.chief(app.config)
	assert "at most four sentences" in prompts.brief_request("Alex", "now", "normal")
