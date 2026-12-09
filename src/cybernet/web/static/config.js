// Cybernet console: vanilla JS, no build step.
'use strict';

const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
// Only http(s) links are rendered; anything else (javascript:, data:) is dropped.
const isWebUrl = (u) => typeof u === 'string' && /^https?:\/\//i.test(u);
const h = (html) => { const t = document.createElement('template'); t.innerHTML = html.trim(); return t.content.firstElementChild; };
// Console times use the configured timezone (general.timezone), whatever the browser's is.
const tzOpts = () => (typeof STATE !== 'undefined' && STATE.snap && STATE.snap.timezone ? { timeZone: STATE.snap.timezone } : {});
const fmtTime = (ts) => ts ? new Date(ts * 1000).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short', ...tzOpts() }) : '—';
// Same for the ISO strings the snapshot carries ('2026-12-05T12:15:18Z').
const fmtIso = (iso) => { const t = iso ? Date.parse(iso) : NaN; return Number.isNaN(t) ? (iso || '—') : fmtTime(t / 1000); };
const ago = (ts) => { if (!ts) return 'never'; const s = Math.round(Date.now() / 1000 - ts); return s < 60 ? s + 's ago' : s < 3600 ? Math.round(s / 60) + 'm ago' : s < 86400 ? Math.round(s / 3600) + 'h ago' : Math.round(s / 86400) + 'd ago'; };

let STATE = { config: null, secrets: {}, schema: null, snap: null };

// Title Case for headings and field labels. Words that already carry a capital
// (HUD, URL, iCloud, KeaNexus) or start with a digit or bracket are left alone;
// short joining words stay lowercase unless they open the title.
const SMALL_WORDS = new Set(['a', 'an', 'and', 'as', 'at', 'but', 'by', 'for', 'in', 'of', 'on', 'or', 'per', 'the', 'to', 'vs', 'via', 'with']);
const tc = (s) => {
  const words = String(s == null ? '' : s).split(' ');
  const last = words.length - 1;
  return words.map((w, i) => w.split('-').map((p, j) => {
    if (!/^[a-z]/.test(p) || /[A-Z]/.test(p)) return p;
    if (i > 0 && i < last && j === 0 && SMALL_WORDS.has(p)) return p;
    return p.charAt(0).toUpperCase() + p.slice(1);
  }).join('-')).join(' ');
};
// Run over a rendered page: card titles, sub-headings and field labels (text nodes only,
// so check marks, pills and buttons inside them are untouched).
function titleCaseHeadings(root) {
  const fix = (el) => el && [...el.childNodes].forEach((n) => { if (n.nodeType === 3 && n.textContent.trim()) n.textContent = tc(n.textContent); });
  root.querySelectorAll('.card h2, .card h2 .cx-title, .card h3, .field > span').forEach(fix);
}

// ---------- API ----------
async function api(path, opts = {}) {
  const r = await fetch(path, { credentials: 'same-origin', ...opts, headers: { 'content-type': 'application/json', ...(opts.headers || {}) } });
  if (r.status === 401 && !path.startsWith('/api/auth')) { showLogin(); throw new Error('Sign in required'); }
  const body = r.headers.get('content-type')?.includes('json') ? await r.json() : await r.text();
  if (!r.ok) throw new Error((body && body.detail) || r.statusText);
  return body;
}
const post = (p, b) => api(p, { method: 'POST', body: b ? JSON.stringify(b) : undefined });
const put = (p, b) => api(p, { method: 'PUT', body: JSON.stringify(b) });

function toast(msg, kind = '') {
  const t = $('#toast'); t.textContent = msg; t.className = 'toast show ' + kind;
  clearTimeout(toast.t); toast.t = setTimeout(() => { t.className = 'toast'; }, 3200);
}
async function act(btn, fn, okMsg) {
  const label = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '…'; }
  try { const r = await fn(); if (okMsg) toast(okMsg, 'ok'); return r; }
  catch (e) { toast(e.message, 'bad'); }
  finally { if (btn) { btn.disabled = false; btn.textContent = label; } }
}

// ---------- field metadata ----------
const META = {
  general: {
    assistant_name: ['Assistant name', 'Who the agents are in their prompts, and the name on the HUD header, orb ring, chat box and email report subjects. Wake words are separate: WAKE_PHRASES on the voice service.'],
    owner_name: ['Owner name', 'How the assistant addresses you.'],
    homelab_notes: ['Homelab notes', 'Told to every agent: your hosts, what runs where, anything they should know. Keep it short.'],
    timezone: ['Timezone', 'IANA name, e.g. America/Chicago. Drives the brief, daily limits and the HUD clock.'],
    demo_mode: ['Demo mode', 'Synthetic data and simulated actions. Turn off to use the real homelab.'],
    console_url: ['Console URL', 'Where you open this console. Alert emails link to it.'],
    heartbeat_interval_seconds: ['Heartbeat every (s)', 'How often cybercommand pings your off-host heartbeat URL (healthchecks.io or an Uptime Kuma push monitor, set below). If the pings stop, that service alerts you: it\u2019s how you hear that this host is down. While an alert is open, the ping reports a failure with the alert list.'],
  },
  portainer: {
    url: ['Portainer URL', 'Base URL, without /api.'], verify_tls: ['Verify TLS', ''], interval_seconds: ['Poll interval (s)', ''],
    environments: ['Environments', 'Portainer environment names to watch, one per line.'], hidden_stacks: ['Hidden stacks', 'Collected but not shown on the HUD.'],
    container_stats: ['Container CPU and memory', 'While Prometheus is off or has no cAdvisor data, read each running container\u2019s CPU and memory from Portainer for the containers screen and stack load.'],
  },
  prometheus: {
    url: ['Prometheus URL', ''], network_capacity_mbps: ['Network capacity (Mbps)', 'The network arc shows traffic as a share of this.'],
    cpu_query: ['CPU query', 'PromQL returning a percentage.'], memory_query: ['Memory query', ''], storage_query: ['Storage query', 'Fullest filesystem, as a percentage.'],
    network_query: ['Network query', 'Bits per second across interfaces.'], stack_load_query: ['Per-stack load query', 'Optional. Must return a `stack` label (cAdvisor).'],
  },
  gitea: {
    url: ['Gitea URL', ''], repos: ['Repositories', 'owner/name, one per line.'], renovate_author: ['Renovate account', 'The Gitea user Renovate runs as (yours shows as cybernet).'], renovate_branch_prefix: ['Renovate branch prefix', 'A PR must also come from a branch with this prefix, so your own PRs never auto-merge.'],
    required_checks: ['Required CI contexts', 'Empty = the combined commit status must be success.'], allow_merge_without_ci: ['Allow merges with no CI', 'When a repo reports no statuses at all.'],
  },
  kea: { url: ['Kea DHCP4 URL', 'Kea 3 HTTP listener (no control agent).'], username: ['Username', 'Leave empty if the listener has no auth.'], presence_macs: ['Presence phones', 'MAC addresses, one per line: you count as home while one renews its lease. On iPhone, set Private Wi-Fi Address to Fixed for this network. Needs the lease_cmds hook.'], presence_grace_seconds: ['Presence grace (s)', 'Slack on top of half the lease lifetime before a quiet phone counts as away. A short lease for the phone makes away-detection faster.'] },
  reolink: { enabled: ['Overnight cameras', ''], host: ['NVR address', 'Host or IP of the NVR. Needs HTTPS (443) and push events (TCP 9000) from this server.'], username: ['NVR user', 'A dedicated account. reolink_aio needs admin rights; cybercommand never changes NVR settings.'], window_start: ['Window starts', 'Household time, HH:MM.'], window_end: ['Window ends', 'The daily report should run after this.'], cooldown_seconds: ['Cooldown (s)', 'At most one photo per camera this often.'], ai_types: ['NVR AI types', 'For cameras with on-board AI: people, vehicle, dog_cat.'], keep_days: ['Keep photos (days)', ''], dropped_keep_days: ['Keep false alarms (days)', 'Photos the detector rejected, kept for checking the filter.'], detector_model: ['Detector model', 'YOLOX-nano ONNX, baked into the image.'], detect_threshold: ['Threshold: vehicles, animals', 'Lower catches more, and more false alarms.'], person_threshold: ['Threshold: people', 'Stricter than the rest: night IR makes posts and shrubs look like people.'], motion_min_overlap: ['Motion overlap', 'Share of an object that must have changed since the reference frame. Keeps parked cars out.'], motion_whole_frame: ['Whole-frame change', 'Above this share of the picture changing (headlights, IR switch), compare positions instead of pixels.'], reference_minutes: ['Reference refresh (min)', 'How often each camera\'s quiet frame is retaken.'], interval_seconds: ['Health check every (s)', ''] },
  hive: { stale_minutes: ['Stale after (min)', 'WORKING bees with no event for this long show as STALE.'], reaped_linger_minutes: ['Show reaped for (min)', ''], max_shown: ['Bees on HUD', ''] },
  gateway: {
    merge_daily_limit: ['Merges per day', ''], treat_zero_minor_as_major: ['0.x minor counts as major', 'Semver: a 0.x minor bump may break things.'],
    allow_digest_updates: ['Allow digest-only updates', 'Image digest moved, tag unchanged.'], never_auto_merge: ['Never auto-merge', 'Images or packages always sent to you, whatever the bump (like renovate.json automerge: false). One per line.'], restart_cooldown_minutes: ['Restart cooldown (min)', 'Per stack.'],
    unhealthy_checks: ['Unhealthy checks before restart', 'Consecutive Portainer polls.'], startup_grace_seconds: ['Startup grace (s)', 'Never restart containers younger than this.'],
    deploy_window_seconds: ['Deploy window (s)', 'No restarts this soon after a deploy.'], excluded_stacks: ['Excluded stacks', 'Never auto-restarted (the orchestrator itself, Gitea, NPM, monitoring…).'],
    redeploy_owner: ['Who redeploys after a merge', 'Portainer GitOps polling, or this gateway.'], stack_paths: ['Repo path → stack', 'Links a merged file path to the stack it deploys.'],
  },
  agents: {
    enabled: ['Agents enabled', 'Off = no autonomous runs and no gateway writes from agents.'],
    chief_model: ['Chief model', 'Answers you and writes the brief.'], triage_model: ['Ops/Updates/Scribe model', 'Event-driven triage. Haiku 5.5 is the cheaper option if the budget bites.'],
    chief_effort: ['Chief effort', 'Typed chats and the brief.'], voice_model: ['Voice model', 'The Chief when you speak. Sonnet answers faster than Opus.'], voice_effort: ['Voice effort', 'Low keeps spoken replies fast.'], triage_effort: ['Triage effort', ''],
    daily_budget_usd: ['Daily budget (USD)', 'Agents go read-only once reached.'], budget_auto_refill: ['Auto-refill budget', 'On: when the cap is hit, add the refill amount by itself (up to the daily limit below), then email you and alert the HUD. Off: email you and wait for your approval in Requests.'], budget_refill_usd: ['Refill amount (USD)', 'Added to today\'s cap per refill, automatic or approved.'], budget_auto_refills_per_day: ['Automatic refills per day', 'After this many, the next refill needs your approval.'], voice_after_budget: ['Keep answering after budget', 'Chief keeps talking (costs money) once the cap is hit.'], reply_length: ['Reply length', 'terse: one sentence, two at most. brief: two or three. normal: up to a short paragraph. Also sets the morning brief.'],
    server_fallbacks: ['Server-side refusal fallback', 'Retries a declined request on Anthropic’s recommended model.'],
    ops_enabled: ['Ops agent', ''], updates_enabled: ['Updates agent', ''], scribe_enabled: ['Scribe agent', ''],
    brief_time: ['Build morning brief at', '24-hour HH:MM, local. The Chief gathers the day\u2019s data and writes the HUD brief. 705 or 7:05 is saved as 07:05.'], daily_note_time: ['Compile daily report at', '24-hour HH:MM, local. Scribe processes the last 24 hours of data points (incidents, merges, overnight cameras) into the report and emails it.'], max_tool_turns: ['Max tool turns per run', ''],
    pricing: ['Pricing (USD / million tokens)', 'input, output, cache read, cache write — used for the budget.'],
  },
  obsidian: {
    enabled: ['Vault enabled', ''], repo_url: ['Vault repo URL', 'HTTP clone URL on Gitea.'], branch: ['Branch', ''],
    git_username: ['Git username', 'Gitea account that owns the vault token.'], inbox_folder: ['Inbox folder', 'Agents only add new notes here.'],
    author_name: ['Commit author', ''], author_email: ['Commit email', ''],
  },
  graph: { enabled: ['Mail & calendar enabled', ''], client_id: ['App (client) ID', 'Public client app registration with device code flow allowed.'], scopes: ['Scopes', 'Read scopes. Mail.Send is added automatically for the report account only.'], report_account: ['Report account', 'Scribe emails daily and incident reports from this account to its own signed-in address.'] },
  icloud: { enabled: ['iCloud Calendar', ''], username: ['Apple ID', 'The email you sign in to iCloud with.'], url: ['CalDAV URL', 'Leave as caldav.icloud.com.'], calendars: ['Calendars', 'Names to read, one per line. Empty = every calendar, shared ones included.'], interval_seconds: ['Refresh every (s)', 'How often the local calendar cache re-reads iCloud. 300 = 5 minutes.'], days_ahead: ['Days to cache', 'How far ahead Friday can see. The HUD shows today and tomorrow.'], remind_minutes: ['Remind (min)', 'Heads-up this many minutes before leave-by (or the start, if no travel time): the HUD pins the calendar and Friday says it once.'], remind_email_daily_limit: ['Reminder emails / day', 'When you are away (phone off Wi-Fi) or no HUD heard her, Friday emails the reminder from the report account. Separate from the report limit.'] },
  voice: { enabled: ['Voice enabled', 'HUD connects its microphone to the voice service.'], url: ['Voice service URL', 'Pipecat service on arrstack.'] },
  media: { enabled: ['Sonarr & Radarr', ''], sonarr_url: ['Sonarr URL', ''], radarr_url: ['Radarr URL', ''], interval_seconds: ['Refresh every (s)', ''],
    sonarr_quality_profile: ['Sonarr quality profile', 'Name as shown in Sonarr. Empty = the first profile.'], sonarr_root_folder: ['Sonarr root folder', 'Path as shown in Sonarr. Empty = the first root folder.'],
    radarr_quality_profile: ['Radarr quality profile', 'Empty = the first profile.'], radarr_root_folder: ['Radarr root folder', 'Empty = the first root folder.'],
    search_on_add: ['Search when added', 'Start looking for the episodes or movie right away.'], add_daily_limit: ['Adds per day', 'Limit for titles added by the assistant (you are not limited).'],
    nzbget_enabled: ['NZBGet', 'Watch NZBGet, the download client for both apps.'], nzbget_url: ['NZBGet URL', 'JSON-RPC, usually port 6789.'], nzbget_username: ['NZBGet username', 'Settings → Security → ControlUsername.'],
    nzbget_stack: ['NZBGet stack', 'Portainer stack the watchdog restarts it in.'], nzbget_container: ['NZBGet container', 'The container the watchdog restarts when NZBGet is stuck.'], arr_stack: ['Sonarr/Radarr stack', 'Portainer stack the watchdog restarts Sonarr and Radarr in.'], sonarr_container: ['Sonarr container', 'Restarted when Sonarr stops answering or its downloads stay stuck.'], radarr_container: ['Radarr container', 'Restarted when Radarr stops answering or its downloads stay stuck.'],
    watch_polls: ['Polls before acting', 'An issue must show this many polls in a row, so one slow answer isn\u2019t a restart.'], fix_wait_seconds: ['Recovery wait (s)', 'After a restart, how long NZBGet and the apps get before you are told it didn\u2019t work.'],
    fix_cooldown_minutes: ['Restart cooldown (min)', 'At most one automatic restart of each container per this many minutes.'], fix_daily_limit: ['Restarts per day', 'Automatic restarts of each container; past this you are told instead.'], low_disk_gb: ['Low disk warning (GB)', 'Below this, NZBGet\u2019s free space is reported to you (a restart can\u2019t fix it).'], grab_guard_enabled: ['Repeat-grab guard', 'Stops a release Sonarr or Radarr keeps fetching (indexers such as NZBFinder ban accounts for it) and emails you.'], grab_guard_minutes: ['Guard check (min)', 'How often the guard reads Sonarr and Radarr\u2019s grab history.'], repeat_grab_limit: ['Repeat grabs', 'The same NZB downloaded this many times: Prowlarr switches that indexer off, and a release still queued is removed and blocklisted.'], repeat_grab_hours: ['Repeat window (h)', 'How far back grabs are counted.'], stuck_pending_minutes: ['Drop stuck after (min)', 'A download waiting on an unavailable download client this long is removed: every retry fetches its NZB again. 0 = never.'], stop_daily_limit: ['Stops per day', 'Most downloads the guard removes in a day; past this you are told instead.'] },
  jellyfin: { enabled: ['Jellyfin', ''], url: ['Jellyfin URL', ''], interval_seconds: ['Refresh every (s)', ''] },
  prowlarr: { enabled: ['Prowlarr', ''], url: ['Prowlarr URL', ''], interval_seconds: ['Refresh every (s)', ''], stats_days: ['Stats window (days)', 'Searches and grabs per indexer are counted over this many days.'], test_daily_limit: ['Indexer tests per day', 'Limit for tests started by the assistant (you are not limited).'] },
  weather: { enabled: ['Weather on the HUD', ''], units: ['Units', ''], interval_seconds: ['Refresh every (s)', 'Open-Meteo updates about every 15 minutes.'] },
  news: { in_daily_report: ['Headlines in daily report', 'The morning\u2019s top headlines from the first feed, in the 07:05 email. Titles and short summaries only, no links.'], report_headlines: ['Headlines in report', 'How many.'] },
  sports: { in_daily_report: ['Teams in daily report', 'Each of My teams: last result and next game, in the 07:05 email.'] },
  kuma: { enabled: ['Uptime Kuma', ''], url: ['Kuma URL', 'Base URL, without /metrics. Read with the API key below (HTTP Basic, empty user).'], verify_tls: ['Verify TLS', ''], interval_seconds: ['Poll every (s)', 'The webhook refreshes at once when a monitor changes; this is the fallback.'], ignore_monitors: ['Ignore monitors', 'Kuma monitor names to leave out, one per line.'], cert_warn_days: ['Certificate warning (days)', 'Warn this many days before a monitored site\u2019s TLS certificate expires.'] },
  hud: { subtitle: ['Subtitle', ''], left_screens: ['Left screens', 'What the left sidebar rotates through: Portainer environments, containers (busiest or pinned), and proxmox (guests from the Proxmox host). The orb always stays up.'], left_seconds: ['Left screen (s)', 'How long each left-sidebar screen stays up.'], right_screens: ['Right screens', 'What the right sidebar rotates through: recent (Recently added from Sonarr/Radarr) storage (Proxmox pools and NAS volumes) and folders (NAS folders by volume; needs the folder-sizes sidecar in deploy/nas) and calendar (iCloud, today and tomorrow; stays up during a reminder).'], right_seconds: ['Right screen (s)', 'How long each right-sidebar screen stays up.'], ticker_seconds: ['Footer rotation (s)', 'How long each status line stays up.'], motion_speed: ['Motion speed', 'Multiplier for every HUD animation: 1.0 is the original pace, 0.5 half speed. Breathing and heartbeat rates scale too.'], pulse_speed: ['Pulse speed', 'Extra multiplier for the orb\u2019s breathing and heartbeat only, on top of motion speed. Lower is slower.'], require_key: ['Require HUD key', 'HUD and its WebSocket need ?key=… in the URL.'], show_sample_badge_in_demo: ['Show SAMPLE DATA badge', ''] },
};
const SECRETS_FOR = {
  portainer: ['portainer_read_token', 'portainer_write_token'], gitea: ['gitea_read_token', 'gitea_write_token'], kea: ['kea_password'], reolink: ['reolink_password'],
  general: ['heartbeat_url'], kuma: ['kuma_api_key'], agents: ['anthropic_api_key'], obsidian: ['obsidian_token'], media: ['sonarr_api_key', 'radarr_api_key', 'nzbget_password'], jellyfin: ['jellyfin_api_key'], prowlarr: ['prowlarr_api_key'], research: ['serper_api_key'], news: ['gnews_api_key'], icloud: ['icloud_app_password'],
};
const GENERATED = ['hive_token', 'voice_token', 'hud_key'];

