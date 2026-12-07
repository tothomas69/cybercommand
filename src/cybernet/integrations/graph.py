"""Microsoft Graph: mail and calendar through delegated sign-in.

Reads only, except Mail.Send on the report account (graph.report_account), which
Scribe uses to email reports to that same mailbox.

One public-client app registration ("Accounts in any organizational directory
and personal Microsoft accounts", device code flow allowed) serves both the
outlook.com account (authority "consumers") and Microsoft 365 tenants.
Token caches are stored encrypted in the secrets table.
"""

import asyncio
import logging
import secrets
import time as clock
from datetime import datetime, time, timedelta
from typing import Any

import httpx
import msal

from .. import spend
from ..core import OWNER, App

log = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
# Graph permissions that exist only for work or school accounts. Asking a personal
# account ("consumers") for one makes its device-code sign-in fail, so they are left
# out for that authority. Mail.Read.Shared: "only valid for work or school accounts"
# (Graph permissions reference). Calendars.Read.Shared does work for personal accounts.
WORK_ONLY_SCOPES = {"Mail.Read.Shared", "Mail.ReadWrite.Shared", "Mail.Send.Shared"}
# The tenant id every personal Microsoft account reports in its id token.
PERSONAL_TENANT_ID = "9188040d-6c67-4c5b-b112-36a304b66dad"
# Delegated permission for /me/sendMail, requested only for graph.report_account.
SEND_SCOPE = "Mail.Send"


