# Security

## Reporting a vulnerability

Please do not open a public issue. Open a private security advisory on GitHub instead: the repository's **Security** tab → **Report a vulnerability**. Include the version, what you found, and how to reproduce it.

Fixes go into the next release, and the advisory is published when the fix is out.

Only the latest release gets security fixes.

## Security model

Cybernet Command is built for a single owner on a home network. It is not a multi-user system, and it is not meant to face the internet.

- **Network.** Run it on a trusted LAN or behind an authenticating reverse proxy. Do not expose it directly to the internet. Behind a proxy, set `CYBERNET_FORWARDED_ALLOW_IPS` to the proxy's address, so that only the proxy can set `X-Forwarded-For` and `X-Forwarded-Proto`.
- **Console.** `/config` is protected by an admin password, stored as an scrypt hash, and a signed HttpOnly, SameSite=Strict session cookie. On first start, set `CYBERNET_ADMIN_PASSWORD`, or use the one-time setup code that the server prints to its log. After 5 failed sign-ins, an address is locked out for 15 minutes. Signing out ends every console session, so a copied cookie stops working too.
- **Requests.** State-changing requests with a body must be JSON, which blocks cross-site form posts. Responses carry `X-Frame-Options: DENY`, `nosniff` and `frame-ancestors 'none'`. The HUD key is removed from access logs.
- **HUD.** The HUD requires its HUD key. Open it once as `/?key=<HUD key>`. The console shows and copies the key, and can rotate it.
- **Service tokens.** The voice service and the hive use their own bearer tokens, generated on first start and rotated in the console.
- **API docs.** `/api/docs` is off unless `CYBERNET_API_DOCS=true`.
- **Secrets at rest.** Tokens and passwords for data sources are encrypted with Fernet, using `CYBERNET_SECRET_KEY` or a generated `data/secret.key` (mode 0600). Anyone who can read `data/` and the key can read every stored token. Keep `data/` private.
- **Agents.** Agents never hold write credentials. They can only change things through the action gateway: an allowlist of named actions, each with a mode (propose or execute) and a daily limit, plus a kill switch, a daily spend budget and an audit log of every decision.
- **Untrusted text.** Text from mail, calendars, notes, news, web search, pull requests and logs reaches the model fenced as untrusted data, with token-shaped strings removed. This reduces prompt injection but does not prevent it. In unattended runs (schedules, events), once an agent has read mail, calendar, notes, news or web text, it can only report to the owner (email report, HUD panel, request); other actions are refused. In a conversation the owner is present and the agent can still act, so an attacker who can put text in front of it may trigger any action that the gateway allows in execute mode. Connect mail and calendars only if you accept that risk, and keep sensitive actions on propose.