function defFor(section) {
  const s = STATE.schema, ref = s.properties[section].$ref || (s.properties[section].allOf || [{}])[0].$ref;
  return s.$defs[ref.split('/').pop()];
}
function resolve(prop) {
  if (prop.$ref) return STATE.schema.$defs[prop.$ref.split('/').pop()];
  return prop;
}

// ---------- generic section form ----------
function fieldInput(section, key, prop, value) {
  const p = resolve(prop), [label, help] = (META[section] || {})[key] || [key.replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase()), p.description || ''];
  const id = `f-${section}-${key}`;
  let input, wide = false;
  if (p.enum) {
    input = `<select id="${id}">${p.enum.map((o) => `<option ${o === value ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select>`;
  } else if (p.type === 'boolean') {
    return h(`<div class="field"><span>${esc(label)}</span><label class="toggle"><input type="checkbox" id="${id}" ${value ? 'checked' : ''}><i></i><small>${esc(help)}</small></label></div>`);
  } else if (p.type === 'integer' || p.type === 'number') {
    input = `<input id="${id}" type="number" step="${p.type === 'integer' ? 1 : 0.01}" value="${esc(value)}">`;
  } else if (p.type === 'array' && resolve(p.items || {}).enum) {
    const opts = resolve(p.items).enum;
    input = `<div class="row" id="${id}" data-multi>${opts.map((o) => `<label class="toggle" style="padding:0"><input type="checkbox" value="${esc(o)}" ${(value || []).includes(o) ? 'checked' : ''}><i></i><span>${esc(o)}</span></label>`).join('')}</div>`;
  } else if (p.type === 'array' && (p.items || {}).type === 'string') {
    input = `<textarea id="${id}" rows="3">${esc((value || []).join('\n'))}</textarea>`;
  } else if (p.type === 'object' && key === 'pricing') {
    wide = true;
    input = `<textarea id="${id}" rows="4">${esc(Object.entries(value || {}).map(([k, v]) => k + ' = ' + v.join(', ')).join('\n'))}</textarea>`;
  } else if (p.type === 'object') {
    wide = true;
    input = `<div class="kvrows" id="${id}">${Object.entries(value || {}).map(([k, v]) => kvRow(k, v)).join('')}<button type="button" class="btn small ghost" data-addrow>+ Add Row</button></div>`;
  } else if (typeof value === 'string' && (value.length > 60 || key.endsWith('_query'))) {
    wide = true;
    input = `<textarea id="${id}" rows="2">${esc(value)}</textarea>`;
  } else if (key.endsWith('_time') || key === 'window_start' || key === 'window_end') {
    input = `<input id="${id}" type="text" inputmode="numeric" maxlength="5" placeholder="HH:MM" value="${esc(value)}" data-hhmm>`;
  } else {
    input = `<input id="${id}" type="text" value="${esc(value)}">`;
  }
  const el = h(`<label class="field ${wide ? 'wide' : ''}"><span>${esc(label)} <b class="tmark" data-mark="${section}.${key}"></b></span>${input}${help ? `<small>${esc(help)}</small>` : ''}</label>`);
  const hm = el.querySelector('[data-hhmm]');
  if (hm) hm.addEventListener('blur', () => { hm.value = fmtHHMM(hm.value); });
  const add = el.querySelector('[data-addrow]');
  if (add) add.onclick = () => add.before(h(kvRow('', '')));
  el.addEventListener('click', (e) => { if (e.target.matches('[data-delrow]')) e.target.closest('.r').remove(); });
  return el;
}
// 705 / 0705 / 7:05 -> 07:05. Anything unparseable is left as typed so the server's error shows.
function fmtHHMM(v) {
  const s = String(v).trim().replace('.', ':');
  const m = s.includes(':') ? s.match(/^(\d{1,2}):(\d{2})$/) : s.match(/^(\d{1,2})(\d{2})$/);
  if (!m || +m[1] > 23 || +m[2] > 59) return v;
  return m[1].padStart(2, '0') + ':' + m[2];
}
const kvRow = (k, v) => `<div class="r"><input value="${esc(k)}" placeholder="path prefix"><input value="${esc(v)}" placeholder="stack"><button type="button" class="btn small ghost" data-delrow>×</button></div>`;

function readField(section, key, prop) {
  const p = resolve(prop), el = document.getElementById(`f-${section}-${key}`);
  if (!el) return undefined;
  if (p.type === 'boolean') return el.checked;
  if (p.enum) return el.value;
  if (p.type === 'integer') return parseInt(el.value, 10);
  if (p.type === 'number') return parseFloat(el.value);
  if (p.type === 'array' && el.dataset.multi !== undefined) return [...el.querySelectorAll('input:checked')].map((i) => i.value);
  if (p.type === 'array') return el.value.split('\n').map((s) => s.trim()).filter(Boolean);
  if (p.type === 'object' && key === 'pricing') {
    const out = {};
    el.value.split('\n').forEach((line) => { const [k, v] = line.split('='); if (k && v) out[k.trim()] = v.split(',').map((x) => parseFloat(x)); });
    return out;
  }
  if (p.type === 'object') {
    const out = {};
    el.querySelectorAll('.r').forEach((r) => { const [a, b] = r.querySelectorAll('input'); if (a.value.trim()) out[a.value.trim()] = b.value.trim(); });
    return out;
  }
  if (el.dataset.hhmm !== undefined) return fmtHHMM(el.value);
  return el.value;
}

// groups: [[heading, help, [keys]], ...] splits the fields under sub-headings. Any field
// not named in a group lands in a final "Other" group, so nothing silently disappears.
// Every testable card gets both: Test (what's saved now) and Save & Test (this card,
// including any password typed into it, then the test).
function testButtons(actions, target, out, save) {
  const t = h(`<button class="btn ghost" title="Tests the saved settings without saving this card">Test</button>`);
  t.onclick = () => runTest(t, target, out);
  const st = h(`<button class="btn ghost" title="Saves this card, including a typed password, then tests it">Save &amp; Test</button>`);
  st.onclick = async () => {
    const ok = await act(st, async () => { await save(); return true; });
    if (ok) runTest(st, target, out);
  };
  actions.append(t, st);
}

function sectionCard(section, title, sub, { skip = [], extra = null, test = null, groups = null } = {}) {
  const def = defFor(section), values = STATE.config[section];
  const card = h(`<div class="card" data-key="${section}"><h2>${esc(title)}</h2>${sub ? `<p class="muted">${sub}</p>` : ''}<div class="form"></div><div class="secrets"></div><div class="actions"></div><div class="test-out"></div></div>`);
  const form = card.querySelector('.form');
  const keys = Object.keys(def.properties).filter((k) => !skip.includes(k));
  if (groups) {
    form.className = 'groups';
    const named = new Set(groups.flatMap((g) => g[2]));
    const rest = keys.filter((k) => !named.has(k));
    [...groups, ...(rest.length ? [['Other', '', rest]] : [])].forEach(([head, help, gk]) => {
      const g = h(`<section class="grp"><h3>${esc(head)}</h3>${help ? `<p class="muted grp-help">${esc(help)}</p>` : ''}<div class="form"></div></section>`);
      gk.filter((k) => keys.includes(k)).forEach((k) => g.querySelector('.form').append(fieldInput(section, k, def.properties[k], values[k])));
      form.append(g);
    });
  } else {
    keys.forEach((k) => form.append(fieldInput(section, k, def.properties[k], values[k])));
  }
  const secrets = SECRETS_FOR[section] || [];
  if (secrets.length) {
    const box = card.querySelector('.secrets');
    box.append(h('<h3>Credentials</h3>'));
    const f = h('<div class="form"></div>'); secrets.forEach((n) => f.append(secretField(n))); box.append(f);
  }
  if (extra) card.querySelector('.secrets').append(extra);
  const actions = card.querySelector('.actions');
  const saveFields = async () => {
    for (const f of [...card.querySelectorAll('.secrets .field')]) if (f.saveTyped) await f.saveTyped();
    const data = {};
    Object.entries(def.properties).forEach(([k, prop]) => { if (!skip.includes(k)) { const v = readField(section, k, prop); if (v !== undefined) data[k] = v; } });
    const before = STATE.config[section];
    const r = await put('/api/config/' + section, data);
    STATE.config = r.config;
    Object.keys(r.config[section]).forEach((k) => { if (JSON.stringify(r.config[section][k]) !== JSON.stringify(before[k])) forgetMark(section + '.' + k); });
    applyMarks(card);
    if (card.refreshSummary) card.refreshSummary();
  };
  if (test) testButtons(actions, test, card.querySelector('.test-out'), saveFields);
  const save = h('<button class="btn primary">Save</button>');
  save.onclick = () => act(save, saveFields, title + ' saved');
  actions.append(save);
  return card;
}

function secretField(name) {
  const s = STATE.secrets[name] || { label: name, set: false };
  // Who made the last change, and from where (every change is logged with both).
  const by = s.by ? ` by ${esc(s.by)}${s.via ? ' (' + esc(s.via) + ')' : ''}` : '';
  const saved = ['set', 'restore', 'baseline'].includes(s.op);
  const state = s.set
    ? 'Stored encrypted · updated ' + ago(s.updated) + by
    : saved ? `Missing: last saved${by} ${ago(s.changed)}, with no record of it being removed` : 'Not set' + (s.op === 'clear' ? ' · cleared' + by + ' ' + ago(s.changed) : '');
  const el = h(`<div class="field"><span>${esc(tc(s.label))} <b class="tmark" data-mark="${name}"></b></span><div class="secret">
    <input type="password" placeholder="${s.set ? '•••••••• (set — type to replace)' : 'not set'}" autocomplete="off">
    <button class="btn small">Save</button>${s.set ? '<button class="btn small ghost" data-clear>Clear</button>' : ''}</div>
    <small class="state ${s.set ? 'set' : saved ? 'bad' : ''}">${state}${name === 'anthropic_api_key' && STATE.anthropicFromEnv ? ' · also provided by environment' : ''}</small>
</div>`);
  const input = el.querySelector('input');
  const after = (r) => { STATE.secrets = r.secrets; forgetMark(name); el.replaceWith(secretField(name)); document.querySelectorAll('.card.cx').forEach((c) => c.refreshSummary && c.refreshSummary()); };
  // The card's own Save (and Save & Test) call this too, so a typed password is never left unsaved.
  el.saveTyped = async () => { if (input.value.trim()) after(await put('/api/secrets/' + name, { value: input.value })); };
  el.querySelector('button').onclick = (e) => act(e.target, async () => {
    if (!input.value.trim()) throw new Error('Type a value first');
    await el.saveTyped();
  }, 'Saved');
  const clr = el.querySelector('[data-clear]');
  if (clr) clr.onclick = (e) => { if (confirm('Clear ' + s.label + '?')) act(e.target, async () => after(await api('/api/secrets/' + name, { method: 'DELETE' })), 'Cleared'); };
  return el;
}

function generatedToken(name, help) {
  const s = STATE.secrets[name] || {};
  const el = h(`<div class="field"><span>${esc(tc(s.label || name))}</span><div class="secret"><input type="password" readonly value="••••••••••••••••"><button class="btn small" data-show>Reveal</button><button class="btn small ghost" data-copy>Copy</button><button class="btn small ghost" data-regen>Regenerate</button></div><small>${esc(help || '')}</small></div>`);
  const input = el.querySelector('input');
  const fetchVal = async () => (await api('/api/secrets/' + name + '/reveal')).value;
  el.querySelector('[data-show]').onclick = async (e) => { if (input.type === 'password') { input.value = await fetchVal(); input.type = 'text'; e.target.textContent = 'Hide'; } else { input.type = 'password'; input.value = '••••••••••••••••'; e.target.textContent = 'Reveal'; } };
  el.querySelector('[data-copy]').onclick = async () => { await navigator.clipboard.writeText(await fetchVal()); toast('Copied', 'ok'); };
  el.querySelector('[data-regen]').onclick = (e) => { if (confirm('Regenerate? Clients using the old token stop working.')) act(e.target, async () => { const r = await post('/api/secrets/' + name + '/regenerate'); input.type = 'text'; input.value = r.value; }, 'Regenerated'); };
  return el;
}

// ---------- credential check marks ----------
// Each test reports per credential; the newest result for a field wins.
function markFor(name) {
  let best = null;
  Object.values(STATE.tests || {}).forEach((t) => {
    const f = (t.fields || {})[name];
    if (f && (!best || t.ts > best.ts)) best = { ...f, ts: t.ts };
  });
  return best;
}
function applyMarks(root = document) {
  root.querySelectorAll('[data-mark]').forEach((el) => {
    const m = markFor(el.dataset.mark);
    const cls = m ? 'tmark ' + (m.ok ? 'ok' : 'bad') : 'tmark';
    const text = m ? (m.ok ? '✓' : '✗') : '';
    // Write only on change: the observer below fires on every DOM write.
    if (el.className !== cls) el.className = cls;
    if (el.textContent !== text) el.textContent = text;
    if (m) el.title = (m.ok ? 'Worked when tested ' : 'Failed when tested ') + ago(m.ts) + (m.error ? '\n' + m.error : '');
  });
}
function forgetMark(name) {
  Object.values(STATE.tests || {}).forEach((t) => { if (t.fields) delete t.fields[name]; });
}
// Any element added later (a re-rendered secret field) gets its mark on the next frame.
let markPending = false;
new MutationObserver(() => {
  if (markPending) return;
  markPending = true;
  requestAnimationFrame(() => { markPending = false; applyMarks(); });
}).observe(document.body, { childList: true, subtree: true });

async function runTest(btn, target, out) {
  out.innerHTML = '';
  const r = await act(btn, () => post('/api/test/' + target));
  if (!r) return;
  STATE.tests = STATE.tests || {};
  STATE.tests[target] = { ok: r.ok, ts: Date.now() / 1000, fields: r.fields || {} };
  applyMarks();
  document.querySelectorAll('.card.cx').forEach((c) => c.refreshSummary && c.refreshSummary());
  if (r.checks) {
    // One line per check, each in its own colour: green passed, red failed, grey skipped.
    const box = h(`<div class="result checks ${r.ok ? 'ok' : 'bad'}"></div>`);
    const line = (cls, text) => { const d = h(`<div class="chk ${cls}"></div>`); d.textContent = text; box.append(d); };
    const failed = r.checks.filter((c) => c.ok === false).length;
    line(r.ok ? 'ok' : 'bad', (r.ok ? '✓ All checks passed in ' : `✗ ${failed} check${failed === 1 ? '' : 's'} failed in `) + r.ms + ' ms');
    r.checks.forEach((c) => line(c.ok === true ? 'ok' : c.ok === false ? 'bad' : 'skip', `${c.mark} ${c.name}: ${c.detail}`));
    out.append(box);
    return;
  }
  out.append(h(`<div class="result ${r.ok ? 'ok' : 'bad'}"></div>`));
  out.firstChild.textContent = r.ok ? '✓ OK in ' + r.ms + ' ms\n' + JSON.stringify(r.summary, null, 2) : '✗ ' + r.error;
}

// ---------- collapsible cards ----------
// Every settings card collapses to its header; the header then summarises what is
// set, right-aligned. Open/closed is remembered per card in this browser.
const host = (u) => { try { return new URL(u).host; } catch (_) { return u || '—'; } };
const onOff = (v) => [v ? 'ON' : 'OFF', v ? 'ok' : ''];
// Credential chip: ✓/✗ only once a test has said so; otherwise just whether it's filled in.
const tok = (name, label) => {
  const l = label || 'token';
  if (!STATE.secrets[name]?.set) return [l + ' missing', 'warn'];
  const m = markFor(name);
  if (!m) return [l + ' set · untested'];
  return [l + (m.ok ? ' ✓' : ' ✗'), m.ok ? 'ok' : 'bad'];
};
const MODE_CLS = { off: 'bad', propose: 'accent', execute: 'ok' };
const SUMMARY = {
  portainer: (c) => [[c.environments.length + ' envs'], tok('portainer_read_token', 'read'), tok('portainer_write_token', 'write')],
  prometheus: (c) => [[c.interval_seconds + ' s'], [c.network_capacity_mbps + ' Mbps link']],
  kuma: (c) => { const d = STATE.snap?.kuma; return [onOff(c.enabled), [host(c.url)], tok('kuma_api_key', 'key'), ...(d ? [[d.up + '/' + d.total + ' up', d.down ? 'bad' : '']] : [])]; },
  gitea: (c) => [[c.allow_merge_without_ci ? 'no-CI merges ON' : 'CI required', c.allow_merge_without_ci ? 'warn' : 'ok'], tok('gitea_read_token', 'read'), tok('gitea_write_token', 'write')],
  kea: (c) => [c.username ? tok('kea_password', 'auth') : ['no auth']],
  reolink: (c) => [onOff(c.enabled), [c.window_start + '\u2013' + c.window_end], tok('reolink_password', 'password')],
  hive: (c) => [onOff(c.enabled), ['stale after ' + c.stale_minutes + ' min'], ['show ' + c.max_shown], tok('hive_token')],
  modes: () => { const g = STATE.config.gateway; return [['merge', 'merge_mode'], ['restart', 'restart_mode'], ['redeploy', 'redeploy_mode'], ['notes', 'note_mode'], ['media', 'media_mode'], ['indexers', 'prowlarr_mode'], ['renovate', 'renovate_mode'], ['downloads', 'download_fix_mode']].map(([l, k]) => [l + ' ' + g[k].toUpperCase(), MODE_CLS[g[k]]]); },
  gateway: (c) => [[c.merge_daily_limit + ' merges/day'], [c.unhealthy_checks + ' bad checks'], [c.restart_cooldown_minutes + ' min cooldown'], [c.excluded_stacks.length + ' excluded'], [c.never_auto_merge.length + ' never-merge'], ['redeploy: ' + c.redeploy_owner]],
  agents: (c) => [onOff(c.enabled), ['chief ' + c.chief_model.replace('claude-', '')], ['voice ' + (c.voice_model || '').replace('claude-', '')], ['triage ' + c.triage_model.replace('claude-', '')], ['$' + Number(c.daily_budget_usd).toFixed(2) + '/day'], [c.budget_auto_refill ? 'refill auto +$' + Number(c.budget_refill_usd).toFixed(2) : 'refill asks you'], tok('anthropic_api_key', 'key')],
  chat: () => [['same path as voice']],
  run: () => [['one-off task']],
  obsidian: (c) => [onOff(c.enabled), [c.inbox_folder.split('/').pop()], tok('obsidian_token')],
  graph: (c) => [onOff(c.enabled), [c.client_id ? 'app registered' : 'no app id', c.client_id ? '' : 'warn'], [c.accounts.length + ' accounts']],
  icloud: (c) => [onOff(c.enabled), [c.username || 'no Apple ID', c.username ? '' : 'warn'], tok('icloud_app_password', 'password'), [c.calendars.length ? c.calendars.length + ' calendars' : 'all calendars']],
  voice: (c) => [onOff(c.enabled), tok('voice_token')],
  voicepicker: () => { const v = STATE.config.voice; const p = VOICE_PRESETS.find((x) => x[0] === v.tts_voice); return [[(p ? p[1].split(' — ')[0] : v.tts_voice)], [Number(v.tts_speed).toFixed(2) + '×']]; },
  general: (c) => [[c.assistant_name], [c.owner_name], [c.timezone], STATE.demoForced ? ['demo FORCED by env', 'warn'] : [c.demo_mode ? 'demo ON' : 'live data', c.demo_mode ? 'warn' : 'ok']],
  jellyfin: (c) => [onOff(c.enabled), tok('jellyfin_api_key', 'key')],
  prowlarr: (c) => [onOff(c.enabled), tok('prowlarr_api_key', 'key'), [c.test_daily_limit + ' tests/day']],
  media: (c) => [onOff(c.enabled), tok('sonarr_api_key', 'Sonarr'), tok('radarr_api_key', 'Radarr'), c.nzbget_enabled ? tok('nzbget_password', 'NZBGet') : ['NZBGet off', 'warn'], [c.add_daily_limit + ' adds/day']],
  devices: (c) => [onOff(c.enabled), [c.left.label + ': ' + c.left.kind], [c.right.label + ': ' + c.right.kind], ...(c.left.kind === 'proxmox' || c.right.kind === 'proxmox' ? [tok('proxmox_token_secret', 'Proxmox')] : [])],
  news: (c) => [onOff(c.enabled), ...(c.in_daily_report ? [['in report']] : []), [c.podcast_feed ? 'news podcast' : 'no podcast', c.podcast_feed ? '' : 'warn'], [c.feeds.length + (c.feeds.length === 1 ? ' feed' : ' feeds')], c.gnews_enabled ? tok('gnews_api_key', 'GNews') : ['GNews off']],
  sports: (c) => [onOff(c.enabled), ...(c.in_daily_report ? [['in report']] : []), [c.my_teams.join(', ') || 'no teams', c.my_teams.length ? '' : 'warn'], [c.leagues.join(' · ').toUpperCase()], ['ESPN']],
  research: (c) => [c.serper_enabled ? tok('serper_api_key', 'Serper') : ['Serper off', c.anthropic_search ? '' : 'warn'], [c.anthropic_search ? 'Anthropic search ON' : 'Anthropic search off', c.anthropic_search ? 'accent' : ''], [c.max_searches_per_run + ' searches/question']],
  weather: (c) => [onOff(c.enabled), [c.place || 'no place set', c.place ? '' : 'warn'], [c.units === 'fahrenheit' ? '°F' : '°C']],
  containers: () => { const n = STATE.config.hud.containers_selected.length; return [[n ? n + ' pinned' : 'busiest, automatic', n ? 'accent' : '']]; },
  maintenance: (c) => [onOff(c.enabled), [c.tasks.length + (c.tasks.length === 1 ? ' task' : ' tasks')], ...((STATE.maint || []).filter((t) => t.days_left <= 0).length ? [[(STATE.maint || []).filter((t) => t.days_left <= 0).length + ' due', 'warn']] : [])],
  hud: (c) => [['left: ' + c.left_screens.join(' · ')], [c.left_seconds + ' s each'], ['right: ' + c.right_screens.join(' · ')], ['motion ' + c.motion_speed + '×'], ['pulse ' + c.pulse_speed + '×'], [c.require_key ? 'key required' : 'no key', c.require_key ? 'ok' : '']],
  password: () => [['change password']],
  spend: () => [['history']],
};

// Cards whose config has no `enabled` switch: when do they count as "on" (green chips)?
// Action modes already colours each chip itself (off red, propose blue, execute green).
const CARD_ON = {
  research: (c) => (c.serper_enabled && !!STATE.secrets.serper_api_key?.set) || c.anthropic_search,
  general: (c) => !c.demo_mode && !STATE.demoForced,
  gateway: () => true,
  hud: () => true,
  containers: () => true,
  voicepicker: () => !!STATE.config.voice?.enabled,
  // Action cards: always available, so their chips are green like any running service.
  chat: () => true,
  run: () => true,
  password: () => true,
  spend: () => true,
};
function cardIsOn(key, c) {
  if (c && typeof c.enabled === 'boolean') return c.enabled;
  const fn = CARD_ON[key];
  try { return fn ? !!fn(c || {}) : false; } catch (_) { return false; }
}

function makeCollapsible(card) {
  const key = card.dataset.key, h2 = card.querySelector('h2');
  if (!h2 || card.classList.contains('cx')) return;
  card.classList.add('cx');
  const title = [...h2.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join('').trim();
  const extras = [...h2.children];
  h2.innerHTML = `<span class="cx-title"><i class="chev">▸</i>${esc(title)}</span><span class="cx-sum"></span>`;
  extras.forEach((el) => h2.append(el));
  card.refreshSummary = () => {
    const fn = SUMMARY[key], c = STATE.config[key];
    let items = [];
    try { items = fn ? fn(c) : []; } catch (_) { items = []; }
    // A service that's switched on shows its neutral chips green; warnings and failures keep their colour.
    const on = cardIsOn(key, c);
    // The ENABLED/OFF pill follows the saved config too, not just the value at page load.
    const pill = h2.querySelector('[data-en-pill]');
    if (pill) { pill.textContent = on ? 'ENABLED' : 'OFF'; pill.className = 'pill ' + (on ? 'ok' : ''); }
    h2.querySelector('.cx-sum').innerHTML = items.map(([t, cls]) => `<span class="sum-chip ${(on && (!cls || cls === 'accent')) ? 'ok' : (cls || '')}">${esc(t)}</span>`).join('');
  };
  card.refreshSummary();
  let open = false;
  try { open = localStorage.getItem('cnx:' + key) === '1'; } catch (_) { /* storage blocked: start collapsed */ }
  card.classList.toggle('collapsed', !open);
  h2.addEventListener('click', (e) => {
    if (e.target.closest('button, a, input, select')) return;
    const nowOpen = card.classList.toggle('collapsed') === false;
    try { localStorage.setItem('cnx:' + key, nowOpen ? '1' : '0'); } catch (_) { /* ignore */ }
  });
}
// Expanders sort A-Z by title. Cards are only reordered among siblings, at the spot the
// first one held, so anything that isn't an expander (Live status, the bar) stays put.
function sortCards(cards) {
  const byParent = new Map();
  cards.forEach((c) => { if (!byParent.has(c.parentNode)) byParent.set(c.parentNode, []); byParent.get(c.parentNode).push(c); });
  const title = (c) => (c.querySelector('.cx-title')?.textContent || c.querySelector('h2')?.textContent || '').trim();
  byParent.forEach((group, parent) => {
    const anchor = document.createComment('cx'); parent.insertBefore(anchor, group[0]);
    group.sort((a, b) => title(a).localeCompare(title(b), undefined, { sensitivity: 'base' }))
      .forEach((c) => parent.insertBefore(c, anchor));
    anchor.remove();
  });
}
const COLLAPSIBLE_PAGES = ['sources', 'agents', 'integrations', 'system'];
// Old addresses that moved, so bookmarks and email links still land somewhere sensible.
const MOVED_PAGES = { gateway: 'agents' };

// ---------- pages ----------
const PAGES = [
  ['overview', 'Overview', 'Live state, kill switch and budget'],
  // Ids stay 'requests' and 'audit': report and incident emails link to /config#requests.
  ['requests', 'Action Needed', 'Alerts and decisions waiting for you'],
  ['audit', 'Activity Log', 'Everything the agents, the gateway and you did'],
  ['sources', 'Data Sources', 'Portainer, Prometheus, Gitea, KeaNexus and the hive'],
  ['agents', 'Agents & Actions', 'Models, budget and schedules; what agents may do — and a console to the Chief'],
  ['reminders', 'Reminders', 'Recurring homelab and household maintenance'],
  ['integrations', 'Integrations', 'Obsidian vault, Microsoft mail & calendar, voice'],
  ['system', 'HUD & System', 'Identity, HUD access, tokens and password'],
];

function hashPage() {
  const [raw, card] = location.hash.slice(1).split('/');
  return { id: MOVED_PAGES[raw] || raw || 'overview', card: card || '' };
}

function nav() {
  const cur = hashPage().id, pending = (STATE.snap?.requests?.pending || 0) + (STATE.snap?.alerts?.length || 0);
  $('#nav').innerHTML = PAGES.map(([id, t]) => `<a href="#${id}" class="${id === cur ? 'on' : ''}">${t}${id === 'requests' && pending ? `<span class="badge">${pending}</span>` : ''}</a>`).join('');
}

async function route() {
  const { id, card: focus } = hashPage();
  const page = PAGES.find((p) => p[0] === id) || PAGES[0];
  $('#page-title').textContent = page[1]; $('#page-sub').textContent = page[2];
  nav();
  const root = $('#page'); root.innerHTML = '';
  try { await RENDER[page[0]](root); } catch (e) { root.append(h(`<div class="card"><p class="err">${esc(e.message)}</p></div>`)); }
  titleCaseHeadings(root);
  if (COLLAPSIBLE_PAGES.includes(page[0])) {
    const cards = [...root.querySelectorAll('.card[data-key]')];
    cards.forEach(makeCollapsible);
    sortCards(cards);
    const bar = h('<div class="row cx-bar"><div class="spacer"></div><button class="btn ghost small">Expand All</button><button class="btn ghost small">Collapse All</button></div>');
    const [ex, co] = bar.querySelectorAll('button');
    const setAll = (open) => cards.forEach((c) => { c.classList.toggle('collapsed', !open); try { localStorage.setItem('cnx:' + c.dataset.key, open ? '1' : '0'); } catch (_) { /* ignore */ } });
    ex.onclick = () => setAll(true); co.onclick = () => setAll(false);
    root.prepend(bar);
  }
  focusCard(focus);
}

const RENDER = {};

// Live alerts: which app, the whole message, what to do, and a link to the app that fixes
// it. Links come from the server's config, never from issue text. Overview and Action Needed.
// A row whose fix is in a console card (goto) is clickable and opens that card.
// Acknowledge quiets an alert (card, badge, orb, heartbeat) until it clears; the acked
// ones are listed apart on Action Needed with Restore. If one clears and comes back, it
// alerts again (alertacks.py).
const GOTO_OK = /^[a-z_]+$/;
function alertsCard(alerts, { acked = false } = {}) {
  const gotoHash = (a) => (a.goto && GOTO_OK.test(a.goto.page) && GOTO_OK.test(a.goto.card) ? `#${a.goto.page}/${a.goto.card}` : '');
  const head = acked
    ? `<h2>Acknowledged <span class="pill">${alerts.length}</span></h2><p class="muted">Quiet until they clear. If one clears and comes back, it alerts again.</p>`
    : `<h2>Alerts <span class="pill ok">${alerts.length}</span></h2>`;
  const card = h(`<div class="card alerts-card${acked ? ' acked' : ''}">${head}
    ${alerts.map((a, n) => { const go = gotoHash(a); return `<div class="alert-row${go ? ' go' : ''}" data-n="${n}"${go ? ` data-goto="${go}" title="Open where to fix it"` : ''}><div class="alert-text"><span class="pill ok">${esc(a.app)}</span> ${go ? `<a class="go-link" href="${go}">${esc(a.message)} <span class="go-arrow">→</span></a>` : esc(a.message)}
      ${a.todo && !acked ? `<div class="muted">${esc(a.todo)}</div>` : ''}</div>
      <div class="alert-btns">${a.link && isWebUrl(a.link.url) ? `<a class="btn small primary" href="${esc(a.link.url)}" target="_blank" rel="noopener">${esc(a.link.label)} ↗</a>` : ''}
      ${a.id ? (acked ? '<button class="btn small ghost" data-unack title="Put it back on the Alerts card">Restore</button>' : '<button class="btn small ghost" data-ack title="I know about it: stop alerting until it clears">Acknowledge</button>') : ''}</div></div>`; }).join('')}</div>`);
  card.querySelectorAll('.alert-row[data-goto]').forEach((row) => {
    const go = () => { if (location.hash === row.dataset.goto) route(); else location.hash = row.dataset.goto; };
    // The message is a real link (keyboard, screen readers); the rest of the row is a
    // bigger mouse target. Same hash again (already there): route() re-focuses the card.
    row.addEventListener('click', (e) => {
      const l = e.target.closest('a, button');
      if (l && !l.classList.contains('go-link')) return;
      e.preventDefault(); go();
    });
  });
  card.querySelectorAll('[data-ack], [data-unack]').forEach((b) => {
    const a = alerts[+b.closest('.alert-row').dataset.n];
    b.onclick = () => act(b, async () => {
      await post(b.hasAttribute('data-ack') ? '/api/alerts/ack' : '/api/alerts/unack', { id: a.id });
      await refresh(); await route();
    }, b.hasAttribute('data-ack') ? 'Acknowledged: quiet until it clears' : 'Restored');
  });
  return card;
}

// #page/card: open that card (expanded), scroll to it and flash it.
function focusCard(key) {
  const card = key && document.querySelector(`#page .card[data-key="${CSS.escape(key)}"]`);
  if (!card) return;
  card.classList.remove('collapsed');
  try { localStorage.setItem('cnx:' + key, '1'); } catch (_) { /* ignore */ }
  card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  card.classList.remove('flash'); void card.offsetWidth; card.classList.add('flash');
}

RENDER.overview = async (root) => {
  const s = STATE.snap, st = await api('/api/agents/status'), sp = await api('/api/spend');
  const moodCls = s.mood === 'alert' ? 'warn' : s.mood === 'busy' ? 'accent' : 'ok';
  if ((s.alerts || []).length) root.append(alertsCard(s.alerts));
  const grid = h('<div class="grid"></div>');
  grid.append(h(`<div class="card"><h2>Status <span class="pill ${moodCls}">${esc(s.mood.toUpperCase())}</span></h2>
    <div class="big">${esc(s.status)}</div><p class="muted">${esc((s.mood_reasons || []).join(' · ') || 'Nothing needs attention.')}</p>
    <dl class="kv" style="margin-top:12px"><dt>Services</dt><dd>${s.services.up}/${s.services.total} up</dd><dt>Renovate</dt><dd>${s.renovate.pending} open · ${s.renovate.majors} need review</dd>
    <dt>KeaNexus leases</dt><dd>${s.leases ?? '—'}</dd><dt>Hive</dt><dd>${s.bees.filter((b) => b.state === 'WORKING').length} working · ${s.bees.length} shown</dd></dl></div>`));

  const kill = s.killswitch.tripped;
  const kc = h(`<div class="card"><h2>Kill switch <span class="pill ${kill ? 'bad' : 'ok'}">${kill ? 'STOOD DOWN' : 'ARMED'}</span></h2>
    <p class="muted">${kill ? `Agents are read-only since ${esc(s.killswitch.ts || '')} (by ${esc(s.killswitch.by || '?')}). Re-arming is console-only.` : 'Anyone at the HUD — button or "stand down" by voice — can drop every agent to read-only. Only you can re-arm here.'}</p>
    <div class="row">${kill ? '<button class="btn ok" data-rearm>Re-arm Agents</button>' : '<button class="btn bad" data-stand>Stand Down Now</button>'}</div>
    <h3>Autonomous runs</h3><p class="muted" style="margin:0">${st.blocked ? 'Paused: ' + esc(st.blocked) : 'Running on events and schedules.'}${!st.llm && STATE.snap.demo ? ' The demo autopilot acts on events instead.' : ''}</p></div>`);
  const rb = kc.querySelector('[data-rearm]'), sb = kc.querySelector('[data-stand]');
  if (rb) rb.onclick = () => act(rb, () => post('/api/killswitch/rearm'), 'Re-armed').then(refresh);
  if (sb) sb.onclick = () => act(sb, () => post('/api/killswitch/stand-down', { source: 'console' }), 'Stood down').then(refresh);
  grid.append(kc);

  const pct = Math.min(100, (sp.total / sp.budget) * 100);
  // Month-to-date and yesterday sit under today's bar, so a jump is visible at a glance.
  const mtd = `<div class="muted" style="margin:-4px 0 10px">Month to date <b>$${(sp.month || 0).toFixed(2)}</b> · Yesterday $${(sp.yesterday || 0).toFixed(3)}</div>`;
  // Refills raise today's cap; list them so the bigger number explains itself.
  const refilled = (sp.refills || []).map((r) => `+$${r.usd.toFixed(2)} ${r.by === 'auto' ? 'auto' : 'by ' + esc(r.by)}`).join(', ');
  const mtdLine = mtd + (refilled ? `<div class="muted" style="margin:-6px 0 10px">Refilled today: ${refilled} (base $${sp.base_budget.toFixed(2)})</div>` : '');
  grid.append(h(`<div class="card"><h2>Claude spend today</h2><div class="big">$${sp.total.toFixed(3)} <span class="muted" style="font-size:16px">of $${sp.budget.toFixed(2)}</span></div>
    <div class="bar" style="margin:10px 0"><div style="width:${pct}%;background:${pct >= 100 ? 'var(--bad)' : pct > 75 ? 'var(--warn)' : 'var(--accent)'}"></div></div>${mtdLine}
    <div class="tbl-wrap"><table><tr><th>Agent</th><th>Model</th><th>Calls</th><th>USD</th></tr>${sp.breakdown.map((b) => `<tr><td>${esc(b.agent)}</td><td class="mono">${esc(b.model)}</td><td>${b.calls}</td><td>$${b.usd.toFixed(4)}</td></tr>`).join('') || '<tr><td colspan="4" class="muted">No calls today.</td></tr>'}</table></div></div>`));
  root.append(grid);


  const brief = h(`<div class="card" style="margin-top:16px"><h2>Morning brief <button class="btn small ghost">Regenerate</button></h2>
    <p style="margin:6px 0 2px;color:var(--accent)" class="mono">${esc(s.brief.greeting)}</p><p style="font-size:16px;margin:0">${esc(s.brief.text)}</p><p class="muted">Generated ${s.brief.ts ? esc(fmtIso(s.brief.ts)) + (s.brief.age_s != null ? ' · ' + ago(Date.now() / 1000 - s.brief.age_s) : '') : 'never'}</p></div>`);
  brief.querySelector('button').onclick = (e) => act(e.target, () => post('/api/brief/regenerate'), 'Brief regenerated').then(refresh).then(route);
  root.append(brief);
};

// One request: its detail, links and Approve/Deny (or Mark Done/Skip for chores).
function requestCard(r, redraw) {
  const d = r.detail || {};
  const changes = (d.changes || []).map((c) => `<tr><td class="mono">${esc(c.old || '')}</td><td class="mono">${esc(c.new || '')}</td><td>${esc(c.bump)}</td></tr>`).join('');
  const card = h(`<div class="card"><h2>${esc(r.title)} <span class="pill ${r.status === 'pending' ? 'warn' : r.status === 'approved' ? 'ok' : ''}">${esc(r.status.toUpperCase())}</span></h2>
    <p class="muted">#${r.id} · ${esc(r.kind)} · opened ${fmtTime(r.ts)}${r.resolved_by ? ' · ' + esc(r.status) + ' by ' + esc(r.resolved_by) + ' ' + fmtTime(r.resolved_ts) : ''}</p>
    ${d.text ? `<p>${esc(d.text)}</p>` : ''}${isWebUrl(d.url) ? `<p><a href="${esc(d.url)}" target="_blank" rel="noopener">Open in Gitea ↗</a></p>` : ''}
    ${(r.links || []).length ? `<div class="row">${r.links.filter((l) => isWebUrl(l.url)).map((l) => `<a class="btn small ghost" href="${esc(l.url)}" target="_blank" rel="noopener">Open ${esc(l.label)} ↗</a>`).join('')}</div>` : ''}
    ${changes ? `<div class="tbl-wrap"><table><tr><th>From</th><th>To</th><th>Bump</th></tr>${changes}</table></div>` : ''}
    ${d.containers ? `<p class="mono">containers: ${esc(d.containers.join(', '))}</p>` : ''}
    ${r.result ? `<div class="result">${esc(r.result)}</div>` : ''}
    ${r.status === 'pending' ? (r.kind === 'maintenance' ? `<div class="actions"><button class="btn ghost" data-deny title="Restart the clock without doing it">Skip</button><button class="btn ok" data-ok>Mark Done</button></div>` : `<div class="actions"><button class="btn ghost" data-deny>Deny</button><button class="btn ok" data-ok>${r.action ? 'Approve & ' + esc(tc(r.action.action.replace(/_/g, ' '))) : 'Acknowledge'}</button></div>`) : ''}</div>`);
  const ok = card.querySelector('[data-ok]'), deny = card.querySelector('[data-deny]');
  if (ok) ok.onclick = () => act(ok, async () => { const res = await post(`/api/requests/${r.id}/approve`); toast(res.message, res.status === 'executed' ? 'ok' : 'bad'); await refresh(); redraw(); });
  if (deny) deny.onclick = () => act(deny, async () => { await post(`/api/requests/${r.id}/deny`); await refresh(); redraw(); }, 'Denied');
  return card;
}

RENDER.requests = async (root) => {
  // Everything waiting on the owner in one place: live alerts (they clear themselves), then
  // decisions: requests and gateway proposals. History lives in the Activity Log.
  const draw = async () => {
    root.innerHTML = '';
    const [reqs, props] = await Promise.all([api('/api/requests?status=pending'), api('/api/proposals')]);
    const alerts = STATE.snap.alerts || [], acked = STATE.snap.acked_alerts || [];
    if (alerts.length) root.append(alertsCard(alerts));
    if (acked.length) root.append(alertsCard(acked, { acked: true }));
    if (!reqs.rows.length && !props.rows.length) {
      root.append(h(`<div class="card"><p class="muted">No decisions waiting for you.${alerts.length ? '' : ' Nothing is alerting either.'}</p></div>`));
      return;
    }
    root.append(h('<h3 style="margin:8px 0">Decisions</h3>'));
    reqs.rows.forEach((r) => root.append(requestCard(r, draw)));
    props.rows.forEach((p) => {
      const card = h(`<div class="card"><h2>${esc(tc(p.action.replace(/_/g, ' ')))}${p.target ? ' · ' + esc(p.target) : ''} <span class="pill ok">PROPOSAL</span></h2>
        <p class="muted">proposed by ${esc(p.actor)} · ${fmtTime(p.ts)}</p>${p.reason ? `<p>${esc(p.reason)}</p>` : ''}
        <div class="actions"><button class="btn ok" data-exec>Execute</button></div></div>`);
      const b = card.querySelector('[data-exec]');
      b.onclick = () => act(b, async () => { const res = await post(`/api/audit/${p.id}/execute`); toast(res.message, res.status === 'executed' ? 'ok' : 'bad'); await refresh(); draw(); });
      root.append(card);
    });
  };
  await draw();
};

// Filter groups for the log: what kind of thing happened, not the raw action names.
const LOG_GROUPS = {
  '': ['All activity', null],
  decisions: ['Decisions', (r) => ['request_owner', 'request_tom', 'escalate', 'approve', 'deny'].includes(r.action) || ['proposed', 'approved', 'denied'].includes(r.decision) || r.actor === 'owner' || r.actor === 'tom'],
  agents: ['Agent actions', (r) => ['merge_renovate_pr', 'run_renovate', 'restart_stack', 'redeploy_stack', 'restart_download_client', 'restart_media_app', 'write_inbox_note', 'email_report'].includes(r.action)],
  alerts: ['Alerts raised and cleared', (r) => /^(infra_watch|media_watch|grab_guard)/.test(r.action)],
  system: ['Settings and kill switch', (r) => ['config_change', 'secret_change', 'stand_down', 'rearm'].includes(r.action)],
};

RENDER.audit = async (root) => {
  // The log of everything, plus resolved requests.
  let view = 'log', group = '';
  const draw = async () => {
    root.innerHTML = '';
    const head = h(`<div class="row" style="margin-bottom:12px"><div class="seg"><button class="${view === 'log' ? 'on' : ''}">Log</button><button class="${view === 'history' ? 'on' : ''}">Request History</button></div>
      <div class="spacer"></div>${view === 'log' ? `<select style="max-width:260px">${Object.entries(LOG_GROUPS).map(([k, [t]]) => `<option value="${k}" ${k === group ? 'selected' : ''}>${t}</option>`).join('')}</select>` : ''}
      <button class="btn small ghost" data-refresh>Refresh</button></div>`);
    head.querySelectorAll('.seg button').forEach((b, i) => b.onclick = () => { view = i ? 'history' : 'log'; draw(); });
    const sel = head.querySelector('select');
    if (sel) sel.onchange = (e) => { group = e.target.value; draw(); };
    head.querySelector('[data-refresh]').onclick = draw;
    root.append(head);
    if (view === 'history') {
      const done = (await api('/api/requests?status=all')).rows.filter((r) => r.status !== 'pending');
      if (!done.length) root.append(h('<div class="card"><p class="muted">No resolved requests yet.</p></div>'));
      done.forEach((r) => root.append(requestCard(r, draw)));
      return;
    }
    const keep = LOG_GROUPS[group][1];
    const rows = (await api('/api/audit?limit=500')).rows.filter((r) => !keep || keep(r));
    // Proposals are decided on Action Needed; here they're just part of the record.
    root.append(h(`<div class="card"><div class="tbl-wrap"><table><tr><th>Time</th><th>Who</th><th>Action</th><th>Target</th><th>Decision</th><th>Reason / result</th></tr>
      ${rows.map((r) => `<tr><td style="white-space:nowrap">${fmtTime(r.ts)}</td><td>${esc(r.actor)}</td><td class="mono">${esc(r.action)}</td><td class="mono">${esc(r.target || '')}</td>
      <td class="d-${r.decision}">${esc(r.decision)}</td><td>${r.reason ? `<div>${esc(r.reason)}</div>` : ''}<div class="muted">${esc(r.result || '')}</div></td></tr>`).join('') || '<tr><td colspan="6" class="muted">Nothing in this view.</td></tr>'}</table></div></div>`));
  };
  await draw();
};

// Live state of every data source: at the top of the Data Sources page, above their settings.
function sourcesHealthCard() {
  return h(`<div class="card" style="margin-bottom:16px"><h2>Live status</h2><div class="tbl-wrap"><table><tr><th>Source</th><th>State</th><th>Last good</th><th>Error</th></tr>
    ${Object.entries(STATE.snap.sources).map(([n, x]) => `<tr><td>${n}</td><td>${x.error === 'disabled' ? '<span class="pill">OFF</span>' : x.fresh ? '<span class="pill ok">FRESH</span>' : '<span class="pill warn">STALE</span>'}</td>
    <td>${x.age_s == null ? '—' : x.age_s + 's ago'}</td><td class="mono" style="max-width:420px">${esc(x.error || '')}</td></tr>`).join('')}
    ${Object.entries(STATE.snap.watchers || {}).map(([n, x]) => `<tr><td>${n === 'grab_guard' ? 'repeat-grab guard' : esc(n)}</td><td>${x.error === 'disabled' ? '<span class="pill">OFF</span>' : x.fresh ? '<span class="pill ok">FRESH</span>' : '<span class="pill warn">STALE</span>'}</td>
    <td>${x.age_s == null ? '—' : x.age_s + 's ago'}</td><td class="mono" style="max-width:420px">${esc(x.error || x.summary || '')}</td></tr>`).join('')}</table></div></div>`);
}

RENDER.sources = async (root) => {
  root.append(sourcesHealthCard());
  const hiveExtra = h('<div></div>');
  hiveExtra.append(h('<h3>Push token</h3>'), generatedToken('hive_token', 'bee-notify sends this as a Bearer token.'));
  const origin = location.origin;
  hiveExtra.append(h(`<div class="field wide" style="margin-top:12px"><span>Hook up the hive</span><div class="code-copy"><pre>export HIVE_STATUS_URL=${esc(origin)}/api/hive/events
export HIVE_STATUS_TOKEN=&lt;hive token&gt;
# then copy hive/bee-notify next to bee-spawn, bee-merge and bee-reap (see hive/README.md)</pre></div></div>`));
  const kinds = [
    ['portainer', 'Portainer', 'Stacks and container health. Use a <b>read-only</b> Portainer user for the read token; only the gateway holds the write token.', 'portainer'],
    ['prometheus', 'Prometheus', 'The four HUD arcs, per-container figures and per-stack load. Optional: while it\u2019s off or failing, the arcs come from Proxmox and the container figures from Portainer.', 'prometheus'],
    ['gitea', 'Gitea & Renovate', 'Renovate PRs, CI state and the bump computed from each diff. Tokens need only the <b>repository</b> scope: Read for the read token, Read and Write for the write token. Limit each account to the repos it needs; Gitea tokens can’t be limited per repo.', 'gitea'],
    ['kea', 'KeaNexus', 'Lease counts from the Kea dhcp4 listener on net, and whether you are home: your phone\u2019s lease, plus a ping when a reminder fires or you press Test presence.', 'kea'],
  ];
  kinds.forEach(([sec, title, sub, test]) => {
    const card = sectionCard(sec, title, sub, { test });
    const en = STATE.config[sec].enabled;
    card.querySelector('h2').append(h(`<span class="pill ${en ? 'ok' : ''}" data-en-pill>${en ? 'ENABLED' : 'OFF'}</span>`));
    if (sec === 'kea') {
      // Presence pings the phone, so it runs only when asked (and when a reminder fires).
      const pb = h(`<button class="btn ghost" title="Knocks on and pings the presence phones now">Test Presence</button>`);
      pb.addEventListener('click', () => runTest(pb, 'presence', card.querySelector('.test-out')));
      card.querySelector('.actions').append(pb);
    }
    if (sec === 'gitea') {
      // Same gateway action Friday uses: starts the cron's Renovate container now.
      const rb = h(`<button class="btn ghost" title="Start a Renovate run now instead of waiting for the cron">Run Renovate Now</button>`);
      rb.onclick = (e) => act(e.target, async () => {
        const r = await post('/api/renovate/run');
        if (r.status !== 'executed') throw new Error(r.message);
        toast(r.message, 'ok');
      });
      card.querySelector('.actions').append(rb);
    }
    root.append(card);
  });
  const kumaExtra = h('<div></div>');
  kumaExtra.append(h('<h3>Webhook (instant alerts)</h3>'), generatedToken('kuma_webhook_token', 'Kuma sends this as a Bearer token.'));
  kumaExtra.append(h(`<div class="field wide" style="margin-top:12px"><span>Set up in Kuma</span><div class="code-copy"><pre>Settings &gt; Notifications &gt; Setup Notification
  Type:               Webhook
  Post URL:           ${esc(location.origin)}/api/kuma/webhook
  Request body:       application/json
  Additional headers: {"Authorization": "Bearer &lt;kuma webhook token&gt;"}
  Default enabled + Apply on all existing monitors: on</pre></div><small>The webhook body is never trusted: it only makes cybercommand re-read Kuma right away.</small></div>`));
  root.append(sectionCard('kuma', 'Uptime Kuma', 'Kuma\u2019s monitors feed the health checks (down = orb amber and an email, certificates about to expire = a warning), the daily report and Friday. Create the key in Kuma: Settings \u2192 API Keys.', { test: 'kuma', extra: kumaExtra }));
  root.append(devicesCard());
  root.append(sectionCard('reolink', 'Overnight cameras', 'Reolink NVR: during the window, people, vehicles and animals are photographed (the NVR\u2019s own AI, or our detector on cameras without it), checked against the NVR\u2019s recordings, and shown in the daily report. Read-only. Test logs in to the NVR, checks every camera, the drive, one snapshot, push events and the detector.', { test: 'reolink' }));
  root.append(sectionCard('media', 'Sonarr, Radarr & NZBGet', 'TV (Sonarr) and movies (Radarr) on arrstack: what\u2019s downloading, missing and coming up, and adding titles when you ask. NZBGet is watched too: if the apps lose it, the watchdog restarts it, checks it worked, and tells you at once if it didn\u2019t. API keys are under Settings → General in each app.', { test: 'media', skip: ['sonarr_quality_profile', 'sonarr_root_folder', 'radarr_quality_profile', 'radarr_root_folder'], groups: [
    ['Sonarr & Radarr', '', ['enabled', 'sonarr_url', 'radarr_url', 'interval_seconds', 'search_on_add', 'add_daily_limit']],
    ['NZBGet', 'The download client both apps send to.', ['nzbget_enabled', 'nzbget_url', 'nzbget_username', 'nzbget_stack', 'nzbget_container']],
    ['Watchdog', 'Fixes downloads on its own (Gateway → Action modes → Fix downloads).', ['arr_stack', 'sonarr_container', 'radarr_container', 'watch_polls', 'fix_wait_seconds', 'fix_cooldown_minutes', 'fix_daily_limit', 'low_disk_gb']],
    ['Repeat-grab guard', 'Stops the same NZB being fetched again and again, then emails you (Gateway → Action modes → Fix downloads).', ['grab_guard_enabled', 'grab_guard_minutes', 'repeat_grab_limit', 'repeat_grab_hours', 'stuck_pending_minutes', 'stop_daily_limit']],
  ] }));
  root.append(sectionCard('jellyfin', 'Jellyfin', 'Who\u2019s watching what (shown on the Media page and in the footer) and library size. Read-only. Create a key in Jellyfin: Dashboard → API Keys → +.', { test: 'jellyfin' }));
  const pxExtra = h(`<div class="field wide" style="margin-top:12px"><span>Indexers</span><div><button class="btn small">Test All Indexers</button> <span class="muted">Indexers that pass come out of back-off.</span></div></div>`);
  pxExtra.querySelector('button').onclick = (e) => act(e.target, async () => {
    const r = await post('/api/prowlarr/test-indexers');
    if (r.status !== 'executed') throw new Error(r.message);
    toast(r.message, 'ok');
  });
  root.append(sectionCard('prowlarr', 'Prowlarr', 'Indexer health and stats in the footer, and for Friday when something isn\u2019t downloading. Friday can search the indexers (read-only) and test them; grabbing stays with Sonarr and Radarr. The API key is under Settings → General in Prowlarr.', { test: 'prowlarr', extra: pxExtra }));
  root.append(weatherCard());
  root.append(sectionCard('news', 'News', '\u201cPlay the news\u201d plays the newest episode of the podcast feed on the HUD (tap the bar to stop). Feeds are for \u201cwhat are the headlines\u201d: RSS or Atom URLs, one per line; only headlines and short summaries reach Friday. Save & Test checks the podcast and, if its key is set, GNews (uses one of its 100 daily requests).', { test: 'news' }));
  root.append(sectionCard('sports', 'Sports', '\u201cHow did my teams do\u201d and \u201cwhen do my teams play\u201d use My teams. Say one team (Chicago, Bears, CHI) to ask about just that one. Data: ESPN\u2019s public API (unofficial, no key).'));
  root.append(sectionCard('research', 'Research (Web Search)', 'Anything else outside the homelab goes to a Researcher agent that can only search the web: no homelab tools, no gateway actions. Serper (Google results) needs its API key from serper.dev. Anthropic search is off by default; when on it costs $10 per 1,000 searches plus tokens, counted in the daily budget. Save & Test spends one Serper search.', { test: 'research' }));
  root.append(sectionCard('hive', 'Hive', 'Hive bees post lifecycle events here. A laptop sleeps, so silence means stale, not dead.', { extra: hiveExtra }));
};

RENDER.gateway = async (root) => {
  const g = STATE.config.gateway;
  const modes = h(`<div class="card" data-key="modes"><h2>Action modes</h2><p class="muted"><b>Propose</b> logs what an agent would do without doing it — approve proposals on Action Needed. <b>Execute</b> lets the allowlist act. Turn actions on one at a time and watch the audit log for a few days each.</p><div class="tbl-wrap"><table></table></div><div class="actions"><button class="btn primary">Save Modes</button></div></div>`);
  const rows = [['merge_mode', 'Merge Renovate PRs', 'renovate-bot, patch/minor, CI green, daily limit'], ['restart_mode', 'Restart unhealthy stacks', 'unhealthy N checks, outside grace & deploy window, cooldown, exclusions'],
    ['redeploy_mode', 'Redeploy after merge', 'once per merge to that stack’s path; only if the gateway owns redeploys'], ['note_mode', 'Write vault notes', 'new files in the inbox folder only'], ['media_mode', 'Add TV and movies', 'titles you ask for, via Sonarr/Radarr; daily limit'], ['prowlarr_mode', 'Test Prowlarr indexers', 'tests every indexer; passing ones leave back-off; daily limit'], ['renovate_mode', 'Run Renovate now', 'starts the cron’s job container; never while running; cooldown & daily limit'], ['download_fix_mode', 'Fix downloads', 'restart NZBGet, Sonarr or Radarr when downloads stall, and stop releases fetched over and over, without asking; verifies, else tells you; cooldown & daily limit']];
  const tbl = modes.querySelector('table');
  rows.forEach(([k, label, rule]) => {
    const tr = h(`<tr><td><b>${label}</b><div class="muted">${rule}</div></td><td style="text-align:right"><div class="seg" data-k="${k}">${['off', 'propose', 'execute'].map((m) => `<button class="${g[k] === m ? 'on ' + (m === 'off' ? 'bad' : m === 'execute' ? 'ok' : '') : ''}" data-m="${m}">${m}</button>`).join('')}</div></td></tr>`);
    tr.querySelectorAll('button').forEach((b) => b.onclick = () => { tr.querySelectorAll('button').forEach((x) => x.className = ''); b.className = 'on ' + (b.dataset.m === 'off' ? 'bad' : b.dataset.m === 'execute' ? 'ok' : ''); });
    tbl.append(tr);
  });
  modes.querySelector('.btn').onclick = (e) => act(e.target, async () => {
    const data = {}; modes.querySelectorAll('.seg').forEach((s) => { data[s.dataset.k] = s.querySelector('.on').dataset.m; });
    STATE.config = (await put('/api/config/gateway', data)).config;
    modes.refreshSummary?.();
  }, 'Modes saved');
  root.append(modes);
  root.append(sectionCard('gateway', 'Rules and limits', 'There is no delete, prune, volume or force-push action: adding one means changing gateway code, not a setting.',
    { skip: ['merge_mode', 'restart_mode', 'redeploy_mode', 'note_mode', 'media_mode', 'prowlarr_mode', 'renovate_mode', 'download_fix_mode'] }));
};

RENDER.agents = async (root) => {
  root.append(sectionCard('agents', 'Agents', 'Claude-backed agents. Writes still go through the gateway.', { test: 'anthropic', groups: [
    ['All agents', 'Master switch, spend and limits shared by every agent.', ['enabled', 'daily_budget_usd', 'budget_auto_refill', 'budget_refill_usd', 'budget_auto_refills_per_day', 'voice_after_budget', 'server_fallbacks', 'max_tool_turns', 'pricing']],
    ['Chief', 'Answers you (typed and spoken) and writes the morning brief.', ['chief_model', 'chief_effort', 'voice_model', 'voice_effort', 'reply_length', 'brief_time']],
    ['Ops', 'Watches stacks and restarts unhealthy ones within the gateway rules.', ['ops_enabled']],
    ['Updates', 'Triages Renovate PRs and merges the safe ones.', ['updates_enabled']],
    ['Scribe', 'Compiles and emails the daily and incident reports.', ['scribe_enabled', 'daily_note_time']],
    ['Ops, Updates & Scribe model', 'The three event-driven agents share one model.', ['triage_model', 'triage_effort']],
  ] }));

  const chat = h(`<div class="card" data-key="chat"><h2>Talk to the Chief</h2><p class="muted">Same conversation path the voice service uses (streams like speech). Costs count against the daily budget.</p>
    <div class="chat"></div><form class="row" style="margin-top:12px"><input placeholder="e.g. What needs me today?" style="flex:1"><button class="btn primary">Send</button></form></div>`);
  const log = chat.querySelector('.chat'), sid = 'console-' + Math.random().toString(36).slice(2);
  chat.querySelector('form').onsubmit = async (e) => {
    e.preventDefault();
    const input = chat.querySelector('input'), text = input.value.trim(); if (!text) return;
    input.value = ''; log.append(h(`<div class="msg me">${esc(text)}</div>`));
    const bot = h('<div class="msg bot">…</div>'); log.append(bot); log.scrollTop = 1e9;
    const r = await fetch('/api/chief/converse', { method: 'POST', credentials: 'same-origin', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ text, session_id: sid, source: 'console' }) });
    if (!r.ok) { bot.textContent = 'Error: ' + r.status; return; }
    const reader = r.body.getReader(), dec = new TextDecoder(); let buf = '', out = '';
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i; while ((i = buf.indexOf('\n\n')) >= 0) {
        const line = buf.slice(0, i).replace(/^data: /, ''); buf = buf.slice(i + 2);
        try { const ev = JSON.parse(line); if (ev.delta) { out += ev.delta; bot.textContent = out; } if (ev.error) bot.textContent = 'Error: ' + ev.error; if (ev.done && !out) bot.textContent = ev.reply; } catch (_) { /* partial */ }
      }
      log.scrollTop = 1e9;
    }
  };
  root.append(chat);

  const run = h(`<div class="card" data-key="run"><h2>Run an agent now</h2><p class="muted">One-off task for a specialist. Its actions go through the gateway like any other.</p>
    <div class="form"><label class="field"><span>Agent</span><select>${['ops', 'updates', 'scribe', 'researcher', 'chief'].map((r) => `<option>${r}</option>`).join('')}</select></label>
    <label class="field wide"><span>Task</span><textarea rows="2" placeholder="e.g. Triage all open Renovate PRs."></textarea></label></div>
    <div class="actions"><button class="btn primary">Run</button></div><div class="out"></div></div>`);
  run.querySelector('.btn').onclick = (e) => act(e.target, async () => {
    const r = await post('/api/agents/run', { role: run.querySelector('select').value, task: run.querySelector('textarea').value });
    run.querySelector('.out').innerHTML = ''; const d = h('<div class="result"></div>'); d.textContent = r.reply; run.querySelector('.out').append(d);
  });
  root.append(run);
  await RENDER.gateway(root); // action modes and gateway rules live here now
};