class GraphClient:
	def __init__(self, app: App):
		self.app = app
		self.flows: dict[str, dict[str, Any]] = {}
		self._tasks: set[asyncio.Task] = set()  # keep sign-in waits alive until they finish
		# Browser sign-ins waiting for Microsoft to return, keyed by the OAuth state value.
		self.pending: dict[str, dict[str, Any]] = {}

	def _account_cfg(self, label: str):
		for a in self.app.config.graph.accounts:
			if a.label == label:
				return a
		raise KeyError(f"no Graph account labelled {label!r}")

	def scopes(self, label: str) -> list[str]:
		"""The configured scopes, minus work-only ones for a personal account."""
		scopes = self.app.config.graph.scopes
		if self._account_cfg(label).personal:
			scopes = [s for s in scopes if s not in WORK_ONLY_SCOPES]
		# Send rights go to the report account alone, never to the others.
		if label == self.app.config.graph.report_account and SEND_SCOPE not in scopes:
			scopes = [*scopes, SEND_SCOPE]
		return scopes

	def _cache_name(self, label: str) -> str:
		return "graph_cache_" + "".join(c if c.isalnum() else "_" for c in label)

	def _app(self, label: str) -> tuple[msal.PublicClientApplication, msal.SerializableTokenCache]:
		cfg = self.app.config.graph
		if not cfg.client_id:
			raise RuntimeError("Graph client id is not configured")
		acct = self._account_cfg(label)
		cache = msal.SerializableTokenCache()
		raw = self.app.vault.get(self._cache_name(label))
		if raw:
			cache.deserialize(raw)
		pca = msal.PublicClientApplication(
			cfg.client_id,
			authority=f"https://login.microsoftonline.com/{acct.authority}",
			token_cache=cache,
		)
		return pca, cache

	def _save(self, label: str, cache: msal.SerializableTokenCache) -> None:
		if cache.has_state_changed:
			self.app.vault.set(self._cache_name(label), cache.serialize(), actor="graph")

	# ---------- sign-in ----------

	def start_device_flow(self, label: str) -> dict:
		pca, cache = self._app(label)
		flow = pca.initiate_device_flow(scopes=self.scopes(label))
		if "user_code" not in flow:
			raise RuntimeError(flow.get("error_description", "device flow failed to start"))
		log.info(
			"Graph sign-in for %s started (authority %s, scopes %s, expires in %ss)",
			label,
			self._account_cfg(label).authority,
			" ".join(self.scopes(label)),
			flow.get("expires_in"),
		)
		state = {
			"status": "pending",
			"user_code": flow["user_code"],
			"verification_uri": flow["verification_uri"],
			"message": flow.get("message"),
			"expires_in": flow.get("expires_in"),
		}
		self.flows[label] = state

		async def finish() -> None:
			result = await asyncio.to_thread(pca.acquire_token_by_device_flow, flow)
			state.update(self._accept(label, result, cache))

		task = asyncio.create_task(finish())
		self._tasks.add(task)
		task.add_done_callback(self._tasks.discard)
		return state

	# ---------- browser sign-in (authorization code + PKCE) ----------

	BROWSER_FLOW_SECONDS = 600

	def start_browser_flow(self, label: str, redirect_uri: str) -> dict:
		"""Returns Microsoft's sign-in URL. Microsoft sends the browser back to redirect_uri.

		The state value is random and single-use, and the PKCE verifier never leaves the
		server, so the callback needs no console session (its cookie is SameSite=Strict and
		is not sent on the way back from Microsoft).
		"""
		pca, cache = self._app(label)
		now = clock.time()
		for k in [k for k, v in self.pending.items() if v["expires"] < now]:
			self.pending.pop(k, None)
		state_value = secrets.token_urlsafe(24)
		flow = pca.initiate_auth_code_flow(
			scopes=self.scopes(label),
			redirect_uri=redirect_uri,
			state=state_value,
			prompt="select_account",
		)
		if "auth_uri" not in flow:
			raise RuntimeError(flow.get("error_description", "browser sign-in failed to start"))
		self.pending[state_value] = {
			"label": label,
			"flow": flow,
			"pca": pca,
			"cache": cache,
			"expires": now + self.BROWSER_FLOW_SECONDS,
		}
		self.flows[label] = {"status": "pending", "mode": "browser"}
		log.info(
			"Graph browser sign-in for %s started (authority %s, scopes %s, redirect %s)",
			label,
			self._account_cfg(label).authority,
			" ".join(self.scopes(label)),
			redirect_uri,
		)
		return {"mode": "browser", "auth_uri": flow["auth_uri"]}

	async def finish_browser_flow(self, params: dict[str, str]) -> tuple[str | None, dict]:
		"""Redeems Microsoft's answer. Returns (label, state) for the console to show."""
		entry = self.pending.pop(params.get("state", ""), None)
		if not entry or entry["expires"] < clock.time():
			return None, {
				"status": "failed",
				"error": "This sign-in link is no longer valid. Select Connect again.",
			}
		label = entry["label"]
		if params.get("error"):
			state = {
				"status": "failed",
				"error": params.get("error_description") or params["error"],
			}
			log.warning("Graph browser sign-in for %s failed: %s", label, state["error"][:500])
			self.flows[label] = state
			return label, state
		result = await asyncio.to_thread(
			entry["pca"].acquire_token_by_auth_code_flow, entry["flow"], params
		)
		state = self._accept(label, result, entry["cache"])
		self.flows[label] = state
		return label, state

	def _accept(self, label: str, result: dict, cache: msal.SerializableTokenCache) -> dict:
		"""Stores a successful sign-in, or explains why it was refused or failed."""
		acct = self._account_cfg(label)
		claims = result.get("id_token_claims") or {}
		if "access_token" not in result:
			error = result.get("error_description") or result.get("error") or "sign-in failed"
			log.warning("Graph sign-in for %s failed: %s", label, error[:500])
			return {"status": "failed", "error": error}
		if acct.personal and claims.get("tid") != PERSONAL_TENANT_ID:
			who = claims.get("preferred_username", "a work or school account")
			log.warning("Graph sign-in for %s refused: %s is not a personal account", label, who)
			return {
				"status": "failed",
				"error": f"{who} is a work or school account. Connect again and sign in "
				"with your personal Microsoft account (Outlook.com, Hotmail or Live).",
			}
		self._save(label, cache)
		username = claims.get("preferred_username", "")
		self._remember_username(label, username)
		log.info("Graph sign-in for %s connected as %s", label, username)
		return {"status": "connected", "username": username}

	def _remember_username(self, label: str, username: str) -> None:
		cfg = self.app.config.model_copy(deep=True)
		for a in cfg.graph.accounts:
			if a.label == label:
				a.username = username
		self.app.configs.save(cfg, actor="graph", via="Microsoft sign-in")

	def disconnect(self, label: str) -> None:
		self.app.vault.set(self._cache_name(label), None, actor=OWNER)
		self.flows.pop(label, None)

	def status(self) -> list[dict]:
		out = []
		for a in self.app.config.graph.accounts:
			connected = bool(self.app.vault.get(self._cache_name(a.label)))
			out.append(
				{
					"label": a.label,
					"authority": a.authority,
					"username": a.username,
					"connected": connected,
					"flow": self.flows.get(a.label),
				}
			)
		return out

	async def token(self, label: str) -> str:
		pca, cache = self._app(label)
		accounts = await asyncio.to_thread(pca.get_accounts)
		if not accounts:
			raise RuntimeError(f"{label} is not signed in")
		result = await asyncio.to_thread(pca.acquire_token_silent, self.scopes(label), accounts[0])
		self._save(label, cache)
		if not result or "access_token" not in result:
			raise RuntimeError(f"{label} needs to sign in again")
		return result["access_token"]

	async def _get(self, label: str, path: str, params: dict | None = None) -> dict:
		tok = await self.token(label)
		async with httpx.AsyncClient(timeout=20) as http:
			r = await http.get(
				f"{GRAPH}{path}",
				params=params,
				headers={
					"Authorization": f"Bearer {tok}",
					"Prefer": f'outlook.timezone="{self.app.config.general.timezone}"',
				},
			)
			r.raise_for_status()
			return r.json()

	# ---------- send (report account only) ----------

	def report_recipient(self) -> str:
		"""The report account's own signed-in address: the only place reports go."""
		label = self.app.config.graph.report_account
		addr = self._account_cfg(label).username
		if not addr:
			raise RuntimeError(
				f"{label} is not signed in, so there is no address to send reports to"
			)
		return addr

	async def send_report(
		self, subject: str, html: str, attachments: list[dict] | None = None
	) -> str:
		"""Email a report from the report account to itself. Returns the recipient.

		`attachments` are Graph fileAttachment dicts; inline ones are referenced from
		the HTML as cid:<contentId> (the overnight camera thumbnails).
		"""
		label = self.app.config.graph.report_account
		to = self.report_recipient()
		tok = await self.token(label)
		message = {
			"subject": subject,
			"body": {"contentType": "HTML", "content": html},
			"toRecipients": [{"emailAddress": {"address": to}}],
		}
		if attachments:
			message["attachments"] = attachments
		async with httpx.AsyncClient(timeout=30) as http:
			r = await http.post(
				f"{GRAPH}/me/sendMail",
				json={"message": message, "saveToSentItems": True},
				headers={"Authorization": f"Bearer {tok}"},
			)
			# 202 Accepted with no body is success; 403 usually means Mail.Send is missing.
			if r.status_code == 403:
				raise RuntimeError(f"{label} may not send mail: sign in again to grant Mail.Send")
			r.raise_for_status()
		return to

	# ---------- reads ----------

	async def unread(self, label: str, limit: int = 8) -> list[dict]:
		if self.app.demo and not self.app.config.graph.enabled:
			return [
				{
					"from": "Proxmox",
					"subject": "Backup job finished",
					"received": "06:12",
					"preview": "vzdump backup of 105, 106, 107 completed.",
				}
			]
		data = await self._get(
			label,
			"/me/mailFolders/inbox/messages",
			{
				"$top": limit,
				"$filter": "isRead eq false",
				"$orderby": "receivedDateTime desc",
				"$select": "subject,from,receivedDateTime,bodyPreview",
			},
		)
		return [
			{
				"from": ((m.get("from") or {}).get("emailAddress") or {}).get("name"),
				"subject": m.get("subject"),
				"received": m.get("receivedDateTime"),
				"preview": (m.get("bodyPreview") or "")[:240],
			}
			for m in data.get("value", [])
		]

	async def today(self, label: str | None = None) -> list[dict]:
		if self.app.demo and not self.app.config.graph.enabled:
			return [
				{
					"account": "outlook.com",
					"subject": "Garden irrigation check",
					"start": "10:00",
					"end": "10:30",
				}
			]
		tz = spend.tz(self.app)
		day = datetime.now(tz).date()
		start = datetime.combine(day, time.min, tzinfo=tz)
		end = start + timedelta(days=1)
		labels = [label] if label else [a.label for a in self.app.config.graph.accounts]
		events = []
		for lb in labels:
			try:
				data = await self._get(
					lb,
					"/me/calendarView",
					{
						"startDateTime": start.isoformat(),
						"endDateTime": end.isoformat(),
						"$select": "subject,start,end,location,isAllDay",
						"$orderby": "start/dateTime",
						"$top": 30,
					},
				)
			except Exception as exc:  # noqa: BLE001 - one disconnected account should not hide the other
				events.append({"account": lb, "error": str(exc)})
				continue
			for e in data.get("value", []):
				events.append(
					{
						"account": lb,
						"subject": e.get("subject"),
						"start": (e.get("start") or {}).get("dateTime", "")[11:16],
						"end": (e.get("end") or {}).get("dateTime", "")[11:16],
						"all_day": e.get("isAllDay"),
						"location": (e.get("location") or {}).get("displayName"),
					}
				)
		return events
