"""Application entry point: wires the components and starts the background loops."""

import asyncio
import contextlib
import logging
import re
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .agents.runner import Agents
from .api import auth
from .api.routes import WEB, Services, credential_check_loop, router
from .budgetguard import BudgetGuard
from .collectors.calendar import CalendarCollector
from .collectors.demo import DemoCollector, seed_demo_bees, sync_mode
from .collectors.devices import DevicesCollector
from .collectors.gitea import GiteaCollector
from .collectors.health import HealthCollector
from .collectors.jellyfin import JellyfinCollector
from .collectors.kea import KeaCollector
from .collectors.kuma import KumaCollector
from .collectors.media import MediaCollector
from .collectors.portainer import PortainerCollector
from .collectors.prometheus import PrometheusCollector
from .collectors.prowlarr import ProwlarrCollector
from .collectors.reolink import ReolinkCollector
from .collectors.weather import WeatherCollector
from .config import ConfigManager, Vault
from .core import App, Bus
from .gateway import Gateway
from .grabguard import GrabGuard
from .heartbeat import Heartbeat
from .infrawatch import InfraWatch
from .integrations.graph import GraphClient
from .integrations.icloud import ICloudCalendar
from .integrations.obsidian import Vault as NoteVault
from .maintenance import Maintenance
from .mediawatch import MediaWatch
from .reminders import Reminders
from .settings import Settings, get_settings
from .snapshot import SnapshotHub
from .store import Store, now

log = logging.getLogger("cybernet")

# Paths whose query string must never reach the access log: the Microsoft sign-in
# callback carries a one-time authorization code and the sign-in state.
QUIET_QUERY_PATHS = ("/api/graph/callback",)
# The HUD sends its key as ?key= (a WebSocket can't set headers); keep it out of logs.
_KEY_PARAM = re.compile(r"(?<=[?&])key=[^&]*")


class AccessQueryFilter(logging.Filter):
	"""Redacts secrets in the query string of uvicorn access-log lines."""

	def filter(self, record: logging.LogRecord) -> bool:
		args = record.args
		if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
			path, sep, _ = args[2].partition("?")
			if sep and path in QUIET_QUERY_PATHS:
				record.args = (*args[:2], path + "?[redacted]", *args[3:])
			elif sep:
				record.args = (*args[:2], _KEY_PARAM.sub("key=[redacted]", args[2]), *args[3:])
		return True


SECURITY_HEADERS = {
	"X-Content-Type-Options": "nosniff",
	"X-Frame-Options": "DENY",
	"Referrer-Policy": "same-origin",
	"Content-Security-Policy": "frame-ancestors 'none'",
}
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Bearer-token endpoints that ignore the body, so any content type is fine. Uptime Kuma
# can send its webhook as multipart/form-data.
ANY_BODY_PATHS = frozenset({"/api/kuma/webhook"})


def _json_body_required(request: Request) -> bool:
	"""A state-changing request with a body must declare JSON. A cross-site page can send
	a "simple" request (text/plain or no type) without a preflight; this refuses it."""
	if request.method not in UNSAFE_METHODS or request.url.path in ANY_BODY_PATHS:
		return False
	has_body = request.headers.get("content-length", "0") != "0" or (
		"transfer-encoding" in request.headers
	)
	ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
	return has_body and ctype != "application/json"


def quiet_access_log() -> None:
	access = logging.getLogger("uvicorn.access")
	if not any(isinstance(f, AccessQueryFilter) for f in access.filters):
		access.addFilter(AccessQueryFilter())


def build_services(settings: Settings) -> Services:
	store = Store(settings.db_path)
	vault = Vault(store, settings.secret_key, settings.data_dir)
	# Before anything regenerates or resets: put back whatever vanished since the last run.
	vault.reconcile("startup")
	vault.ensure_generated()
	app = App(
		settings=settings,
		store=store,
		vault=vault,
		configs=ConfigManager(store, vault.ledger),
		bus=Bus(),
	)
	if settings.admin_password and not auth.has_password(app):
		log.warning("No console password saved; setting it from CYBERNET_ADMIN_PASSWORD.")
		auth.set_password(
			app,
			settings.admin_password,
			actor="startup",
			via="CYBERNET_ADMIN_PASSWORD",
			how="no console password was saved, so it was set from the environment",
		)
	auth.ensure_setup_code(app)
	notes = NoteVault(app)
	graph = GraphClient(app)
	gateway = Gateway(app, notes=notes, mailer=graph)
	icloud = ICloudCalendar(app)
	agents = Agents(app, gateway, notes=notes, graph=graph, icloud=icloud)
	collectors = {
		c.name: c
		for c in (
			PortainerCollector(app),
			PrometheusCollector(app),
			GiteaCollector(app),
			KeaCollector(app),
			WeatherCollector(app),
			DevicesCollector(app),
			HealthCollector(app),
			MediaCollector(app),
			JellyfinCollector(app),
			ProwlarrCollector(app),
			ReolinkCollector(app),
			KumaCollector(app),
			CalendarCollector(app, icloud),
			DemoCollector(app),
		)
	}
	return Services(
		app=app,
		gateway=gateway,
		agents=agents,
		hub=SnapshotHub(app),
		notes=notes,
		graph=graph,
		icloud=icloud,
		collectors=collectors,
	)