RENDER.integrations = async (root) => {
  const ob = await api('/api/obsidian/status');
  const obExtra = h(`<div><h3>Clone</h3><p class="muted">${ob.cloned ? 'Cloned at <code>' + esc(ob.path) + '</code> · HEAD ' + esc(ob.head || '') : 'Not cloned yet — it clones on first use or when you test.'}${ob.error ? '<br><span class="err">' + esc(ob.error) + '</span>' : ''}</p>
    ${ob.demo_notes?.length ? '<h3>Notes Written in Demo Mode (Not Pushed)</h3>' + ob.demo_notes.map((n) => `<details><summary>${esc(n.title)} <span class="muted">${fmtTime(n.ts)}</span></summary><div class="result">${esc(n.body)}</div></details>`).join('') : ''}</div>`);
  root.append(sectionCard('obsidian', 'Obsidian vault', 'Worked on through its own git clone; agents only add new notes to the inbox folder, and your devices pull them.', { extra: obExtra, test: 'obsidian' }));

  const gs = await api('/api/graph/status');
  const graphExtra = h('<div><h3>Accounts</h3><div class="accts"></div></div>');
  const accts = graphExtra.querySelector('.accts');
  gs.accounts.forEach((a) => {
    const row = h(`<div class="card" style="background:#081420"><div class="row"><div><b>${esc(a.label)}</b> <span class="muted mono">${esc(a.authority)}</span><div class="muted">${a.connected ? 'Connected as ' + esc(a.username || '?') : 'Not connected'}</div></div><div class="spacer"></div>
      ${a.connected ? '<button class="btn small ghost" data-dis>Disconnect</button>' : ''}<button class="btn small primary" data-con>${a.connected ? 'Reconnect' : 'Connect'}</button></div><div class="flow"></div></div>`);
    const flow = row.querySelector('.flow');
    if (a.flow?.status === 'failed') flow.innerHTML = `<p class="err">${esc(a.flow.error || 'Sign-in failed.')}</p>`;
    row.querySelector('[data-con]').onclick = (e) => act(e.target, async () => {
      const f = await post(`/api/graph/${encodeURIComponent(a.label)}/connect`, { origin: location.origin });
      if (f.mode === 'browser') {   // Microsoft's sign-in page, which returns to /api/graph/callback
        flow.innerHTML = '<p class="muted">Opening Microsoft sign-in…</p>';
        location.href = f.auth_uri;
        return;
      }
      flow.innerHTML = `<p>Go to <a href="${isWebUrl(f.verification_uri) ? esc(f.verification_uri) : '#'}" target="_blank" rel="noopener">${esc(f.verification_uri)}</a> and enter:</p><div class="device-code">${esc(f.user_code)}</div><p class="muted">Waiting for sign-in…</p>`;
      const poll = setInterval(async () => {
        const st = (await api('/api/graph/status')).accounts.find((x) => x.label === a.label);
        if (st?.flow?.status === 'connected') { clearInterval(poll); toast('Connected ' + a.label, 'ok'); route(); }
        if (st?.flow?.status === 'failed') { clearInterval(poll); flow.innerHTML = `<p class="err">${esc(st.flow.error)}</p>`; }
      }, 3000);
    });
    const dis = row.querySelector('[data-dis]');
    if (dis) dis.onclick = (e) => act(e.target, () => post(`/api/graph/${encodeURIComponent(a.label)}/disconnect`), 'Disconnected').then(route);
    accts.append(row);
  });
  // Sends a sample through the real gateway path, so sign-in and Mail.Send are proven before 22:30.
  const rep = h(`<div class="field wide" style="margin-top:12px"><span>Reports</span><div><button class="btn small">Send Test Report</button> <span class="muted">Emails a sample to the report account's own address.</span></div></div>`);
  rep.querySelector('button').onclick = (e) => act(e.target, async () => {
    const r = await post('/api/graph/test-report');
    if (r.status !== 'executed') throw new Error(r.message);
    toast(r.message, 'ok');
  });
  graphExtra.append(rep);
  graphExtra.append(h(`<p class="muted">Accounts are configured in <code>graph.accounts</code>: label, authority (<code>consumers</code> for a personal account, the tenant domain for Microsoft 365) and sign-in (<code>browser</code> or <code>device_code</code>). Browser sign-in returns to <code>${esc(location.origin)}/api/graph/callback</code>; that address must be a redirect URI of the app registration (Mobile and desktop applications).</p>`));
  root.append(sectionCard('graph', 'Microsoft mail & calendar', 'Delegated Graph sign-in. One app registration serves personal and Microsoft 365 accounts. Reads mail and calendars; the report account can also send reports to itself.', { skip: ['accounts'], extra: graphExtra }));

  root.append(sectionCard('icloud', 'iCloud Calendar', 'Read-only CalDAV. Create an app-specific password at account.apple.com → Sign-In and Security → App-Specific Passwords; revoking it there cuts access without changing your Apple ID password. Events join today\u2019s calendar for Friday and the brief.', { test: 'icloud' }));

  const vExtra = h('<div><h3>Service token</h3></div>');
  vExtra.append(generatedToken('voice_token', 'Set VOICE_SERVICE_TOKEN on the voice service to this value.'));
  vExtra.append(h(`<div class="field wide" style="margin-top:12px"><span>Voice service environment</span><div class="code-copy"><pre>ORCHESTRATOR_URL=${esc(location.origin)}
VOICE_SERVICE_TOKEN=&lt;voice token&gt;</pre></div></div>`));
  root.append(sectionCard('voice', 'Voice', 'Pipecat on arrstack: wake word, faster-whisper, Kokoro. The HUD page carries mic and speaker through <code>/voice/offer</code>.', { extra: vExtra, test: 'voice', skip: ['tts_voice', 'tts_speed'] }));
  root.append(await voicePicker());
};

