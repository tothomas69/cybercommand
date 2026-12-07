# Deploying Cybernet Command

This guide takes Cybernet from nothing to a running console on a Docker host. Each section works on its own, so you can stop after any of them.

The examples use these placeholders. Replace them with your values.

| Placeholder | Meaning |
| --- | --- |
| `<orchestrator-host>` | The Docker host that runs Cybernet |
| `cybercommand.example.com` | The name your reverse proxy serves Cybernet on |
| `registry.example.com/cybernet` | Your container registry and namespace |
| `${DATA_DIR}` | The host folder for Cybernet's data, for example `/srv/cybernet/data` |

## Before you start

### Where Cybernet runs

| | Development | Server |
| --- | --- | --- |
| Start it with | `make dev`, or `docker compose up -d --build` | The example stack (section 2) |
| Console | `http://localhost:8800/config` | `https://cybercommand.example.com/config` |
| HUD | `http://localhost:8800/` | `https://cybercommand.example.com/` |
| Data folder | `./data` in the repo | `${DATA_DIR}` on the host |

Run the container **or** `make dev`, never both at the same time. They share `./data`, and two processes that write the same SQLite file can damage it.

Do not run two copies against the same services. Both would watch and act on the same stacks.

### The console

Every setting is in the console. The left menu has these pages: **Overview**, **Action Needed**, **Activity Log**, **Data Sources**, **Agents & Actions**, **Reminders**, **Integrations** and **HUD & System**.

Each card has a **Save & test** button where a test is possible. Save & test saves the card first, then tests what you saved.

## 1. Images

You can build the image on the host (`docker compose up -d --build` in a clone), or push it to a registry and pull it from there.

To build and push by hand:

```bash
docker login registry.example.com
make push REGISTRY=registry.example.com/cybernet
make voice-image REGISTRY=registry.example.com/cybernet   # only if you run the voice service
```

The image tag is the `version` in `pyproject.toml`. Set `PLATFORM=linux/arm64` for ARM hosts.

### 1.1 Gitea Actions (optional)

[`.gitea/workflows/release.yml`](../.gitea/workflows/release.yml) runs the tests and builds both images. On a `v*` tag it pushes them with the version tag and `latest`. A manual run builds but pushes nothing.

1. **Turn on Actions for the repository.** In Gitea, open the repository → **Settings**, turn on **Actions**, and save. If there is no **Actions** option, Actions is off for the whole instance (`[actions] ENABLED = true` in `app.ini`).
2. **Register a runner.** The workflow needs a runner with the label `ubuntu-latest` that can use Docker. [`deploy/examples/gitea-runner/docker-compose.yml`](../deploy/examples/gitea-runner/docker-compose.yml) is one. The runner mounts the Docker socket, which gives every job root on that host: register it only for repositories you trust. In Gitea → **Settings** → **Actions** → **Runners**, the runner must be listed and **Idle**.
3. **Add variables.** In the repository → **Settings** → **Actions** → **Variables**:
   - `REGISTRY`: the registry host, for example `registry.example.com`.
   - `REGISTRY_OWNER`: the user or organization that owns the images.
   - `RENOVATE_CONTAINER`: optional. The name of a one-shot Renovate container on the runner's Docker host, started after each release so the image bump arrives sooner.
4. **Add secrets.** In **Settings** → **Actions** → **Secrets**:
   - `REGISTRY_USER`: an account that can push to the owner's packages.
   - `REGISTRY_TOKEN`: that account's token with **package: Read and Write**.

To release:

1. Change `version` in `pyproject.toml` and commit on `main`.
2. Run `make release`. It pushes `main`, then creates and pushes the tag `v<version>`. It stops if that version already has a tag.
3. Watch the run in the repository's **Actions** tab.

A new image does not change a running container. Change the tag in your stack and redeploy.

## 2. Run the stack

### 2.1 Prepare the host

Create the data folder, owned by uid 1000 (the user inside the image), and keep it private:

```bash
sudo mkdir -p "$DATA_DIR" && sudo chown 1000:1000 "$DATA_DIR" && sudo chmod 700 "$DATA_DIR"
```

Make a secret key and keep a copy with your backups. Without it, the stored tokens cannot be decrypted:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 2.2 Create the stack

