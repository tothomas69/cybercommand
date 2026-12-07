# Cybernet Command

A self-hosted dashboard and agent orchestrator for a homelab. It does three things:

- **Watches.** It collects data from Portainer, Prometheus, Gitea/Renovate, Kea, Proxmox, node_exporter, the media apps and more into one SQLite snapshot.
- **Acts.** LLM agents (Anthropic API) act within a fixed allowlist, through an action gateway.
- **Talks.** It shows everything on a wall HUD and answers through an optional voice service.

```
 Portainer ─┐                                    ┌─► HUD (/)            wall display, WebSocket, mic/speaker
 Prometheus ┤   collectors ──► SQLite snapshot ──┤
 Gitea ─────┤                                    └─► Console (/config)  configuration, approvals, activity log
 Kea ───────┤
 Hive (push)┘   agents (Claude) ──► action gateway ──► Portainer / Gitea / vault
                     ▲                 allowlist · kill switch · budget · audit
 Voice (GPU) ────────┘ /api/chief/converse
```

The orchestrator is a FastAPI app (Python 3.13, managed with [uv](https://docs.astral.sh/uv/)). The voice service in `voice/` is a separate Pipecat app that needs a GPU for good speed.

## Quick start (demo mode)

Demo mode uses synthetic data and makes no outbound calls.

With uv:

```bash
uv sync
make demo
```

With Docker:

```bash
echo CYBERNET_DEMO=true > .env
docker compose up -d --build
```

Open <http://localhost:8800/config> for the console. On first start, set `CYBERNET_ADMIN_PASSWORD`, or copy the one-time setup code from the server log (`docker compose logs cybernet`) into the console's setup form. Then open the HUD from **HUD & System**: the first visit must use `/?key=<HUD key>`.

In demo mode:

- One stack becomes unhealthy every ten minutes.
- Three Renovate PRs wait (patch, minor and major).
- Four bees are seeded.

Without an Anthropic key, a small autopilot does what the agents would do, so you can watch the gateway work. Add a key under **Agents & Actions** and the real agents take over.

## Running it for real

Follow [docs/deploy.md](docs/deploy.md). In short:

1. Run the image on a Docker host with a private data volume, behind a reverse proxy with HTTPS.
2. Turn demo mode off.
3. Fill in **Data Sources**.
4. Leave every gateway action on **propose** for a few days.
5. Then switch actions to **execute** one at a time.

## Configuration

Only process settings come from the environment. See [`.env.example`](.env.example):

| Variable | Default | What |
| --- | --- | --- |
| `CYBERNET_DATA_DIR` | `./data` (`/data` in the image) | Database, keys and the vault clone |
| `CYBERNET_PORT` | `8800` | HTTP port |
| `CYBERNET_ADMIN_PASSWORD` | empty | Console password on first start. If empty, the log shows a one-time setup code. |
| `CYBERNET_SECRET_KEY` | generated | Fernet key for secrets at rest. If empty, `data/secret.key` is generated. |
| `CYBERNET_FORWARDED_ALLOW_IPS` | `127.0.0.1` | Reverse proxies trusted for `X-Forwarded-For` and `X-Forwarded-Proto` |
| `CYBERNET_API_DOCS` | `false` | Serve the OpenAPI docs at `/api/docs` |
| `CYBERNET_ANTHROPIC_API_KEY` | empty | Optional; the console can store it instead |
| `CYBERNET_DEMO` | `false` | Force demo mode |
| `CYBERNET_LOG_LEVEL` | `info` | Log level |

Everything else (data sources, tokens, agents, gateway rules, HUD) is set in the console and stored in SQLite. Tokens are stored encrypted.

## Security model

- **Console.** `/config` needs the admin password (stored as an scrypt hash). The session is a signed, HttpOnly, SameSite=Strict cookie.
- **HUD.** The HUD needs its HUD key. The console shows and copies it. Open the HUD once as `/?key=<HUD key>`.
- **Secrets at rest.** Tokens are encrypted with Fernet, using `CYBERNET_SECRET_KEY` or `data/secret.key` (mode 0600). Keep `data/` private and back up the key with it.
- **Agents never hold write credentials.** They call named gateway actions. The gateway has an allowlist with per-action modes and daily limits, a kill switch and an audit log. There is no delete, prune, volume or force-push action.
- **Merges re-read the PR at decision time.** The bump is computed from the diff, never from the title. The merge pins the head commit, so a branch that moved after the check is refused.
- **Outside text is fenced.** Text from mail, calendars, notes, news, web search, PRs and logs reaches the model inside `<untrusted_data>` blocks, with token-shaped strings removed. Unattended runs that have read such text can only report to you, not act. Prompt injection is still a real risk in conversations: connect mail and calendars only if you accept that.
- **The kill switch is easy to trip and hard to reset.** Anyone at the HUD can stand down, with the button or by voice. Only the console can re-arm.
- **There is a hard daily budget.** When the Anthropic budget is spent, agents go read-only.
- **Network.** Run it on a trusted LAN or behind an authenticating reverse proxy. Do not expose it directly to the internet.

See [SECURITY.md](SECURITY.md) to report a vulnerability.

## Tokens to create

| Secret (console) | Where | Scope |
| --- | --- | --- |
| Portainer read token | Portainer → a user with the **Helpdesk** role on every environment (not *Read-only user*, which sees only resources assigned to it) | Collectors and agent read tools |
| Portainer write token | Portainer → a user with the **Operator** role on every environment | Gateway only: container start and restart, git redeploy |
| Gitea read token | Gitea → a reader account (read collaborator on your stacks repository) | `repository: Read` only |
| Gitea write token | Gitea → an account with write access to the stacks repository only | `repository: Read and Write`; gateway merges only |
| Vault token | Gitea → an account with write access to the vault repository only | `repository: Read and Write` |
| Anthropic API key | console.anthropic.com | Set a workspace spend limit there as a backstop |

The hive, voice and HUD tokens are generated on first start. Read or rotate them in the console.

## What's where

| Path | What |
| --- | --- |
| `src/cybernet/collectors/` | Data sources (Portainer, Prometheus, Gitea with bump detection from the diff, Kea, Proxmox, media apps, demo) |
| `src/cybernet/gateway/` | The action gateway. It holds the write tokens and enforces the allowlist |
| `src/cybernet/agents/` | Tool-use loop, tools, prompts, event triggers, schedules and the brief |
| `src/cybernet/integrations/` | Obsidian (git clone, inbox-only writes), Microsoft Graph and iCloud (read-only), news |
| `src/cybernet/web/` | `hud.html` (wall display) and `config.html` (console) |
| `voice/` | Pipecat voice service (wake word, speech to text, text to speech) |
| `hive/` | `bee-notify` and a git hook that report worktree tasks to the HUD |
| `deploy/examples/` | Example compose files: orchestrator, voice, NAS exporters, Gitea runner |
| `docs/` | Deployment guide and wake-word training |

## Development

```bash
make test        # orchestrator tests and voice tests
make lint
```

Build images with `make image REGISTRY=registry.example.com/cybernet` (and `make voice-image`). `make release` tags `v<version>` on `main`; the Gitea workflow in `.gitea/workflows/release.yml` builds and pushes the images.

## License

See [LICENSE](LICENSE).