// ---------- devices around the orb ----------
// [key, label, type, help, sources it applies to (null = always shown)]
const PX = ['proxmox'], NE = ['node_exporter'], ON = ['proxmox', 'node_exporter'];
const DEVICE_FIELDS = [
  ['label', 'Name on the HUD', 'text', '', null],
  ['kind', 'Source', 'select', 'proxmox = Proxmox API; node_exporter = a /metrics page (the NAS); off = show the combined homelab figures', null],
  ['url', 'URL', 'text', { proxmox: 'https://host:8006', node_exporter: 'http://host:9100/metrics — the node_exporter container from deploy/nas/docker-compose.yml' }, ON],
  ['verify_tls', 'Verify TLS', 'bool', 'Off for Proxmox’s self-signed certificate.', PX],
  ['proxmox_token_id', 'Proxmox token id', 'text', 'e.g. cybernet@pve!hud (role PVEAuditor)', PX],
  ['proxmox_node', 'Proxmox node', 'text', 'Empty = the first node.', PX],
  ['storage_path', 'Storage mount', 'text', 'Mount to show as storage, e.g. /mnt/md0. Empty = the largest filesystem.', NE],
  ['smart_url', 'Drive health URL', 'text', 'http://host:9633/metrics — the smartctl-exporter container from deploy/nas. Empty = no drive checks.', NE],
  ['link_mbps', 'Link speed (Mbps)', 'number', 'Scale for the network arc and the orb’s network ring.', ON],
  ['top_metric', 'Top arc', 'metric', '', ON], ['bottom_metric', 'Bottom arc', 'metric', '', ON],
];
function devicesCard() {
  const c = STATE.config.devices;
  const card = h(`<div class="card" data-key="devices"><h2>Devices around the orb</h2><p class="muted">The left device fills the two left arcs, the right device the two right arcs. Read directly (no Prometheus job needed).</p>
    <div class="form"><label class="field"><span>Enabled</span><label class="toggle"><input type="checkbox" data-en ${c.enabled ? 'checked' : ''}><i></i></label></label>
    <label class="field"><span>Refresh every (s)</span><input type="number" data-iv value="${c.interval_seconds}"></label></div>
    <div class="grid" style="margin-top:12px" data-sides></div>
    <h3>Health watch</h3><p class="muted">Failed Proxmox backup jobs, storage pools filling up, degraded RAID and failing drives. Alerts turn the orb amber and email you; warnings go in the morning brief and the daily report. Both clear by themselves.</p>
    <div class="form" data-health>
      <label class="field"><span>Enabled</span><label class="toggle"><input type="checkbox" data-h="health_enabled" ${c.health_enabled ? 'checked' : ''}><i></i></label></label>
      <label class="field"><span>Check every (s)</span><input type="number" data-h="health_interval_seconds" value="${c.health_interval_seconds}"></label>
      <label class="field"><span>Backup lookback (h)</span><input type="number" data-h="backup_lookback_hours" value="${c.backup_lookback_hours}"><small>How far back to read vzdump runs. A bit over a day covers a nightly job.</small></label>
      <label class="field"><span>Storage warning (%)</span><input type="number" data-h="storage_warn_pct" value="${c.storage_warn_pct}"><small>At or above: in the brief and daily report.</small></label>
      <label class="field"><span>Storage alert (%)</span><input type="number" data-h="storage_alert_pct" value="${c.storage_alert_pct}"><small>At or above: orb amber and an email.</small></label>
      <label class="field"><span>Drive temperature warning (°C)</span><input type="number" data-h="disk_temp_warn_c" value="${c.disk_temp_warn_c}"><small>A NAS drive at or above this goes in the brief and daily report.</small></label>
    </div><div class="secrets"></div><div class="actions"></div><div class="test-out"></div></div>`);
  const sides = card.querySelector('[data-sides]');
  ['left', 'right'].forEach((side) => {
    const d = c[side];
    const box = h(`<div class="card" style="background:#081420"><h3 style="margin-top:0">${side === 'left' ? 'Left' : 'Right'} side</h3><div class="form" data-side="${side}"></div></div>`);
    const form = box.querySelector('.form');
    DEVICE_FIELDS.forEach(([k, label, type, help, only]) => {
      let input;
      if (type === 'select') input = `<select data-k="${k}">${['proxmox', 'node_exporter', 'off'].map((o) => `<option ${o === d[k] ? 'selected' : ''}>${o}</option>`).join('')}</select>`;
      else if (type === 'metric') input = `<select data-k="${k}">${['cpu', 'memory', 'storage', 'network'].map((o) => `<option ${o === d[k] ? 'selected' : ''}>${o}</option>`).join('')}</select>`;
      else if (type === 'bool') input = `<label class="toggle"><input type="checkbox" data-k="${k}" ${d[k] ? 'checked' : ''}><i></i></label>`;
      else input = `<input data-k="${k}" type="${type === 'number' ? 'number' : 'text'}" value="${esc(d[k])}">`;
      const helpText = typeof help === 'object' ? (help[d.kind] || '') : help;
      const field = h(`<label class="field ${k === 'url' ? 'wide' : ''}"><span>${label} <b class="tmark" data-mark="devices.${side}.${k}"></b></span>${input}${helpText ? `<small>${esc(helpText)}</small>` : ''}</label>`);
      field.dataset.only = only ? only.join(' ') : '';
      if (typeof help === 'object') field.dataset.help = JSON.stringify(help);
      form.append(field);
    });
    // Show only the fields the chosen Source uses; hidden fields keep their values.
    const sync = () => {
      const kind = form.querySelector('[data-k="kind"]').value;
      form.querySelectorAll('.field').forEach((f) => {
        f.style.display = !f.dataset.only || f.dataset.only.split(' ').includes(kind) ? '' : 'none';
        if (f.dataset.help) { const sm = f.querySelector('small'); if (sm) sm.textContent = JSON.parse(f.dataset.help)[kind] || ''; }
      });
      syncSecrets();
    };
    form.querySelector('[data-k="kind"]').addEventListener('change', sync);
    box.sync = sync;
    sides.append(box);
  });
  const sec = card.querySelector('.secrets');
  sec.append(h('<h3>Credentials</h3>'));
  const f = h('<div class="form"></div>'); f.append(secretField('proxmox_token_secret')); sec.append(f);
  // The Proxmox secret only matters while a side reads Proxmox; node_exporter needs no credential.
  function syncSecrets() {
    const anyPx = [...card.querySelectorAll('[data-k="kind"]')].some((el) => el.value === 'proxmox');
    sec.style.display = anyPx ? '' : 'none';
  }
  sides.querySelectorAll('.card').forEach((b) => b.sync());
  const read = () => {
    const out = { enabled: card.querySelector('[data-en]').checked, interval_seconds: parseInt(card.querySelector('[data-iv]').value, 10) };
    card.querySelectorAll('[data-h]').forEach((el) => { out[el.dataset.h] = el.type === 'checkbox' ? el.checked : parseInt(el.value, 10); });
    ['left', 'right'].forEach((side) => {
      const o = {};
      card.querySelectorAll(`[data-side="${side}"] [data-k]`).forEach((el) => {
        o[el.dataset.k] = el.type === 'checkbox' ? el.checked : el.type === 'number' ? parseInt(el.value, 10) : el.value;
      });
      out[side] = o;
    });
    return out;
  };
  const save = async () => {
    for (const f of [...card.querySelectorAll('.secrets .field')]) if (f.saveTyped) await f.saveTyped();
    STATE.config = (await put('/api/config/devices', read())).config; card.refreshSummary?.();
  };
  testButtons(card.querySelector('.actions'), 'devices', card.querySelector('.test-out'), save);
  const sb = h('<button class="btn primary">Save</button>');
  sb.onclick = () => act(sb, save, 'Devices saved');
  card.querySelector('.actions').append(sb);
  return card;
}