Use [`deploy/examples/orchestrator/docker-compose.yml`](../deploy/examples/orchestrator/docker-compose.yml). Do not use the `docker-compose.yml` at the top of the repository on a server: it builds from source and keeps data in `./data`.

Set these variables in a `.env` file next to the compose file, or in the Portainer stack environment:

| Variable | Value |
| --- | --- |
| `REGISTRY` | `registry.example.com/cybernet` |
| `CYBERNET_VERSION` | A published image tag |
| `DATA_DIR` | The folder from 2.1 |
| `TZ` | Your time zone, for example `Europe/Berlin` |
| `CYBERNET_SECRET_KEY` | The key from 2.1 |
| `CYBERNET_ADMIN_PASSWORD` | Optional. If empty, the log shows a one-time setup code. |
| `CYBERNET_BIND` | The address to publish port 8800 on. Keep `127.0.0.1` if the proxy runs on the same host; otherwise this host's LAN address. |
| `CYBERNET_FORWARDED_ALLOW_IPS` | The reverse proxy's address (section 3) |

Then run `docker compose up -d`.

### 2.3 Portainer (optional)

To deploy from a git repository with Portainer:

1. Copy the example compose file into your stacks repository, and commit it.
2. In Portainer → **Registries**, add your registry with an account that has **package: Read**, if the image is private.
3. Add a stack on the target environment, from the git repository, with the compose path of the file. Turn **GitOps updates** on to redeploy when the file changes.
4. Set the variables from 2.2 in the stack environment.

If Renovate watches your stacks repository, write the image tag into `image:` instead of using `CYBERNET_VERSION`, so that Renovate can see and bump it.

### 2.4 Move an existing install (optional)

1. Stop the old copy. Do not copy the database while Cybernet runs.
2. Copy the contents of its data folder (`cybernet.db`, `secrets-ledger.jsonl`, `secret.key` and `vault/`, if they exist) to `${DATA_DIR}`. Then run `sudo chown -R 1000:1000 "$DATA_DIR"`.
3. Set `CYBERNET_SECRET_KEY` to the old key (the contents of `secret.key`, if you did not set one). A different key cannot decrypt the stored tokens.

## 3. Name and HTTPS (reverse proxy)

The HUD needs HTTPS for the microphone, because browsers allow `getUserMedia` only on HTTPS or `localhost`. Any reverse proxy works (Nginx Proxy Manager, Caddy, Traefik, nginx).

1. **DNS.** Point `cybercommand.example.com` at the proxy.
2. **Proxy host.** Send `cybercommand.example.com` to `http://<orchestrator-host>:8800`.
   - Turn on WebSocket support. The HUD does not update without it.
   - Use a certificate for the name, for example from Let's Encrypt.
3. **Trusted proxy.** Set `CYBERNET_FORWARDED_ALLOW_IPS` to the proxy's address, as Cybernet sees it. Cybernet then uses the client address and scheme from the proxy's `X-Forwarded-For` and `X-Forwarded-Proto` headers, and ignores those headers from anyone else.
4. **Access.** Allow only your LAN (an access list on the proxy), or put an authenticating proxy in front. Do not expose Cybernet directly to the internet.

## 4. First run: watching only

1. Open the console. If you did not set `CYBERNET_ADMIN_PASSWORD`, the setup form asks for the one-time setup code from the server log (`docker logs cybernet`), then for a new password.
2. In **HUD & System**, turn **Demo mode** off. Check **Timezone**, **Assistant name** and **Owner name**. In **Homelab notes**, describe your hosts and what runs where in a few sentences. Every agent gets this text in its instructions.
3. In **Data Sources**, complete each card you use, then select **Save & test**. You can leave any card off.

