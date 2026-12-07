import pytest

from cybernet.integrations.graph import GraphClient

from .conftest import set_cfg

SCOPES = ["Mail.Read", "Calendars.Read", "User.Read", "Mail.Read.Shared", "Calendars.Read.Shared"]


def test_personal_account_skips_work_only_scopes(app):
	set_cfg(
		app,
		"graph",
		scopes=SCOPES,
		accounts=[
			{"label": "outlook.com", "authority": "consumers", "personal": True},
			{"label": "example.com", "authority": "example.com"},
		],
		report_account="example.com",
	)
	g = GraphClient(app)
	assert g.scopes("outlook.com") == [
		"Mail.Read",
		"Calendars.Read",
		"User.Read",
		"Calendars.Read.Shared",
	]
	# The report account also gets Mail.Send (graph.report_account); nobody else does.
	assert g.scopes("example.com") == [*SCOPES, "Mail.Send"]


def test_personal_sign_in_asks_for_the_filtered_scopes(app, monkeypatch):
	set_cfg(app, "graph", scopes=SCOPES, client_id="00000000-0000-0000-0000-000000000000")
	asked = {}

	class FakePCA:
		def __init__(self, client_id, authority, token_cache):
			asked["authority"] = authority

		def initiate_device_flow(self, scopes):
			asked["scopes"] = scopes
			return {"error": "stop", "error_description": "test stops here"}

	monkeypatch.setattr("cybernet.integrations.graph.msal.PublicClientApplication", FakePCA)
	with pytest.raises(RuntimeError, match="test stops here"):
		GraphClient(app).start_device_flow("outlook.com")
	assert asked["authority"].endswith("/consumers")
	assert "Mail.Read.Shared" not in asked["scopes"]


def test_saved_consumers_row_is_still_personal():
	from cybernet.config import GraphAccount

	assert GraphAccount(label="outlook.com", authority="consumers").personal is True
	assert GraphAccount(label="work", authority="example.com").personal is False


def _fake_pca(monkeypatch, result):
	class FakePCA:
		def __init__(self, client_id, authority, token_cache):
			pass

		def initiate_device_flow(self, scopes):
			return {"user_code": "ABC", "verification_uri": "https://login.microsoft.com/device"}

		def acquire_token_by_device_flow(self, flow):
			return result

	monkeypatch.setattr("cybernet.integrations.graph.msal.PublicClientApplication", FakePCA)


async def _sign_in(app, label):
	import asyncio

	g = GraphClient(app)
	state = g.start_device_flow(label)
	await asyncio.gather(*g._tasks)
	return g, state


async def test_work_account_on_the_personal_row_is_refused(app, monkeypatch):
	set_cfg(app, "graph", client_id="00000000-0000-0000-0000-000000000000")
	_fake_pca(
		monkeypatch,
		{
			"access_token": "t",
			"id_token_claims": {"tid": "work-tenant", "preferred_username": "me@work.com"},
		},
	)
	g, state = await _sign_in(app, "outlook.com")
	assert (
		state["status"] == "failed" and "me@work.com is a work or school account" in state["error"]
	)
	assert not app.vault.get(g._cache_name("outlook.com"))


async def test_personal_account_connects(app, monkeypatch):
	from cybernet.integrations.graph import PERSONAL_TENANT_ID

	set_cfg(app, "graph", client_id="00000000-0000-0000-0000-000000000000")
	_fake_pca(
		monkeypatch,
		{
			"access_token": "t",
			"id_token_claims": {"tid": PERSONAL_TENANT_ID, "preferred_username": "me@outlook.com"},
		},
	)
	_, state = await _sign_in(app, "outlook.com")
	assert state == {**state, "status": "connected", "username": "me@outlook.com"}
	assert [a.username for a in app.config.graph.accounts if a.label == "outlook.com"] == [
		"me@outlook.com"
	]


class BrowserPCA:
	"""Stands in for msal: records the auth-code flow and returns a canned token result."""

	result: dict = {}
	started: list = []

	def __init__(self, client_id, authority, token_cache):
		self.cache = token_cache

	def initiate_auth_code_flow(self, scopes, redirect_uri, state, prompt):
		BrowserPCA.started.append({"scopes": scopes, "redirect_uri": redirect_uri, "state": state})
		return {
			"auth_uri": "https://login.microsoftonline.com/consumers/authorize?x",
			"state": state,
		}

	def acquire_token_by_auth_code_flow(self, flow, params):
		assert params["state"] == flow["state"]
		return BrowserPCA.result


@pytest.fixture
def browser(app, monkeypatch):
	set_cfg(app, "graph", scopes=SCOPES, client_id="00000000-0000-0000-0000-000000000000")
	BrowserPCA.started = []
	monkeypatch.setattr("cybernet.integrations.graph.msal.PublicClientApplication", BrowserPCA)
	return GraphClient(app)


async def test_browser_sign_in_connects_a_personal_account(app, browser):
	from cybernet.integrations.graph import PERSONAL_TENANT_ID

	out = browser.start_browser_flow("outlook.com", "http://localhost:8800/api/graph/callback")
	assert out["mode"] == "browser" and out["auth_uri"].startswith(
		"https://login.microsoftonline.com/"
	)
	started = BrowserPCA.started[0]
	assert started["redirect_uri"] == "http://localhost:8800/api/graph/callback"
	assert "Mail.Read.Shared" not in started["scopes"]
	BrowserPCA.result = {
		"access_token": "t",
		"id_token_claims": {"tid": PERSONAL_TENANT_ID, "preferred_username": "me@outlook.com"},
	}
	label, state = await browser.finish_browser_flow({"state": started["state"], "code": "c"})
	assert (label, state) == ("outlook.com", {"status": "connected", "username": "me@outlook.com"})
	# The state value works once only.
	again = await browser.finish_browser_flow({"state": started["state"], "code": "c"})
	assert again[0] is None and again[1]["status"] == "failed"


async def test_browser_sign_in_refuses_a_work_account(app, browser):
	browser.start_browser_flow("outlook.com", "http://localhost:8800/api/graph/callback")
	BrowserPCA.result = {
		"access_token": "t",
		"id_token_claims": {"tid": "work", "preferred_username": "me@work.com"},
	}
	_, state = await browser.finish_browser_flow(
		{"state": BrowserPCA.started[0]["state"], "code": "c"}
	)
	assert state["status"] == "failed" and "work or school account" in state["error"]
	assert not app.vault.get(browser._cache_name("outlook.com"))


async def test_browser_sign_in_reports_microsofts_error(app, browser):
	browser.start_browser_flow("outlook.com", "http://localhost:8800/api/graph/callback")
	label, state = await browser.finish_browser_flow(
		{
			"state": BrowserPCA.started[0]["state"],
			"error": "access_denied",
			"error_description": "The user declined.",
		}
	)
	assert label == "outlook.com" and state == {"status": "failed", "error": "The user declined."}


async def test_unknown_state_is_refused(app, browser):
	label, state = await browser.finish_browser_flow({"state": "made-up", "code": "c"})
	assert label is None and "no longer valid" in state["error"]