// ---------- maintenance ----------
// Task rows <-> the saved "Name | schedule | area | link" lines (maintenance.py parses
// the same forms, so the server still validates whatever this builds).
const M_UNITS = ['days', 'weeks', 'months', 'years'];
const M_NTH = ['first', 'second', 'third', 'fourth', 'last'];
const M_DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
const M_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const M_LINKS = ['', 'proxmox', 'portainer', 'sonarr', 'radarr', 'nzbget', 'prowlarr', 'jellyfin'];
function parseTask(line) {
  const [name = '', sched = '', area = 'household', link = ''] = line.split('|').map((s) => s.trim());
  const t = { name, area: area || 'household', link, kind: 'every', n: 90, unit: 'days', nth: 'first', day: 'saturday', month: 1, mday: 1 };
  const s = sched.toLowerCase();
  let m;
  if ((m = s.match(/^every\s+(\d+)\s+(day|week|month|year)s?$/))) Object.assign(t, { kind: 'every', n: +m[1], unit: m[2] + 's' });
  else if ((m = s.match(/^(first|second|third|fourth|last)\s+(mon|tue|wed|thu|fri|sat|sun)/))) Object.assign(t, { kind: 'nth', nth: m[1], day: M_DAYS.find((d) => d.startsWith(m[2])) });
  else if ((m = s.match(/^yearly\s+(\d{1,2})-(\d{1,2})$/))) Object.assign(t, { kind: 'yearly', month: +m[1], mday: +m[2] });
  return t;
}
function taskLine(t) {
  const sched = t.kind === 'nth' ? `${t.nth} ${t.day} of the month`
    : t.kind === 'yearly' ? `yearly ${String(t.month).padStart(2, '0')}-${String(t.mday).padStart(2, '0')}`
    : `every ${t.n} ${t.unit}`;
  return [t.name.replace(/\|/g, '/'), sched, t.area, t.link].filter((x, i) => i < 3 || x).join(' | ');
}
const opt = (vals, cur, label = (v) => v) => vals.map((v, i) => `<option value="${esc(v)}" ${String(v) === String(cur) ? 'selected' : ''}>${esc(label(v, i))}</option>`).join('');
function taskRow(t) {
  const row = h(`<div class="mrow" style="display:grid;grid-template-columns:minmax(160px,1.4fr) 2fr 110px 120px 32px;gap:8px;align-items:center;margin-bottom:6px">
    <input data-f="name" placeholder="HVAC filter" value="${esc(t.name)}">
    <div class="row" style="gap:6px;flex-wrap:nowrap">
      <select data-f="kind" style="width:auto">${opt(['every', 'nth', 'yearly'], t.kind, (v) => ({ every: 'Every', nth: 'Monthly on the', yearly: 'Yearly on' })[v])}</select>
      <span data-k="every" class="row" style="gap:6px;flex-wrap:nowrap"><input data-f="n" type="number" min="1" step="1" value="${t.n}" style="width:70px"><select data-f="unit" style="width:auto">${opt(M_UNITS, t.unit)}</select></span>
      <span data-k="nth" class="row" style="gap:6px;flex-wrap:nowrap"><select data-f="nth" style="width:auto">${opt(M_NTH, t.nth)}</select><select data-f="day" style="width:auto">${opt(M_DAYS, t.day, (v) => v[0].toUpperCase() + v.slice(1))}</select></span>
      <span data-k="yearly" class="row" style="gap:6px;flex-wrap:nowrap"><select data-f="month" style="width:auto">${opt(M_MONTHS.map((_, i) => i + 1), t.month, (v) => M_MONTHS[v - 1])}</select><input data-f="mday" type="number" min="1" max="31" step="1" value="${t.mday}" style="width:64px"></span>
    </div>
    <select data-f="area">${opt(['homelab', 'household'], t.area, (v) => v[0].toUpperCase() + v.slice(1))}</select>
    <select data-f="link" title="App the reminder links to">${opt(M_LINKS, t.link, (v) => v ? v[0].toUpperCase() + v.slice(1) : 'No link')}</select>
    <button type="button" class="btn small ghost" data-del title="Remove task" aria-label="Remove task">×</button></div>`);
  const kind = row.querySelector('[data-f="kind"]');
  const sync = () => row.querySelectorAll('[data-k]').forEach((s) => { s.style.display = s.dataset.k === kind.value ? '' : 'none'; });
  kind.onchange = sync; sync();
  row.querySelector('[data-del]').onclick = () => row.remove();
  return row;
}
function readTaskRow(row) {
  const v = (f) => row.querySelector(`[data-f="${f}"]`).value;
  return { name: v('name').trim(), kind: v('kind'), n: parseInt(v('n'), 10) || 1, unit: v('unit'), nth: v('nth'), day: v('day'), month: parseInt(v('month'), 10), mday: parseInt(v('mday'), 10) || 1, area: v('area'), link: v('link') };
}