| Card | Address | Credential | Where to get it |
| --- | --- | --- | --- |
| Portainer | `https://portainer.example.com`, and the environments to watch | Read token. A write token is needed later, for restarts. | Portainer → (user) → **My account** → **Access tokens**. For the read token, use a user with the **Helpdesk** role on each environment. Do not use the *Read-only user* role: it sees only the resources assigned to it, so most stacks are missing. For the write token, use a user with the **Operator** role. |
| Prometheus (optional) | `http://<prometheus-host>:9090` | None | Supplies the HUD arcs, per-container CPU and memory, and per-stack load. While it is off or fails, the arcs come from the Proxmox device and the container figures from Portainer (the **Container CPU and memory** switch on the Portainer card). |
| Gitea | `https://gitea.example.com`, and your stacks repository | Read token. A write token is needed later, for merges. | Gitea → **Settings** → **Applications**. Read token: **repository: Read**. Write token: **repository: Read and Write**, from an account that can write to the stacks repository only. |
| Kea | The URL of the Kea 3 dhcp4 HTTP listener, and its user if it has auth | Kea password | Your Kea or Stork setup |
| Devices (Proxmox) | `https://<proxmox-host>:8006`, and an API token id | Proxmox token secret | Proxmox → **Datacenter** → **Permissions** → **API Tokens**. Give the token the **PVEAuditor** role. |
| Devices (NAS) | `http://<nas>:9100/metrics` | None | Needs node_exporter on the NAS (section 4.1) |
| Media (Sonarr, Radarr) | `http://<media-host>:8989`, `:7878` | API keys | Sonarr or Radarr → **Settings** → **General** → **API Key** |
| Jellyfin | `http://<media-host>:8096` | API key | Jellyfin → **Dashboard** → **API Keys** |
| Prowlarr | `http://<media-host>:9696` | API key | Prowlarr → **Settings** → **General** → **API Key** |
| Weather | A place name | None | Open-Meteo, no account needed |

4. Open the HUD from **HUD & System**, which copies the URL with the HUD key. A card that has a problem shows **STALE** or **OFFLINE** on the HUD, and a ✗ in the console.

### 4.1 NAS metrics, folder sizes and drive health

[`deploy/examples/nas-exporters/docker-compose.yml`](../deploy/examples/nas-exporters/docker-compose.yml) runs node_exporter (CPU, memory, network, volumes), a small `folder-sizes` helper (size of each top-level folder) and smartctl_exporter (SMART data per drive). It is written for TerraMaster TOS; adjust the volume paths for other systems.

1. List the drives under `devices:` in the smartctl-exporter service.
2. Set `EXPORTER_BIND` to the NAS address on the network Cybernet scrapes from. The default, `127.0.0.1`, keeps the exporters off the network. The metrics have no authentication, so if you can, allow ports 9100 and 9633 only from `<orchestrator-host>` in the NAS firewall.
3. Deploy it with the NAS's container manager or Portainer. If node-exporter already runs as a single container, remove it first, so the name is free.
4. Open `http://<nas>:9100/metrics` and search for `node_directory_size_bytes`. The lines appear when the first scan is complete, which can take a few minutes on large volumes. After that, the HUD shows the NAS folders.

## 5. Agents in propose mode

1. In **Agents & Actions**, add the Anthropic API key, then select **Save & test**. In console.anthropic.com, set a spend limit on the workspace as a backstop. Cybernet also stops at its own **Daily budget (USD)**: when the budget is spent, agents go read-only.
2. In **Agents & Actions** → **Action modes**, check each action. **Propose** means an agent can only suggest it. **Execute** means an agent does it, within its daily limit. By default, merges, restarts and redeploys are on propose. To watch the agents first, set every action to **propose**.
3. Check **Excluded stacks**. Agents never touch these stacks. Add the stack that runs Cybernet itself, your reverse proxy and your monitoring, and check that the names match your Portainer stacks. Also check **Repo path → stack**, which links a merged file to the stack it deploys.
4. For a few days, read **Action Needed** and **Activity Log**. Each proposal shows what an agent would have done. **Execute** runs that one action, as you.

Scheduled and event-driven runs (the morning brief, triage) have an extra limit. After they read mail, calendar, notes, news or web text, they can only report to you: an email report, a HUD panel or a request. Other actions are refused, whatever their mode.

## 6. Hands, one at a time

Change **merge** to **execute** first. Later, change **restart**.

Leave **Who redeploys after a merge** on **portainer** (the default) while Portainer GitOps updates are on. If you turn GitOps off, change it to **gateway**.

Renovate's own automerge still happens inside Renovate. The gateway only sees pull requests.

## 7. Voice