VAULT_WATCH_SECONDS = 300


async def vault_watch_loop(s: Services) -> None:
	"""Every few minutes: did a secret change in the database without a record of who did it?"""
	while True:
		await asyncio.sleep(VAULT_WATCH_SECONDS)
		try:
			if s.app.vault.reconcile():
				await s.hub.broadcast()  # the Requests badge
		except Exception:
			log.exception("secrets watch failed")


async def prune_loop(s: Services) -> None:
	while True:
		await asyncio.sleep(3600)
		s.app.store.prune_bees(now() - 7 * 86400)
		s.app.store.execute("DELETE FROM audit WHERE ts < ?", (now() - 180 * 86400,))


def create_app(settings: Settings | None = None) -> FastAPI:
	settings = settings or get_settings()
	services = build_services(settings)

	@asynccontextmanager
	async def lifespan(_: FastAPI):
		quiet_access_log()  # uvicorn has configured its loggers by now
		app = services.app
		sync_mode(app)
		if app.demo:
			seed_demo_bees(app)

		# The console's demo toggle takes effect without a restart: clean up and reseed.
		def on_config(_cfg) -> None:
			if sync_mode(app) == "demo":
				seed_demo_bees(app)

		app.configs.on_change(on_config)
		# Subscribers start first so they see the collectors' very first events.
		tasks = [
			asyncio.create_task(services.hub.run(), name="snapshot"),
			asyncio.create_task(services.agents.trigger_loop(), name="agent-triggers"),
			asyncio.create_task(services.gateway.watch_restarts(), name="restart-watch"),
			asyncio.create_task(services.agents.schedule_loop(), name="agent-schedule"),
			asyncio.create_task(prune_loop(services), name="prune"),
			asyncio.create_task(vault_watch_loop(services), name="vault-watch"),
			asyncio.create_task(credential_check_loop(services), name="credential-checks"),
			asyncio.create_task(Reminders(app, services.graph).loop(), name="reminders"),
			# Fixes NZBGet when Sonarr/Radarr lose it, or escalates to the owner at once.
			asyncio.create_task(
				MediaWatch(app, services.gateway, services.collectors["media"]).loop(),
				name="media-watch",
			),
			# Stops a release Sonarr/Radarr keeps fetching (indexers ban that), then emails.
			asyncio.create_task(GrabGuard(app, services.gateway).loop(), name="grab-guard"),
			# Emails the owner when a backup fails or a pool fills up (no notice: clears itself).
			asyncio.create_task(InfraWatch(app, services.gateway).loop(), name="infra-watch"),
			# Off-host dead man's switch: if this host dies, the pings stop and the owner hears.
			asyncio.create_task(Heartbeat(app).loop(), name="heartbeat"),
			# Budget spent: auto-refill (once a day) or ask the owner; email + HUD alert either way.
			asyncio.create_task(BudgetGuard(app, services.gateway).loop(), name="budget-guard"),
			# Recurring maintenance: a request when a chore comes due (Mark Done / Skip).
			asyncio.create_task(Maintenance(app).loop(), name="maintenance"),
		]
		await asyncio.sleep(0)
		tasks += [
			asyncio.create_task(c.loop(), name=f"collector:{c.name}")
			for c in services.collectors.values()
		]
		log.info("Cybernet Command up (demo=%s) on %s:%s", app.demo, settings.host, settings.port)
		try:
			yield
		finally:
			for t in tasks:
				t.cancel()
			for t in tasks:
				with contextlib.suppress(asyncio.CancelledError, Exception):
					await t
			app.store.close()

	api = FastAPI(
		title="Cybernet Command",
		version=__version__,
		lifespan=lifespan,
		docs_url="/api/docs" if settings.api_docs else None,
		openapi_url="/openapi.json" if settings.api_docs else None,
		redoc_url=None,
	)

	@api.middleware("http")
	async def guard(request: Request, call_next):  # noqa: ANN202
		if _json_body_required(request):
			return JSONResponse({"detail": "Send JSON (Content-Type: application/json)."}, 415)
		response = await call_next(request)
		for name, value in SECURITY_HEADERS.items():
			response.headers.setdefault(name, value)
		return response

	api.state.services = services
	api.include_router(router)
	api.mount("/static", StaticFiles(directory=WEB / "static"), name="static")
	return api


def run() -> None:
	settings = get_settings()
	logging.basicConfig(
		level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
	)
	# One line per collector poll buries everything else; keep HTTP client chatter to warnings.
	for noisy in ("httpx", "httpx2", "httpcore"):
		logging.getLogger(noisy).setLevel(logging.WARNING)
	uvicorn.run(
		create_app(settings),
		host=settings.host,
		port=settings.port,
		log_level=settings.log_level,
		proxy_headers=True,
		forwarded_allow_ips=settings.forwarded_allow_ips,
	)


if __name__ == "__main__":
	run()