async function maintenanceCard() {
  const c = STATE.config.maintenance;
  const rows = (await api('/api/maintenance').catch(() => ({ tasks: [] }))).tasks;
  STATE.maint = rows;
  const when = (d) => d === 0 ? 'due today' : d < 0 ? (-d) + 'd overdue' : 'in ' + d + 'd';
  const card = h(`<div class="card" data-key="maintenance"><h2>Maintenance</h2>
    <p class="muted">Recurring chores, homelab and household. Every task repeats on its schedule: when one comes due it opens a request (Mark Done or Skip, both restart its clock) and leads the daily report. Friday can mark one done by voice: “I changed the HVAC filter.” A new task counts from the day it is added.</p>
    <div class="form">
      <label class="field"><span>Maintenance reminders</span><label class="toggle"><input type="checkbox" data-en ${c.enabled ? 'checked' : ''}><i></i></label></label>
      <label class="field"><span>Report looks ahead (days)</span><input type="number" min="0" max="60" step="1" data-ahead value="${c.report_days_ahead}"><small>The daily report lists chores coming due within this many days. 0 = off.</small></label>
    </div>
    <h3>Tasks</h3>
    <div class="muted" style="display:grid;grid-template-columns:minmax(160px,1.4fr) 2fr 110px 120px 32px;gap:8px;font-size:12px;margin-bottom:4px"><span>Name</span><span>Repeats</span><span>Area</span><span>Link</span><span></span></div>
    <div data-tasks></div>
    <button type="button" class="btn small ghost" data-add>+ Add Task</button>
    <h3>Status</h3><div class="tbl-wrap"><table><tr><th>Task</th><th>Area</th><th>Last done</th><th>Next due</th><th></th></tr>
    ${rows.map((r) => `<tr><td>${esc(r.name)}<div class="muted">${esc(r.schedule)}</div></td><td>${esc(r.area)}</td><td>${r.last_done ? esc(r.last_done) + (r.last_how === 'skipped' ? ' <span class="muted">(skipped)</span>' : '') : '<span class="muted">never</span>'}</td>
    <td>${esc(r.due)} <span class="${r.days_left <= 0 ? 'err' : 'muted'}">${when(r.days_left)}</span></td><td><button class="btn small ok" data-done="${esc(r.slug)}">Mark Done</button></td></tr>`).join('') || '<tr><td colspan="5" class="muted">No tasks.</td></tr>'}</table></div>
    <div class="actions"><button class="btn primary" data-save>Save</button></div></div>`);
  const list = card.querySelector('[data-tasks]');
  c.tasks.forEach((line) => list.append(taskRow(parseTask(line))));
  card.querySelector('[data-add]').onclick = () => { const r = taskRow(parseTask('')); list.append(r); r.querySelector('input').focus(); };
  card.querySelectorAll('[data-done]').forEach((b) => b.onclick = () => act(b, async () => {
    const r = await post('/api/maintenance/' + encodeURIComponent(b.dataset.done) + '/done');
    if (r.status !== 'executed') throw new Error(r.message);
    route();
  }, 'Marked done'));
  const save = card.querySelector('[data-save]');
  save.onclick = () => act(save, async () => {
    const tasks = [...list.querySelectorAll('.mrow')].map(readTaskRow);
    const unnamed = tasks.findIndex((t) => !t.name);
    if (unnamed >= 0) throw new Error(`Task ${unnamed + 1} needs a name`);
    STATE.config = (await put('/api/config/maintenance', {
      enabled: card.querySelector('[data-en]').checked,
      report_days_ahead: parseInt(card.querySelector('[data-ahead]').value, 10) || 0,
      tasks: tasks.map(taskLine),
    })).config;
    route();  // redraw the status table from the saved list
  }, 'Maintenance saved');
  return card;
}