The voice service hears the wake word, turns speech into text, and speaks the assistant's answers. The default wake word is "hey jarvis". To add your own, see [wake-word-training.md](wake-word-training.md).

### 7.1 On your workstation

1. In a terminal, run `voice/run-local.sh`. Keep that terminal open. The first start downloads the models.
2. In **Integrations** → **Voice**, turn **Voice enabled** on. Set **Voice service URL** to `http://127.0.0.1:8810`.
3. If Cybernet runs in the development container, you do not need to change anything else. `docker-compose.yml` sets `CYBERNET_VOICE_URL=http://host.docker.internal:8810`, which takes the place of the console URL inside the container.
4. On the HUD, unmute the microphone.

If Cybernet runs on a server and the voice service on your workstation, start it with `ORCHESTRATOR_URL=http://<orchestrator-host>:8800 voice/run-local.sh`, and set **Voice service URL** to the workstation's LAN address. Give the workstation a fixed address. Open the HUD over HTTPS: the browser blocks the microphone on plain HTTP.

### 7.2 On a GPU host

See [`voice/README.md`](../voice/README.md). The service needs an NVIDIA GPU and the NVIDIA container toolkit.

1. Deploy [`deploy/examples/voice/docker-compose.yml`](../deploy/examples/voice/docker-compose.yml), or add its service to a stack on that host. Use an image tag that you published.
2. Set `VOICE_SERVICE_TOKEN`. Copy the value from **Integrations** → **Voice** → **Service token**.
3. In **Integrations** → **Voice**, set **Voice service URL** to `http://<gpu-host>:8810`, and turn **Voice enabled** on.

The HUD then connects its microphone through `/voice/offer`.

## 8. TV kiosk

You need a computer connected to the TV, with Chromium or Google Chrome. The program name is different on each system: `chromium`, `chromium-browser` or `google-chrome`.

```bash
chromium --kiosk --autoplay-policy=no-user-gesture-required --use-fake-ui-for-media-stream "https://cybercommand.example.com/?key=<HUD key>"
```

- **HUD & System** can copy the complete URL with the key.
- `--use-fake-ui-for-media-stream` allows the microphone without a prompt.
- The microphone works only over HTTPS (section 3).

## 9. Hive

See [`hive/README.md`](../hive/README.md). Set `HIVE_STATUS_URL` to `https://cybercommand.example.com/api/hive/events`, or `http://localhost:8800/api/hive/events` in development.

## 10. Obsidian vault

### 10.1 What it does

- Cybernet keeps its own copy of your vault (a git clone) in its data folder, at `data/vault`.
- The assistant can **search and read** every note in that copy. Folders named `.obsidian`, `.trash` and `.git` are skipped. When the assistant reads a note to answer you, that text goes to Anthropic as part of the conversation.
- Cybernet **writes only new notes**, and only in one inbox folder. It never edits, moves or deletes a note. If a file name already exists, it adds a number. Each note is one commit, pushed to the vault repository.
- The Scribe agent writes a daily note in the evening. Change the time in **Agents & Actions** → **Compile daily report at**, or turn **Scribe agent** off.
- Your devices get the notes the next time your vault pulls.

### 10.2 What you need first

Cybernet cannot reach a vault that is only on your computer, in iCloud or in Obsidian Sync. The vault must be a git repository that Cybernet can reach over HTTP, for example on Gitea.

1. **The vault is in a git repository.** If it is not yet:
   1. Create a **private** repository for the vault.
   2. Make the vault folder a git repository, commit everything, and push it. The Obsidian Git community plugin can do this, and can then pull and push automatically.
   3. Make sure that the branch you will use (for example `main`) has at least one commit. Cybernet cannot clone an empty repository.
2. **The vault syncs.** Set Obsidian Git (or your own git routine) to pull regularly. Otherwise, notes from Cybernet stay on the server until you pull.
3. **An account and a token for Cybernet.**
   1. Choose the account that Cybernet uses for the vault. A separate account keeps its commits easy to see.
   2. Give that account **write** access to the vault repository only.
   3. Signed in as that account, create a token with **repository: Read and Write**.

### 10.3 Connect it

In **Integrations** → **Obsidian vault**, set each field:

| Field | Set it to | Notes |
| --- | --- | --- |
| **Vault enabled** | On | |
| **Vault repo URL** | The repository's **HTTP** clone URL, for example `https://gitea.example.com/me/vault.git` | Only `https://`, `http://`, `ssh://` and `file://` URLs are accepted. The token works only over HTTP(S). |
| **Branch** | Your vault's branch, usually `main` | |
| **Git username** | The account from 10.2, step 3 | It must be the account that owns the token. |
| **Gitea token for the vault repo** | The token from 10.2, step 3 | Stored encrypted. It is sent with each git command and never written into the clone. |
| **Inbox folder** | The vault folder for Cybernet's notes, relative to the vault root (default `Cybernet Inbox`) | Cybernet creates the folder if it does not exist. It must stay inside the vault. |
| **Commit author**, **Commit email** | Any name and email | These show in the vault's git history. |

Select **Save & test**. The first test clones the vault into `data/vault`. When it works, the card shows **Cloned at** with the latest commit.

The test fails in these cases, and the card shows why:

- **Vault enabled** is off.
- **Vault repo URL** is a different repository from the clone that is already in `data/vault`. Correct the URL. If the vault really moved to a new repository, delete `data/vault` so that the next test clones the new one.

### 10.4 Check

1. Ask the assistant "search my notes for <a word you know is in a note>".
2. In **Agents & Actions** → **Run an agent now**, select `scribe`, type a task such as `Write a short test note`, and select **Run**.
3. Pull the vault. The new note is in the inbox folder.

### 10.5 Stop

Turn **Vault enabled** off, and remove the token. To remove Cybernet's copy of the vault, delete `data/vault` while Cybernet is stopped.

## 11. Outlook mail and calendar

Cybernet can read Microsoft 365 work accounts and personal Microsoft accounts (Outlook.com, Hotmail or Live). It cannot change your calendar. It sends mail only from the **Report account**, and only to that account's own address (daily and incident reports). Mail and calendar text is untrusted input to the agents: see the security model in the [README](../README.md#security-model).

### 11.1 App registration (once)

1. Sign in to the Entra admin center with an account that can create app registrations in your tenant.
2. Create an app registration, for example `Cybernet Command`.
3. Set the supported account types to **any organizational directory and personal Microsoft accounts** if you want to connect a personal account. Otherwise, your own tenant is enough.
4. In **Authentication**, select **Add a platform** → **Mobile and desktop applications**. Add these redirect URIs:
   - `https://login.microsoftonline.com/common/oauth2/nativeclient`
   - `<console address>/api/graph/callback` for each address you open the console on, for example `http://localhost:8800/api/graph/callback` and `https://cybercommand.example.com/api/graph/callback`.

   Do not add a client secret: Cybernet is a public client.
5. In **Authentication**, allow **public client flows**.
6. In **API permissions**, add these Microsoft Graph **delegated** permissions: `User.Read`, `Mail.Read` and `Calendars.Read`. To also read mailboxes and calendars that other people share with you in Microsoft 365, add `Mail.Read.Shared` and `Calendars.Read.Shared`.
7. If your tenant does not let users consent to apps, select **Grant admin consent**.
8. Copy the **Application (client) ID**.

Then, in **Integrations** → **Microsoft mail & calendar**:

1. Paste the client ID into **App (client) ID**.
2. Check that **Scopes** lists the same permissions as step 6.
3. Turn on **Mail & calendar enabled**, and save.

### 11.2 Connect a work account

Work accounts use device-code sign-in. The console has two account rows by default: `outlook.com` (personal) and `work`. The `work` row accepts any Microsoft 365 account. To allow only your own tenant, set that row's authority to your tenant domain or ID in `graph.accounts`.

1. On the `work` row, select **Connect**. The console shows a link and a code.
2. Open the link, type the code, and sign in.
3. Accept the permissions.
4. Wait until the row shows **Connected as** with your work address.

### 11.3 Connect a personal account

Personal accounts use browser sign-in: Microsoft's normal sign-in page, which returns to the console. Device-code sign-in is not reliable for personal accounts.