// ---------- right-panel container picker ----------
async function containersCard() {
  const data = await api('/api/containers').catch(() => ({ containers: [], selected: [] }));
  let selected = [...(data.selected || [])];
  const card = h(`<div class="card" data-key="containers"><h2>Containers screen</h2>
    <p class="muted">Tick the containers to show on the HUD\u2019s right panel, in the order you tick them (up to 8). Tick none to show the busiest automatically.</p>
    <div class="row" style="margin-bottom:10px"><input data-filter placeholder="Filter…" style="max-width:240px"><div class="spacer"></div><button class="btn small ghost" data-clear>Clear All</button></div>
    <div data-list style="display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:6px 18px"></div>
    <div class="actions"><button class="btn primary" data-save>Save</button></div></div>`);
  const list = card.querySelector('[data-list]');
  const keys = [...new Set([...selected, ...data.containers.map((c) => c.key)])];
  const draw = () => {
    const f = card.querySelector('[data-filter]').value.toLowerCase();
    list.innerHTML = keys.filter((k) => k.toLowerCase().includes(f)).map((k) => {
      const [name, host] = k.split('@'), n = selected.indexOf(k);
      return `<label class="toggle" style="padding:0"><input type="checkbox" value="${esc(k)}" ${n >= 0 ? 'checked' : ''}><i></i><span>${n >= 0 ? `<b style="color:var(--accent)">${n + 1}.</b> ` : ''}${esc(name)} <span class="muted mono">${esc(host || '')}</span></span></label>`;
    }).join('') || '<p class="muted">No containers reported yet: cAdvisor data comes from Prometheus.</p>';
  };
  list.addEventListener('change', (e) => {
    const k = e.target.value;
    if (e.target.checked) { if (selected.length >= 8) { e.target.checked = false; toast('Up to 8 containers', 'bad'); return; } selected.push(k); }
    else selected = selected.filter((x) => x !== k);
    draw();
  });
  card.querySelector('[data-filter]').oninput = draw;
  card.querySelector('[data-clear]').onclick = () => { selected = []; draw(); };
  card.querySelector('[data-save]').onclick = (e) => act(e.target, async () => {
    STATE.config = (await put('/api/config/hud', { containers_selected: selected })).config;
    card.refreshSummary?.();
  }, selected.length ? 'Pinned ' + selected.length + ' containers' : 'Showing the busiest automatically');
  draw();
  return card;
}