1. Open the console at an address that is registered as a redirect URI in 11.1, step 4.
2. On the personal account's row, select **Connect**. The browser goes to Microsoft's sign-in page.
3. Sign in with your personal Microsoft account. If Microsoft shows your work account, select **Use another account**.
4. Microsoft shows the app name and the permissions. Select **Accept**.
5. Microsoft returns you to the console. The row shows **Connected as** with your personal address.

If the sign-in fails, the console row shows the reason:

- **"The redirect URI … does not match"** (`AADSTS50011`): the console address is not a redirect URI of the app. Add `<console address>/api/graph/callback` in 11.1, step 4, exactly as the console shows it under **Accounts**. Wait one or two minutes, then select **Connect** again.
- **"… is a work or school account"**: you signed in with the work account. Select **Connect** again, and select your personal account.
- **"This sign-in link is no longer valid"**: more than 10 minutes passed, or Cybernet restarted during the sign-in. Select **Connect** again.

`Mail.Read.Shared` is valid only for work accounts, so Cybernet leaves it out of the personal account's sign-in automatically.

### 11.4 Check

Ask the assistant "what's on my calendar today" or "any unread mail". To disconnect an account, select **Disconnect** on its row. Its token is removed from the encrypted store.

## 12. iCloud Calendar

Cybernet reads today's events from iCloud Calendar, read-only. Apple has no web API for calendars, so Cybernet uses CalDAV with an app-specific password.

1. Make sure your Apple ID uses two-factor authentication. Apple gives app-specific passwords only to such accounts.
2. Sign in at account.apple.com → **Sign-In and Security** → **App-Specific Passwords**. Create one named `Cybernet`.
3. In **Integrations** → **iCloud Calendar**:
   - **iCloud Calendar**: on.
   - **Apple ID**: the email you sign in to iCloud with.
   - **iCloud app-specific password**: the password from step 2.
   - **Calendars**: leave empty to read every calendar, shared calendars included. To read only some calendars, type their names, one on each line.
4. Select **Save & test**. The result lists your calendars and the number of events today.

To stop, revoke the password at account.apple.com. Your Apple ID password does not change.

## Backups

Back up the data folder. Stop Cybernet first, or use `sqlite3 cybernet.db ".backup copy.db"`, because a copy of a running database can be damaged. The backup holds encrypted tokens and the key to decrypt them, so store it as carefully as the tokens themselves.

The folder holds:

- `cybernet.db`: settings, encrypted tokens and audit history.
- `secrets-ledger.jsonl`: every change to a saved token, the console password and the settings, with who made it and from where (values stay encrypted, the password stays a hash). At startup and every 5 minutes Cybernet compares it with the database and puts back anything that changed with no record, then logs it (`secret_vanished` / `secret_changed` in the audit log) and opens a request. Back it up with `cybernet.db`; restoring only one of the two makes them disagree. `secrets-ledger.jsonl.checked` is the time of the last check.
- `secret.key`, if you did not set `CYBERNET_SECRET_KEY`. Without the key, the tokens in the database cannot be decrypted.
- `vault/`: Cybernet's copy of the Obsidian vault. The vault repository also has all of it.

If you set `CYBERNET_SECRET_KEY`, keep it with the backup.

## API

The OpenAPI docs are at `/api/docs` when `CYBERNET_API_DOCS=true`. Every `POST`, `PUT`, `PATCH` or `DELETE` with a body must send `Content-Type: application/json`; anything else gets `415`. The endpoints other systems call:

| Endpoint | Auth | Used by |
| --- | --- | --- |
| `GET /ws` | HUD key | HUD |
| `POST /api/killswitch/stand-down` | HUD key, voice token or console | HUD button, voice "stand down" |
| `GET /health` | None | Health checks. Returns `ok` and `demo`; the per-source detail needs a console session. |
| `GET /api/snapshot` | HUD key or console | HUD |
| `POST /api/chief/converse` (SSE) | Voice token, console, or HUD key (`"source": "hud"`) | Voice service, HUD chat |
| `POST /api/voice/state` | Voice token | Voice service |
| `POST /voice/offer` | HUD key | HUD → voice WebRTC signalling (proxied) |
| `POST /api/hive/events` | Hive token | `bee-notify` |
| `POST /api/kuma/webhook` | Kuma webhook token | Uptime Kuma webhook notification (any body type; the body is ignored) |