// ---------- weather place picker ----------
function weatherCard() {
  const extra = h(`<div><h3>Place</h3><div class="form">
    <label class="field wide"><span>Town or ZIP</span><div class="row"><input data-q placeholder="e.g. Ann Arbor or 48104" style="flex:1"><button class="btn" data-search>Search</button></div>
    <small data-current>${STATE.config.weather.place ? 'Current: ' + esc(STATE.config.weather.place) + ` (${STATE.config.weather.latitude}, ${STATE.config.weather.longitude})` : 'No place set yet, so the HUD shows no weather.'}</small></label>
    <div class="field wide" data-results></div></div></div>`);
  const results = extra.querySelector('[data-results]');
  const search = async () => {
    const q = extra.querySelector('[data-q]').value.trim();
    if (!q) return;
    const r = await api('/api/weather/geocode?q=' + encodeURIComponent(q));
    results.innerHTML = r.results.length ? '' : '<small class="muted">No matches.</small>';
    r.results.forEach((p) => {
      const b = h(`<button class="btn small ghost" style="justify-content:flex-start;margin:2px 0">${esc(p.label)} <span class="muted mono">${p.latitude.toFixed(2)}, ${p.longitude.toFixed(2)}</span></button>`);
      b.onclick = () => act(b, async () => {
        const res = await put('/api/config/weather', { place: p.label, latitude: p.latitude, longitude: p.longitude, enabled: true });
        STATE.config = res.config;
        extra.querySelector('[data-current]').textContent = 'Current: ' + p.label;
        results.innerHTML = '';
        card.refreshSummary?.();
      }, 'Weather set to ' + p.label);
      results.append(b);
    });
  };
  extra.querySelector('[data-search]').onclick = (e) => act(e.target, search);
  extra.querySelector('[data-q]').onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); act(null, search); } };
  const card = sectionCard('weather', 'Weather', 'Current conditions and today\u2019s high and low in the HUD header, from Open-Meteo (free, no key).', { skip: ['place', 'latitude', 'longitude'], extra });
  return card;
}

// ---------- voice picker ----------
const VOICE_PRESETS = [
  ['bm_fable:0.5,bm_george:0.5', 'British butler — Fable + George blend (default)'],
  ['bm_george', 'George — British male, calm and measured'],
  ['bm_fable', 'Fable — British male, slightly warmer'],
  ['bm_lewis', 'Lewis — British male, deeper'],
  ['bm_daniel', 'Daniel — British male, lighter'],
  ['bf_emma', 'Emma — British female, clearest'],
  ['bf_isabella', 'Isabella — British female, warmer'],
  ['bf_emma:0.6,bf_isabella:0.4', 'British female blend — Emma + Isabella'],
  ['bf_alice', 'Alice — British female (lower quality)'],
  ['bf_lily', 'Lily — British female (lower quality)'],
];

async function voicePicker() {
  const v = STATE.config.voice;
  const live = await api('/api/voice/voices').catch(() => ({ reachable: false }));
  const known = VOICE_PRESETS.map((p) => p[0]);
  const isCustom = !known.includes(v.tts_voice);
  const card = h(`<div class="card" data-key="voicepicker"><h2>Voice &amp; speech <span class="pill ${live.reachable ? 'ok' : ''}">${live.reachable ? 'LIVE: ' + esc(live.label || '') : 'SERVICE OFFLINE'}</span></h2>
    <p class="muted">Kokoro voices on the voice service. <b>Preview</b> plays a sample here without changing anything; <b>Save</b> switches the live voice immediately (no restart) and is kept across restarts.</p>
    <div class="form">
      <label class="field wide"><span>Voice</span><select data-voice>${VOICE_PRESETS.map(([id, label]) => `<option value="${esc(id)}" ${id === v.tts_voice ? 'selected' : ''}>${esc(label)}</option>`).join('')}<option value="custom" ${isCustom ? 'selected' : ''}>Custom blend…</option></select></label>
      <label class="field wide ${isCustom ? '' : 'hidden'}" data-custom-wrap><span>Custom blend</span><input data-custom value="${esc(isCustom ? v.tts_voice : '')}" placeholder="bf_emma:0.7,bm_george:0.3"><small>name:weight pairs, comma-separated. Available: ${esc((live.voices || []).filter((n) => /^b[fm]_/.test(n)).join(', ') || 'start the voice service to list them')}</small></label>
      <label class="field"><span>Speed <b data-speed-v>${Number(v.tts_speed).toFixed(2)}×</b></span><input data-speed type="range" min="0.7" max="1.3" step="0.05" value="${v.tts_speed}"><small>1.00 is natural pace.</small></label>
      <label class="field wide"><span>Preview line</span><input data-text value="Good evening, ${esc(STATE.config.general.owner_name)}. All systems are nominal, and nothing needs you tonight."></label>
    </div>
    <div class="actions"><button class="btn ghost" data-preview>▶ Preview</button><button class="btn primary" data-save>Save Voice</button></div></div>`);
  const sel = card.querySelector('[data-voice]'), wrap = card.querySelector('[data-custom-wrap]');
  const speed = card.querySelector('[data-speed]'), speedV = card.querySelector('[data-speed-v]');
  const chosen = () => sel.value === 'custom' ? card.querySelector('[data-custom]').value.trim() : sel.value;
  sel.onchange = () => wrap.classList.toggle('hidden', sel.value !== 'custom');
  speed.oninput = () => { speedV.textContent = Number(speed.value).toFixed(2) + '×'; };
  let audio = null;
  card.querySelector('[data-preview]').onclick = (e) => act(e.target, async () => {
    const r = await fetch('/api/voice/preview', { method: 'POST', credentials: 'same-origin', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ voice: chosen(), speed: Number(speed.value), text: card.querySelector('[data-text]').value }) });
    if (!r.ok) { let d = r.statusText; try { d = (await r.json()).detail; } catch (_) {} throw new Error(d); }
    if (audio) audio.pause();
    audio = new Audio(URL.createObjectURL(await r.blob()));
    await audio.play();
  });
  card.querySelector('[data-save]').onclick = (e) => act(e.target, async () => {
    if (!chosen()) throw new Error('Enter a blend first');
    const r = await put('/api/config/voice', { tts_voice: chosen(), tts_speed: Number(speed.value) });
    STATE.config = r.config;
    if (!r.voice_push) toast('Saved — applies when voice is enabled', 'ok');
    else if (r.voice_push !== 'applied') toast(r.voice_push, 'bad'); else toast('Voice switched', 'ok');
    route();
  });
  return card;
}

RENDER.reminders = async (root) => {
  root.append(await maintenanceCard());
};

RENDER.system = async (root) => {
  root.append(sectionCard('general', 'Identity', STATE.demoForced ? '<span class="err">Demo mode is forced on by the environment (started with <code>make demo</code> / <code>CYBERNET_DEMO=true</code>), so the toggle below has no effect until the server is restarted with <code>make dev</code>.</span>' : '', {}));
  const hudExtra = h('<div><h3>HUD key</h3></div>');
  hudExtra.append(generatedToken('hud_key', 'The HUD needs it while "Require HUD key" is on (the default).'));
  const url = h(`<div class="field wide" style="margin-top:12px"><span>Kiosk URL</span><div class="row"><input readonly value="${esc(location.origin)}/"><button class="btn small">Copy with Key</button></div><small>Chromium kiosk flags for the TV: --kiosk --autoplay-policy=no-user-gesture-required --use-fake-ui-for-media-stream</small></div>`);
  url.querySelector('button').onclick = async () => { const k = (await api('/api/secrets/hud_key/reveal')).value; await navigator.clipboard.writeText(location.origin + '/?key=' + encodeURIComponent(k)); toast('Copied', 'ok'); };
  hudExtra.append(url);
  root.append(sectionCard('hud', 'HUD', 'The wall display. Keep it LAN-only with an NPM access list; the key is an extra lock.', { extra: hudExtra, skip: ['containers_selected'] }));
  root.append(await containersCard());

  const pw = h(`<div class="card" data-key="password"><h2>Console password</h2><div class="form"><label class="field"><span>Current</span><input type="password" autocomplete="current-password"></label>
    <label class="field"><span>New (9+ characters)</span><input type="password" autocomplete="new-password"></label></div><div class="actions"><button class="btn primary">Change Password</button></div></div>`);
  pw.querySelector('.btn').onclick = (e) => act(e.target, async () => {
    const [c, n] = pw.querySelectorAll('input'); await post('/api/auth/password', { current: c.value, new: n.value }); c.value = n.value = '';
  }, 'Password changed — other sessions are signed out');
  root.append(pw);

  const sp = await api('/api/spend');
  root.append(h(`<div class="card" data-key="spend"><h2>Spend history</h2><div class="tbl-wrap"><table><tr><th>Day</th><th>Calls</th><th>USD</th></tr>${sp.days.map((d) => `<tr><td>${esc(d.day)}</td><td>${d.calls}</td><td>$${d.usd.toFixed(3)}</td></tr>`).join('') || '<tr><td colspan="3" class="muted">No spend yet.</td></tr>'}</table></div>
    <p class="muted">API docs: <a href="/api/docs" target="_blank">/api/docs</a></p></div>`));
};

// ---------- shell ----------
async function refresh() {
  STATE.snap = await api('/api/snapshot');
  try {
    const t = (await api('/api/tests')).tests || {};
    if (JSON.stringify(t) !== JSON.stringify(STATE.tests)) {
      STATE.tests = t;
      applyMarks();
      document.querySelectorAll('.card.cx').forEach((c) => c.refreshSummary && c.refreshSummary());
    }
  } catch (_) { /* marks are a nicety; keep the last ones */ }
  const s = STATE.snap;
  $('#mood-pill').textContent = s.status; $('#mood-pill').className = 'pill ' + (s.mood === 'alert' ? 'warn' : s.mood === 'busy' ? 'accent' : 'ok');
  $('#kill-pill').classList.toggle('hidden', !s.killswitch.tripped);
  $('#demo-pill').classList.toggle('hidden', !s.demo);
  $('#demo-pill').textContent = STATE.demoForced ? 'DEMO MODE · FORCED' : 'DEMO MODE';
  $('#demo-pill').title = STATE.demoForced ? 'Started with CYBERNET_DEMO=true (make demo). The console toggle cannot override it: restart with make dev.' : '';
  $('#brand-name').textContent = s.name;
  $('#brand-ver').textContent = s.version ? 'v' + s.version : '';
  nav();
}

async function boot() {
  const st = await api('/api/auth/status');
  if (!st.signed_in) return showLogin(st.setup_needed);
  const c = await api('/api/config');
  STATE.config = c.config; STATE.secrets = c.secrets; STATE.schema = c.schema; STATE.anthropicFromEnv = c.anthropic_from_env; STATE.demoForced = c.demo_forced; STATE.tests = c.tests || {};
  $('#login').classList.add('hidden'); $('#app').classList.remove('hidden');
  await refresh();
  route();
}

function showLogin(setup) {
  $('#app').classList.add('hidden'); $('#login').classList.remove('hidden');
  $('#login-title').textContent = setup ? 'Set a console password' : 'Sign in';
  $('#login-help').textContent = setup ? 'First run: enter the setup code printed in the server log, then choose the password for this console (9+ characters).' : 'Console for the homelab orchestrator.';
  $('#login-pw2-wrap').classList.toggle('hidden', !setup);
  $('#login-code-wrap').classList.toggle('hidden', !setup);
  $('#login-btn').textContent = setup ? 'Set password' : 'Sign in';
  $('#login-pw').setAttribute('autocomplete', setup ? 'new-password' : 'current-password');
  $('#login-form').onsubmit = async (e) => {
    e.preventDefault(); $('#login-err').textContent = '';
    const pw = $('#login-pw').value;
    try {
      if (setup) { if (pw !== $('#login-pw2').value) throw new Error('Passwords do not match'); await post('/api/auth/setup', { password: pw, code: $('#login-code').value.trim() }); }
      else await post('/api/auth/login', { password: pw });
      $('#login-pw').value = ''; boot();
    } catch (err) { $('#login-err').textContent = err.message; }
  };
}

$('#logout').onclick = async () => { await post('/api/auth/logout'); showLogin(false); };
window.addEventListener('hashchange', route);
setInterval(() => { if (!$('#app').classList.contains('hidden')) refresh().catch(() => {}); }, 15000);
boot();
