// ---------- live binding: snapshot -> HUD ----------
var C = { ok: '#3DDC97', warn: '#FFB547', idle: '#6E8FA6', bad: '#FF5F6D', accent: '#5FD4FF' };
// The HUD key arrives once as ?key=; keep it in this browser and take it out of the
// address bar so it doesn't linger in history or get shared with a screenshot.
var KEY = (function () {
  var params = new URLSearchParams(location.search), k = params.get('key');
  try {
    if (k) { localStorage.setItem('hud_key', k); params.delete('key'); history.replaceState(null, '', location.pathname + (params.toString() ? '?' + params : '') + location.hash); }
    else k = localStorage.getItem('hud_key');
  } catch (e) { /* storage blocked: fall back to the URL key */ }
  return k;
})();
var Q = KEY ? ('?key=' + encodeURIComponent(KEY)) : '';
var $ = function (id) { return document.getElementById(id); };
var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]; }); };
var snap = null, lastBoot = '', lastDisconnect = 0, connected = false;

var STATE_COLOR = { ONLINE: C.ok, STARTING: C.accent, RESTART: C.warn, DEGRADED: C.warn, DOWN: C.bad, PARTIAL: C.warn, STOPPED: C.warn, UNREACHABLE: C.bad, EMPTY: C.idle };
var VERB = { add_media: 'add', merge_renovate_pr: 'merge', run_renovate: 'renovate', restart_stack: 'restart', redeploy_stack: 'redeploy', write_inbox_note: 'note', email_report: 'email', calendar_reminder: 'remind', stand_down: 'stand down', rearm: 're-arm', converse: 'talk', escalate: 'escalate', request_owner: 'request', request_tom: 'request', config_change: 'config', secret_change: 'secret' };
var DECISION_COLOR = { executed: C.ok, proposed: C.accent, denied: C.warn, failed: C.bad };

// clock in the household's timezone
function tick() {
  var tz = (snap && snap.timezone) || undefined, d = new Date();
  try {
    var hm = new Intl.DateTimeFormat('en-GB', { timeZone: tz, hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(d).split(':');
    $('clock').textContent = hm[0] + ':' + hm[1];
    $('clock-s').textContent = ':' + hm[2];
    var parts = new Intl.DateTimeFormat('en-GB', { timeZone: tz, weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' }).formatToParts(d);
    var g = {}; parts.forEach(function (p) { g[p.type] = p.value; });
    $('date').textContent = (g.weekday + ' · ' + g.day + ' ' + g.month + ' ' + g.year).toUpperCase();
  } catch (e) { /* bad tz string: keep last value */ }
  if (!connected && lastDisconnect && Date.now() - lastDisconnect > 5000) $('linklost').style.display = 'flex';
}
setInterval(tick, 1000); tick();

function arc(pct) { var C2 = 2 * Math.PI * 248, span = C2 * 70 / 360; return (span * (pct || 0) / 100).toFixed(1) + ' ' + C2.toFixed(1); }

// Every animation scales with the console's HUD motion speed (default 0.5).
var SPEED = 0.5;
window.HUD_SPEED = SPEED;
window.HUD_PULSE = 0.6;
var BASE_DUR = { 'spin-a': 48, 'spin-b': 30, 'spin-c': 16, 'spin-t': 120, 'drift': 7, 'pulse': 2.4 };
function applySpeed(speed) {
  if (!speed || speed === SPEED && window.HUD_SPEED === speed && applySpeed.done) return;
  SPEED = window.HUD_SPEED = speed; applySpeed.done = true;
  Object.keys(BASE_DUR).forEach(function (cls) {
    var els = document.getElementsByClassName(cls);
    for (var i = 0; i < els.length; i++) els[i].style.animationDuration = (BASE_DUR[cls] / speed) + 's';
  });
}

function setMood(mood, bpm) {
  orb.props.mood = mood;
  var cfg = orb.moodCfg(), color = cfg.color;
  var hud = $('hud');
  hud.style.setProperty('--accent', color);
  hud.style.setProperty('--accent-glow', color + '99');
  var period = cfg.period / SPEED;
  $('breathe').style.animationDuration = period + 's';
  $('rip1').style.animationDuration = (period * 2) + 's';
  $('rip2').style.animationDuration = (period * 2) + 's';
  $('rip2').style.animationDelay = period + 's';
  $('ecg').style.animationDuration = ((mood === 'calm' ? 5 : mood === 'busy' ? 2.6 : 1.6) / SPEED) + 's';
  $('bpm').textContent = Math.round(60 / period);
}

// ---------- left sidebar: rotating screens; the orb always stays on screen ----------
// Screens come from the console (HUD -> Left screens). A screen with nothing to show is
// skipped, so a fresh install never sits on an empty panel.
var LEFT = { idx: 0, since: Date.now(), shown: null };
var LEFT_TITLE = { environments: 'ENVIRONMENTS', containers: 'CONTAINERS', proxmox: 'PROXMOX' };
var ENV_COLOR = { UP: C.ok, DOWN: C.bad, ERROR: C.bad, PROVISIONING: C.accent, UNKNOWN: C.idle };

function pctBar(v, warnAt) {       // one thin bar in the HUD's style; amber at/over warnAt
  var col = v != null && v >= (warnAt || 80) ? C.warn : 'var(--accent)';
  return '<div class="bar"><div style="width:' + Math.max(v ? 2 : 0, Math.min(100, v || 0)) + '%;background:' + col + ';box-shadow:0 0 6px ' + col + '"></div></div>';
}
function proxmoxSide(s) {          // whichever orb side is the Proxmox host
  var d = s.devices || {};
  return ['left', 'right'].map(function (k) { return d[k]; }).filter(function (x) { return x && x.kind === 'proxmox'; })[0] || null;
}
function leftScreens(s) {
  var want = (s.hud && s.hud.left_screens) || ['environments', 'containers', 'proxmox'];
  return want.filter(function (k) {
    if (k === 'environments') return (s.environments || []).length > 0;
    if (k === 'containers') return (s.containers || []).length > 0;
    if (k === 'proxmox') { var px = proxmoxSide(s); return !!(px && px.ok); }
    return false;
  });
}

function screenEnvironments(s) {
  var envs = s.environments || [], src = (s.sources || {}).portainer || {};
  $('left-meta').textContent = src.fresh === false ? 'STALE' : 'PORTAINER';
  return envs.map(function (e) {
    var col = ENV_COLOR[e.status] || C.idle;
    if (e.status === 'UP' && e.unhealthy) col = C.warn;          // up, but something inside is sick
    // Unreachable: counts are unknown; Portainer's old snapshot only says what was last seen.
    var ls = e.last_seen, at = ls && ls.ts ? new Date(ls.ts * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : '';
    var live = '<span style="color:#EAF8FF">' + (e.running == null ? '-' : e.running) + '</span> RUNNING · ' + (e.stopped || 0) + ' STOPPED' +
      (e.unhealthy ? ' · <span style="color:' + C.warn + '">' + e.unhealthy + ' UNHEALTHY</span>' : '');
    var counts = (ls ? 'UNKNOWN · LAST SEEN ' + (ls.running == null ? '-' : ls.running) + ' RUNNING' + (at ? ' AT ' + at : '') : live) +
      ' · ' + e.stacks + ' STACK' + (e.stacks === 1 ? '' : 'S');
    var hw = [e.cpus ? e.cpus + ' CPU' : null, e.memory_gb ? e.memory_gb + ' GB' : null,
      e.images != null ? e.images + ' IMG' : null, e.volumes != null ? e.volumes + ' VOL' : null].filter(Boolean).join(' · ');
    var ver = [e.docker_version ? 'DOCKER ' + e.docker_version : null, e.agent_version ? 'AGENT ' + e.agent_version : null].filter(Boolean).join(' · ');
    return '<div class="ctr" style="border-left-color:' + col + '"><div class="top"><div class="nm">' + esc(e.name) + '</div>' +
      '<div class="st" style="color:' + col + ';text-shadow:0 0 6px ' + col + '">' + esc(e.status) + '</div></div>' +
      '<div class="row2">' + counts + '</div>' +
      (hw ? '<div class="row3">' + esc(hw) + '</div>' : '') + (ver ? '<div class="row3">' + esc(ver) + '</div>' : '') + '</div>';
  }).join('');
}

function screenContainers(s) {     // busiest (or pinned) containers, as the right panel showed them
  var list = s.containers || [], hosts = {}, src = (s.sources || {})[s.containers_source || 'prometheus'] || {};
  list.forEach(function (c) { hosts[c.host] = 1; });
  $('left-title').textContent = s.containers_pinned ? 'CONTAINERS' : 'TOP CONTAINERS';
  $('left-meta').textContent = src.fresh === false ? 'STALE' : Object.keys(hosts).length + ' HOSTS';
  var max = Math.max(5, Math.max.apply(null, list.map(function (c) { return c.cpu || 0; })));
  return list.slice(0, 8).map(function (c) {
    if (c.missing || c.cpu == null) {
      // No figures: say what Portainer knows, so missing metrics never read as a stopped container.
      var word = c.state === 'running' ? 'RUNNING · NO METRICS' : c.state === 'unknown' ? 'STATE UNKNOWN' : 'NOT RUNNING';
      return '<div class="ctr" style="border-left-color:' + C.idle + ';opacity:.6"><div class="top"><div class="nm">' + esc(c.name) + '</div><div class="host">' + esc((c.host || '').toUpperCase()) + '</div></div>' +
        '<div class="row2"><span style="color:' + C.idle + '">' + word + '</span></div></div>';
    }
    var col = c.cpu >= 50 ? C.warn : C.accent;
    return '<div class="ctr" style="border-left-color:' + col + '"><div class="top"><div class="nm">' + esc(c.name) + '</div><div class="host">' + esc((c.host || '').toUpperCase()) + '</div></div>' +
      '<div class="row2"><div class="bar"><div style="width:' + Math.max(2, Math.min(100, c.cpu / max * 100)) + '%;background:' + col + ';box-shadow:0 0 6px ' + col + '"></div></div>' +
      '<span style="width:48px;text-align:right;color:#EAF8FF">' + c.cpu.toFixed(1) + '%</span><span style="width:62px;text-align:right">' + (c.mem_mb == null ? '' : (c.mem_mb >= 1000 ? (c.mem_mb / 1000).toFixed(1) + ' GB' : c.mem_mb + ' MB')) + '</span></div></div>';
  }).join('');
}

function screenAlien(s) {          // Proxmox: every LXC (no VMs); its storage pools are on the right
  var px = proxmoxSide(s) || {};
  var lxcs = (px.guests || []).filter(function (g) { return g.kind === 'lxc'; });
  $('left-title').textContent = (px.label || 'proxmox').toUpperCase();
  $('left-meta').textContent = 'PROXMOX · ' + lxcs.length + ' LXC';
  var rows = lxcs.map(function (g) {
    var on = g.status === 'running', col = on ? C.ok : C.idle;
    var trio = on ? '<div class="trio">' + [['CPU', g.cpu == null ? null : Math.round(g.cpu)], ['MEM', g.mem_pct], ['DISK', g.disk_pct]].map(function (m) {
      return '<div><div style="display:flex;justify-content:space-between"><span>' + m[0] + '</span><span style="color:#EAF8FF">' + (m[1] == null ? '--' : m[1] + '%') + '</span></div>' + pctBar(m[1], m[0] === 'CPU' ? 80 : 85) + '</div>';
    }).join('') + '</div>' : '';
    return '<div class="ctr" style="border-left-color:' + col + (on ? '' : ';opacity:.6') + '"><div class="top"><div class="nm"><span class="mono" style="font-size:12px;color:#7FA9C4">' + esc(g.id) + '</span> ' + esc(g.name) + '</div>' +
      '<div class="st" style="color:' + col + '">' + esc((g.status || '').toUpperCase()) + '</div></div>' + trio + '</div>';
  }).join('');
  return rows;
}

function renderLeft(s) {
  var screens = leftScreens(s), body = $('left-body');
  if (!screens.length) { $('left-title').textContent = 'ENVIRONMENTS'; $('left-meta').textContent = ''; $('left-dots').innerHTML = ''; body.innerHTML = '<div class="empty">NO DATA YET</div>'; return; }
  var name = screens[LEFT.idx % screens.length];
  $('left-dots').innerHTML = screens.length > 1 ? screens.map(function (k) { return '<span class="' + (k === name ? 'on' : '') + '" title="' + k + '"></span>'; }).join('') : '';
  $('left-title').textContent = LEFT_TITLE[name];
  body.innerHTML = name === 'environments' ? screenEnvironments(s) : name === 'containers' ? screenContainers(s) : screenAlien(s);
  var src = (s.sources || {})[name === 'proxmox' ? 'devices' : name === 'containers' ? (s.containers_source || 'prometheus') : 'portainer'] || {};
  $('left').style.opacity = src.fresh === false ? 0.55 : 1;     // dim the whole panel when its data is stale
  LEFT.shown = name;
}
function leftTick() {               // advance the rotation with a short fade
  if (!snap) return;
  var screens = leftScreens(snap);
  if (screens.length < 2) return;
  // Hold still while someone is typing or a Chief panel is up, like the old page rotation.
  if ($('chatbox').classList.contains('open') || snap.panel) { LEFT.since = Date.now(); return; }
  var dwell = ((snap.hud && snap.hud.left_seconds) || 20) * 1000;
  if (Date.now() - LEFT.since < dwell) return;
  LEFT.since = Date.now();
  var body = $('left-body');
  body.classList.add('fading');
  setTimeout(function () { LEFT.idx = (LEFT.idx + 1) % screens.length; renderLeft(snap); body.classList.remove('fading'); }, 600);
}
setInterval(leftTick, 1000);

// ---------- right sidebar: Recently added (Sonarr/Radarr), compact so the orb stays clear ----------
function timeAgo(iso) {
  if (!iso) return '';
  var s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + ' MIN AGO';
  if (s < 86400) return Math.round(s / 3600) + ' H AGO';
  return Math.round(s / 86400) + ' D AGO';
}
var RIGHT = { idx: 0, since: Date.now() };
var RIGHT_TITLE = { recent: 'RECENTLY ADDED', storage: 'STORAGE', folders: 'FOLDERS', calendar: 'CALENDAR' };
function rightScreens(s) {
  var want = (s.hud && s.hud.right_screens) || ['recent', 'storage', 'folders'];
  return want.filter(function (k) {
    if (k === 'recent') return true;
    if (k === 'storage') return storageDevices(s).length > 0;
    if (k === 'folders') return !!folderDevice(s);
    if (k === 'calendar') return !!s.calendar;   // null until iCloud is on and the cache has filled
    return false;
  });
}
function renderRight(s) {
  var screens = rightScreens(s);
  // A reminder in its window pins the calendar, whatever the rotation was showing.
  if (calAlert(s) && screens.indexOf('calendar') >= 0) RIGHT.idx = screens.indexOf('calendar');
  var name = screens.length ? screens[RIGHT.idx % screens.length] : 'recent';
  $('right-dots').innerHTML = screens.length > 1 ? screens.map(function (k) { return '<span class="' + (k === name ? 'on' : '') + '" title="' + k + '"></span>'; }).join('') : '';
  $('right-title').textContent = RIGHT_TITLE[name];
  if (name === 'storage') renderStorage(s); else if (name === 'folders') renderFolders(s); else if (name === 'calendar') renderCalendar(s); else renderRecent(s);
  var stale = name === 'calendar' ? calStale(s) : ((s.sources || {})[name === 'recent' ? 'media' : 'devices'] || {}).fresh === false;
  $('right').style.opacity = stale ? 0.55 : 1;
}
function rightTick() {
  if (!snap) return;
  var screens = rightScreens(snap);
  if (screens.length < 2) return;
  if ($('chatbox').classList.contains('open') || snap.panel) { RIGHT.since = Date.now(); return; }
  if (calAlert(snap)) { RIGHT.since = Date.now(); return; }   // hold the calendar during a reminder
  var dwell = ((snap.hud && snap.hud.right_seconds) || 20) * 1000;
  if (Date.now() - RIGHT.since < dwell) return;
  RIGHT.since = Date.now();
  var body = $('recent-list');
  body.classList.add('fading');
  setTimeout(function () { RIGHT.idx = (RIGHT.idx + 1) % screens.length; renderRight(snap); body.classList.remove('fading'); }, 600);
}
setInterval(rightTick, 1000);

// ---------- right sidebar: storage (one block per orb device) and the NAS's folders ----------
function storageDevices(s) {
  var d = s.devices || {};
  return ['left', 'right'].map(function (k) { return d[k]; }).filter(function (x) {
    return x && x.ok && x.kind !== 'off' && (x.storages || []).length;
  });
}
function folderDevice(s) {         // the node_exporter side whose folder-sizes sidecar reports folders
  var d = s.devices || {};
  return ['left', 'right'].map(function (k) { return d[k]; }).filter(function (x) {
    return x && x.ok && x.kind === 'node_exporter' && (x.folders || []).length;
  })[0] || null;
}
function fmtSize(gb) {
  if (gb == null) return '--';
  if (gb >= 1000) return (gb / 1000).toFixed(gb >= 10000 ? 1 : 2) + ' TB';
  return (gb >= 100 ? Math.round(gb) : Number(gb).toFixed(1)) + ' GB';
}
function storRow(st) {
  return '<div class="stor"><span class="nm">' + esc(st.name) + '</span>' + pctBar(st.used_pct, 85) +
    '<span style="text-align:right;color:' + (st.used_pct >= 85 ? C.warn : '#EAF8FF') + '">' + (st.used_pct == null ? '--' : st.used_pct + '%') + '</span>' +
    '<span class="sz">' + fmtSize(st.used_gb) + ' / ' + fmtSize(st.size_gb) + ' · ' + esc((st.type || '').toUpperCase()) + (st.shared ? ' · SHARED' : '') + '</span></div>';
}
function renderStorage(s) {
  var devs = storageDevices(s);
  $('recent-meta').textContent = devs.length + ' DEVICE' + (devs.length === 1 ? '' : 'S');
  $('recent-list').innerHTML = devs.map(function (dev) {
    var pools = dev.storages || [], n = pools.length;
    var kind = dev.kind === 'proxmox' ? 'PROXMOX · ' + n + ' POOL' + (n === 1 ? '' : 'S') : n + ' VOLUME' + (n === 1 ? '' : 'S');
    return '<div class="stor-h"><span class="dev">' + esc((dev.label || '').toUpperCase()) + '</span><span class="meta">' + kind + '</span></div>' + pools.map(storRow).join('');
  }).join('') || '<div class="empty">NO STORAGE DATA</div>';
}
function renderFolders(s) {         // NAS top-level folders, grouped by volume, biggest first
  var dev = folderDevice(s);
  if (!dev) { $('recent-list').innerHTML = '<div class="empty">FOLDER SIZES NOT SET UP</div>'; return; }
  var folders = dev.folders || [], vols = {}, order = [];
  folders.forEach(function (f) { if (!vols[f.volume]) { vols[f.volume] = []; order.push(f.volume); } vols[f.volume].push(f); });
  order.sort();
  var info = {}; (dev.storages || []).forEach(function (st) { info[st.name] = st; });
  $('right-title').textContent = (dev.label || 'NAS').toUpperCase() + ' FOLDERS';
  $('recent-meta').textContent = dev.folders_ts ? 'SCANNED ' + timeAgo(new Date(dev.folders_ts * 1000).toISOString()) : folders.length + ' FOLDERS';
  var PER_VOLUME = 4;               // keeps five volumes on one panel
  $('recent-list').innerHTML = order.map(function (vol) {
    var list = vols[vol], st = info[vol], top = list.slice(0, PER_VOLUME), rest = list.slice(PER_VOLUME);
    var maxGb = Math.max(0.1, list[0].used_gb);
    var html = '<div class="stor-h"><span class="dev" style="font-size:11px">' + esc(vol.replace(/^\//, '').toUpperCase()) + '</span><span class="meta">' +
      (st ? fmtSize(st.used_gb) + ' / ' + fmtSize(st.size_gb) + ' · ' + st.used_pct + '%' : '') + '</span></div>';
    html += top.map(function (f) {
      return '<div class="fold"><span class="nm">' + esc(f.name) + '</span>' + pctBar(f.used_gb / maxGb * 100, 101) + '<span class="v">' + fmtSize(f.used_gb) + '</span></div>';
    }).join('');
    if (rest.length) html += '<div class="fold"><span class="nm" style="color:#7FA9C4">+' + rest.length + ' MORE</span><span></span><span class="v" style="color:#7FA9C4">' + fmtSize(rest.reduce(function (t, f) { return t + f.used_gb; }, 0)) + '</span></div>';
    return html;
  }).join('');
}

function renderRecent(s) {
  var recent = ((s.media || {}).recent || []).slice(0, 7), src = (s.sources || {}).media || {};
  $('recent-meta').textContent = src.fresh === false ? 'STALE' : '*ARR';
  $('recent-list').innerHTML = recent.length ? recent.map(function (r) {
    var img = r.poster ? '<img src="' + esc(r.poster) + '" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">' : '';
    return '<div class="rec"><div class="thumb"><div class="ph">' + (r.kind === 'tv' ? 'TV' : 'FILM') + '</div>' + img + '</div>' +
      '<div class="body"><div class="t">' + esc(r.title) + '</div><div class="d">' + esc(r.detail || '') + '</div>' +
      '<div class="w">' + (r.kind === 'tv' ? 'TV' : 'MOVIE') + ' · ' + timeAgo(r.when) + (r.quality ? ' · ' + esc(r.quality) : '') + '</div></div></div>';
  }).join('') : '<div class="empty">NOTHING IMPORTED RECENTLY</div>';
}

// ---------- right sidebar: calendar (iCloud today + tomorrow, from the server's 30-day cache) ----------
// Events arrive with epoch stamps (start_ts, end_ts, leave_ts) and hud_color, a calendar
// colour the server already lightened to be readable here. Finished events drop off.
var CAL_ROWS = 7;                      // rows that fit beside the orb; the rest collapse to "+N MORE"
var CAL_STALE_S = 1800;                // cache older than 30 min (iCloud failing) dims the panel
function nowS() { return Date.now() / 1000; }
function calDue(e) { return e.leave_ts || e.start_ts; }   // the moment that matters: out the door, else the start
function calStale(s) { var c = s.calendar; return !!c && c.age_s != null && c.age_s > CAL_STALE_S; }
function calAlert(s) {                 // the soonest timed event inside its reminder window, or null
  var c = s && s.calendar; if (!c) return null;
  var win = (c.remind_min || 15) * 60, t = nowS(), best = null;
  (c.today || []).concat(c.tomorrow || []).forEach(function (e) {
    var due = calDue(e);
    if (e.all_day || !due) return;
    if (t >= due - win && t < due && (!best || due < calDue(best))) best = e;
  });
  return best;
}
function calLive(list) {               // drop timed events that have already ended (all-day ones stay)
  var t = nowS();
  return (list || []).filter(function (e) { return e.all_day || (e.end_ts || e.start_ts || 0) > t; });
}
function fmtTravel(m) {                // 70 -> "1H10", 20 -> "20M"
  var h = Math.floor(m / 60), r = m % 60;
  return h ? h + 'H' + (r < 10 ? '0' : '') + r : r + 'M';
}
function calDayLabel(offset, tz) {     // "TODAY · SAT 7 NOV" in the HUD's timezone
  var d = new Date(Date.now() + offset * 86400000);
  var txt = new Intl.DateTimeFormat('en-GB', { weekday: 'short', day: 'numeric', month: 'short', timeZone: tz }).format(d);
  return (offset ? 'TOMORROW · ' : 'TODAY · ') + txt.replace(',', '').toUpperCase();
}
function calRow(e, alert) {
  var sub = [e.calendar, e.location].filter(Boolean).join(' · ').toUpperCase();
  var leave = e.leave_by
    ? '<div class="lv' + (alert === e ? ' due' : '') + '">↳ LEAVE ' + esc(e.leave_by) + ' · ' + fmtTravel(e.travel_min || 0) + ' DRIVE</div>'
    : '';
  return '<div class="cal-row" style="--c:' + esc(e.hud_color || '#9CC6DE') + '">' +
    '<span class="tm">' + (e.all_day ? 'ALL' : esc(e.start)) + '</span>' +
    '<div style="min-width:0"><div class="sb">' + esc(e.subject || '(no title)') + '</div>' +
    (sub ? '<div class="dt">' + esc(sub) + '</div>' : '') + leave + '</div></div>';
}
function renderCalendar(s) {
  var c = s.calendar || {}, alert = calAlert(s), age = c.age_s;
  var ageTxt = age == null ? '' : ' · ' + (age < 60 ? 'NOW' : Math.round(age / 60) + 'M');
  $('recent-meta').textContent = (calStale(s) ? 'STALE' : 'ICLOUD') + ageTxt;

  var html = '', budget = CAL_ROWS;
  if (alert) {
    var mins = Math.max(1, Math.ceil((calDue(alert) - nowS()) / 60));
    html += '<div id="cal-alert"><span class="when">' + (alert.leave_ts ? 'LEAVE' : 'STARTS') + ' IN ' + mins + ' MIN</span>' +
      '<span class="what">' + esc(alert.subject) + '</span></div>';
    budget -= 1;
  }
  var today = calLive(c.today), tomorrow = c.tomorrow || [];
  // Today gets the room it needs, but always leaves one row for tomorrow if tomorrow has anything.
  var caps = [Math.max(1, budget - (tomorrow.length ? 1 : 0))];
  [[0, today], [1, tomorrow]].forEach(function (pair) {
    var off = pair[0], list = pair[1];
    html += '<div class="cal-day"><span>' + calDayLabel(off, s.timezone) + '</span><span>' + list.length + '</span></div>';
    if (!list.length) { html += '<div class="empty">' + (off ? 'NOTHING SCHEDULED' : 'NOTHING ELSE TODAY') + '</div>'; return; }
    var show = list.slice(0, off ? Math.max(1, budget) : caps[0]);
    budget -= show.length;
    html += show.map(function (e) { return calRow(e, alert); }).join('');
    if (list.length > show.length) html += '<div class="empty">+' + (list.length - show.length) + ' MORE</div>';
  });
  $('recent-list').innerHTML = html;
}

function renderActions(s) {
  var a = s.actions || [], gw = s.killswitch && s.killswitch.tripped ? 'STOOD DOWN' : (s.agents && s.agents.budget_reached ? 'BUDGET SPENT' : 'ARMED');
  $('gw-meta').textContent = gw;
  $('gw-meta').style.color = gw === 'ARMED' ? '#7FA9C4' : C.warn;
  $('act-list').innerHTML = a.length ? a.slice(0, 4).map(function (x) {
    var t = x.ts ? new Date(x.ts).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: s.timezone }) : '';
    var col = DECISION_COLOR[x.decision] || '#8FB8D2';
    return '<div class="act"><span class="t">' + t + '</span><span class="d" style="color:' + col + '">' + esc((x.decision || '').toUpperCase().slice(0, 4)) + '</span><span>' + esc(VERB[x.action] || x.action.replace(/_/g, ' ')) + ' · ' + esc(String(x.target || '').split('/').pop()) + '</span></div>';
  }).join('') : '<div class="empty">NO ACTIONS YET</div>';
}

function renderBoot(s) {
  // Data feeds: Portainer, Prometheus, Gitea, Kea (snapshot.source_health). A feed that's
  // switched off isn't counted, so 4/4 means four live feeds.
  var src = s.sources || {}, on = Object.keys(src).filter(function (k) { return src[k].error !== 'disabled'; });
  var fresh = on.filter(function (k) { return src[k].fresh; }).length, total = on.length;
  var voice = s.voice && s.voice.enabled ? (voiceLive ? 'ONLINE' : 'STANDBY') : 'OFF';
  // One fact per line, so neither the feed count nor the voice state gets cut off.
  var lines = [
    ['> init ' + (s.name || 'cybernet').toLowerCase() + ' core ', 'OK'],
    ['> data feeds ' + fresh + '/' + total + ' ', fresh === total ? 'LIVE' : 'PARTIAL'],
    ['> voice ', voice]
  ];
  var key = JSON.stringify(lines);
  if (key === lastBoot) return;
  var first = !lastBoot; lastBoot = key;
  $('boot').innerHTML = lines.map(function (l, i) {
    var dots = Array(Math.max(3, 30 - l[0].length - l[1].length)).join('.');
    var txt = esc(l[0]) + dots + ' <span style="color:var(--accent)">' + esc(l[1]) + '</span>';
    // Type out exactly this line's width: a fixed 33ch clipped 'STANDBY' to 'STANDB'.
    var w = l[0].length + dots.length + 1 + l[1].length + 1;
    return first ? '<div><span class="type" style="--w:' + w + 'ch;animation:typing .9s steps(' + w + ') ' + (0.4 + i * 1.1) + 's forwards">' + txt + '</span></div>' : '<div>' + txt + '</div>';
  }).join('');
}

// Footer: a live greeting, then a rotation of ticker lines (status, latest action,
// requests, weather, busiest container, the morning brief). While you talk to the
// assistant, the question and its reply take over.
var tickIdx = 0, tickShown = '', lastTickAt = 0;
function greeting(s) {
  var tz = s.timezone, h = 12;
  try { h = parseInt(new Intl.DateTimeFormat('en-GB', { timeZone: tz, hour: '2-digit', hour12: false }).format(new Date()), 10); } catch (e) {}
  return 'Good ' + (h < 12 ? 'morning' : h < 18 ? 'afternoon' : 'evening') + ', ' + (s.owner || '') + '.';
}
function setFooter(head, body) {
  var g = $('greet'), t = $('brief');
  if (g.textContent !== head) {
    g.textContent = head;
    g.style.animation = 'none'; void g.offsetWidth;
    g.style.setProperty('--w', (head.length + 1) + 'ch');
    g.style.animation = 'typing .8s steps(' + head.length + ') forwards, caret .8s step-end infinite';
  }
  if (t.textContent !== body) {
    t.style.opacity = 0;
    setTimeout(function () { t.textContent = body; t.style.animation = 'none'; t.style.opacity = 1; }, 450);
  }
}
function renderBrief(s) {
  var v = s.voice || {}, ex = s.last_exchange;
  if (v.state === 'thinking') { setFooter('You asked…', '“' + (v.text || (ex && ex.q) || '') + '”'); return; }
  if (ex && ex.a && (v.state === 'speaking' || v.state === 'listening' || v.state === 'idle')) { setFooter((s.name || 'Cybernet').replace(/^./, function (c) { return c; }) + ':', ex.a); return; }
  var lines = s.ticker || [];
  if (!lines.length) { setFooter(greeting(s), (s.brief || {}).text || ''); return; }
  var period = ((s.hud && s.hud.ticker_seconds) || 12) * 1000;
  if (Date.now() - lastTickAt >= period || tickIdx >= lines.length) {
    tickIdx = lastTickAt ? (tickIdx + 1) % lines.length : 0;
    lastTickAt = Date.now();
  }
  setFooter(greeting(s), lines[tickIdx % lines.length]);
}
// Rotate even between snapshots.
setInterval(function () { if (snap) renderBrief(snap); }, 1000);

// The four arcs: left device (top-left, bottom-left) and right device (top-right,
// bottom-right). The arc element ids are the original v6 slots, named by position.
var SLOTS = { leftTop: 'network', leftBottom: 'storage', rightTop: 'cpu', rightBottom: 'memory' };
var METRIC_NAME = { cpu: 'CPU', memory: 'MEMORY', storage: 'STORAGE', network: 'NETWORK' };
function setArc(slot, value, label, offline) {
  var warn = value != null && value >= 80;
  $('arc-' + slot).setAttribute('stroke-dasharray', arc(value));
  $('arc-' + slot).setAttribute('stroke', warn ? C.warn : 'var(--accent)');
  $('v-' + slot).textContent = value == null ? '--' : value + '%';
  $('v-' + slot).style.color = offline ? C.idle : warn ? C.warn : '#EAF8FF';
  var lab = $('v-' + slot).nextElementSibling;
  if (lab && lab.textContent !== label) lab.textContent = label;
  if (lab) lab.style.color = offline ? C.bad : '#9CC6DE';
}
function renderArcs(s) {
  var m = s.metrics || {}, d = s.devices;
  ['left', 'right'].forEach(function (side) {
    var dev = d && d[side], on = dev && dev.kind !== 'off';
    // The device name shows once per side, between its CPU figure and its network figures.
    // Say what's actually wrong: a timed-out API isn't a dead host.
    var err = dev.error || '';
    var why = on && !dev.ok ? (/not set/i.test(err) ? ' · NOT SET UP' : /^(Read|Write|Pool)Timeout/.test(err) ? ' · API TIMEOUT' : /401|403/.test(err) ? ' · LOGIN REFUSED' : ' · OFFLINE') : '';
    var nameEl = $('dname-' + side), name = on ? (dev.label || side).toUpperCase() + why : '';
    if (nameEl.textContent !== name) nameEl.textContent = name;
    nameEl.style.color = on && !dev.ok ? C.bad : 'var(--accent)';
    ['top', 'bottom'].forEach(function (pos) {
      var slot = SLOTS[side + (pos === 'top' ? 'Top' : 'Bottom')];
      if (on) {
        var metric = dev[pos] || 'cpu';
        setArc(slot, dev.ok ? dev[metric] : null, METRIC_NAME[metric], !dev.ok);
      } else {
        setArc(slot, m[slot], METRIC_NAME[slot], false);   // no device: the combined homelab figure
      }
    });
  });
}

// ---------- network ring: left device on the left half, right device on the right ----------
// Log scale against the link speed (100 kb/s = empty, full link = full) so everyday
// traffic is visible. Each sweep can cover up to 88 degrees of its quarter.
var NET_MAX = 88, NET_GAP = 2, NET_R = 290;
var NET = { target: { left: { in: 0, out: 0 }, right: { in: 0, out: 0 } },
            cur:    { left: { in: 0, out: 0 }, right: { in: 0, out: 0 } } };
function netFrac(bps, linkBps) {
  if (bps == null || !linkBps) return 0;
  var f = Math.log10(Math.max(bps, 1e5) / 1e5) / Math.log10(linkBps / 1e5);
  return Math.max(0, Math.min(1, f));
}
function netFmt(bps) {             // -> [number, unit] so the unit can be drawn smaller
  if (bps == null) return ['--', ''];
  if (bps >= 1e9) return [(bps / 1e9).toFixed(2), ' Gb/s'];
  if (bps >= 1e6) return [String(Math.round(bps / 1e6)), ' Mb/s'];
  return [String(Math.round(bps / 1e3)), ' kb/s'];
}
function renderNet(s) {
  var d = s.devices || {};
  ['left', 'right'].forEach(function (side) {
    var dev = d[side], ok = dev && dev.ok && dev.kind !== 'off';
    var link = ((dev && dev.link_mbps) || 1000) * 1e6;
    ['in', 'out'].forEach(function (dir) {
      var bps = ok ? dev['net_' + dir + '_bps'] : null;
      NET.target[side][dir] = netFrac(bps, link) * NET_MAX;
      var v = netFmt(bps);
      $('nv-' + side + '-' + dir).textContent = v[0];
      $('nu-' + side + '-' + dir).textContent = v[1];
      $('nv-' + side + '-' + dir).style.color = ok ? '#EAF8FF' : C.idle;
      var lab = dir === 'in' ? '▼ IN' : '▲ OUT';
      if ($('nlab-' + side + '-' + dir).textContent !== lab) $('nlab-' + side + '-' + dir).textContent = lab;
    });
  });
}
// Angle convention: 0 = top, clockwise, in the orb SVG's 560x560 viewBox.
function netPt(a) { var r = (a - 90) * Math.PI / 180; return [280 + NET_R * Math.cos(r), 280 + NET_R * Math.sin(r)]; }
function netArc(a0, a1) {          // SVG arc path between two angles (either order)
  var lo = Math.min(a0, a1), hi = Math.max(a0, a1);
  if (hi - lo < 0.3) return '';
  var p0 = netPt(lo), p1 = netPt(hi);
  return 'M' + p0[0].toFixed(1) + ' ' + p0[1].toFixed(1) + ' A' + NET_R + ' ' + NET_R + ' 0 0 1 ' + p1[0].toFixed(1) + ' ' + p1[1].toFixed(1);
}
function drawNet() {
  ['left', 'right'].forEach(function (side) {
    var sgn = side === 'left' ? -1 : 1, cur = NET.cur[side], tgt = NET.target[side];
    cur.in += (tgt.in - cur.in) * 0.06;        // ease toward the latest reading
    cur.out += (tgt.out - cur.out) * 0.06;
    // in: from the top, sweeping down this side; out: from the bottom, sweeping up
    var inEnd = sgn * (NET_GAP + cur.in), outEnd = sgn * (180 - NET_GAP - cur.out);
    $('nr-' + side + '-in').setAttribute('d', netArc(sgn * NET_GAP, inEnd));
    $('nr-' + side + '-out').setAttribute('d', netArc(outEnd, sgn * (180 - NET_GAP)));
    [['in', inEnd, cur.in], ['out', outEnd, cur.out]].forEach(function (t) {
      var tip = $('nr-' + side + '-' + t[0] + '-tip'), p = netPt(t[1]);
      tip.setAttribute('cx', p[0].toFixed(1)); tip.setAttribute('cy', p[1].toFixed(1));
      tip.setAttribute('opacity', t[2] > 0.5 ? '1' : '0');   // hide the tip when there is no traffic
    });
  });
  requestAnimationFrame(drawNet);
}
requestAnimationFrame(drawNet);

function renderWeather(s) {
  var w = s.weather, box = $('wx');
  if (!w || w.temp == null) { box.style.display = 'none'; return; }
  box.style.display = 'flex';
  $('wx-icon').textContent = w.icon || '';
  $('wx-temp').textContent = w.temp + (w.unit || '°');
  $('wx-text').textContent = (w.text || '').toUpperCase() + (w.high != null ? '  ·  H ' + w.high + '  L ' + w.low : '');
  box.title = (w.place || '') + (w.rain_chance != null ? ' · ' + w.rain_chance + '% chance of rain' : '') + (w.wind != null ? ' · wind ' + w.wind + ' ' + w.wind_unit : '');
}

function renderPanel(s) {
  var p = s.panel, box = $('panelx');
  if (!p) { box.style.display = 'none'; return; }
  box.style.display = 'flex';
  $('px-title').textContent = (p.title || p.ref || p.kind).toUpperCase();
  $('px-kind').textContent = p.kind.toUpperCase() + (p.ref && p.title ? ' · ' + p.ref : '');
  $('px-body').textContent = p.body || '';
  $('px-graph').innerHTML = '';
  if (p.kind === 'graph') {
    fetch('/api/panel/graph' + Q).then(function (r) { return r.json(); }).then(function (g) {
      var pts = g.points || []; if (!pts.length) return;
      var vs = pts.map(function (x) { return x[1]; }), lo = Math.min.apply(null, vs), hi = Math.max.apply(null, vs), w = 520, h = 140;
      var d = pts.map(function (x, i) { return (i ? 'L' : 'M') + (i / (pts.length - 1) * w).toFixed(1) + ' ' + (h - (x[1] - lo) / ((hi - lo) || 1) * (h - 10) - 5).toFixed(1); }).join(' ');
      $('px-graph').innerHTML = '<svg width="' + w + '" height="' + h + '"><path d="' + d + '" fill="none" stroke="var(--accent)" stroke-width="2"/></svg>' +
        '<div class="meta">' + lo.toFixed(1) + ' – ' + hi.toFixed(1) + ' · last hour</div>';
    }).catch(function () {});
  }
}

// ---------- news audio ----------
// The gateway's play_news action leaves a command in the snapshot (s.audio) with a
// fresh id each time; act on each id once. Only a URL from the configured podcast feed
// ever gets here (the action takes no URL), so this never plays arbitrary audio.
var newsAudioId = null;
// A stable id per HUD device: voice sessions are named after it, so the Chief's
// session id tells the gateway which device asked, and only that one plays.
var HUD_DEVICE = (function () {
  try {
    var d = localStorage.getItem('cybernet-hud-device');
    if (!d) { d = Math.random().toString(36).slice(2, 12); localStorage.setItem('cybernet-hud-device', d); }
    return d;
  } catch (e) { return Math.random().toString(36).slice(2, 12); }
})();
function forThisHud(cmd) {
  return !cmd.origin || cmd.origin === 'voice-hud-' + HUD_DEVICE || cmd.origin === chatSession;
}
function stopNews() {
  var a = $('news-out'); a.pause(); a.removeAttribute('src'); a.load();
  $('newsbar').style.display = 'none';
}
function renderAudio(s) {
  var cmd = s.audio, a = $('news-out');
  if (cmd && cmd.id !== newsAudioId) {
    var first = newsAudioId === null;
    newsAudioId = cmd.id;
    if (!forThisHud(cmd)) cmd = {};   // another device asked: leave this one alone
    // On page load, don't replay a command that was already handled before a refresh.
    if (!first || (Date.now() / 1000 - cmd.id) < 30) {
      if (cmd.stop) stopNews();
      else if (cmd.url) {
        a.src = cmd.url; a.volume = 1;
        $('nb-text').textContent = ((cmd.show || 'NEWS') + ' · ' + (cmd.title || '')).toUpperCase();
        $('newsbar').style.display = 'flex';
        a.play().catch(function () { $('nb-text').textContent = 'TAP TO PLAY THE NEWS'; });
      }
    }
  }
  // Duck under the assistant: quiet while it listens, thinks or talks, so the mic hears you.
  if (!a.paused) a.volume = voiceState() === 'idle' ? 1 : 0.15;
}
$('newsbar').addEventListener('click', function () {
  var a = $('news-out');
  if (a.src && a.paused) a.play().catch(function () {}); else stopNews();   // a blocked autoplay needs one tap
});
$('news-out').addEventListener('ended', stopNews);

function render(s) {
  snap = s;
  pageVersion = pageVersion || s.version;  // the release this page was loaded with
  connected = true; $('linklost').style.display = 'none';
  $('hud-name').textContent = (s.name || 'FRIDAY').toUpperCase();
  $('hud-sub').textContent = s.subtitle || '';
  document.title = (s.name || 'Cybernet') + ' HUD';
  applySpeed((s.hud && s.hud.motion_speed) || 0.5);
  window.HUD_PULSE = (s.hud && s.hud.pulse_speed) || 0.6;
  setMood(s.mood, s.bpm);
  var stCol = s.mood === 'alert' ? C.warn : s.mood === 'busy' ? orb.moodCfg().color : (s.status === 'ALL SYSTEMS NOMINAL' ? C.ok : C.idle);
  $('st-text').textContent = s.status; $('st-text').style.color = stCol;
  $('st-dot').style.background = stCol; $('st-dot').style.boxShadow = '0 0 10px ' + stCol;
  var rq = (s.requests || {}).pending || 0;
  $('req-chip').style.display = rq ? 'block' : 'none';
  $('req-chip').textContent = rq + ' REQUEST' + (rq === 1 ? '' : 'S');

  renderArcs(s);
  renderNet(s);
  $('svc-up').textContent = (s.services || {}).up; $('svc-total').textContent = (s.services || {}).total;

  var r = s.renovate || {};
  $('ren-text').textContent = r.pending ? r.pending + ' PR' + (r.pending === 1 ? '' : 's') + ' PENDING' + (r.majors ? ' · ' + r.majors + ' MAJOR' : '') : 'UP TO DATE';
  $('ren-text').style.color = r.majors ? C.warn : r.pending ? C.accent : C.ok;
  $('lease-text').textContent = s.leases == null ? '—' : s.leases;

  renderLeft(s); renderRight(s); renderActions(s); renderBoot(s); renderBrief(s); renderPanel(s); renderWeather(s); renderAudio(s);

  var ring = (s.name || 'FRIDAY').toUpperCase() + ' · HOMELAB CORE · ' + s.status + ' · STACKS ' + (s.stacks || []).length + ' · PULSE ' + $('bpm').textContent + ' · ';
  $('ring-text').textContent = ring;
  $('frag1').textContent = 'LEASES · ' + (s.leases == null ? '—' : s.leases) + '\nSERVICES · ' + (s.services || {}).up + '/' + (s.services || {}).total + '\nMOOD · ' + s.mood.toUpperCase() + '\nBUDGET · $' + ((s.agents || {}).spent_usd || 0).toFixed(2);
  $('frag2').textContent = 'RENOVATE · ' + (r.pending || 0) + ' OPEN\nREQUESTS · ' + rq + '\n' + (s.mood_reasons || []).slice(0, 2).join('\n').toUpperCase();

  var badge = $('badge');
  badge.textContent = s.demo ? 'SAMPLE DATA' : 'LIVE';
  var stand = $('stand');
  if (s.killswitch && s.killswitch.tripped) { stand.textContent = 'STOOD DOWN'; stand.className = 'chip down'; }
  else if (stand.className.indexOf('armed2') < 0) { stand.textContent = 'STAND DOWN'; stand.className = 'chip'; }
  if (s.voice && s.voice.muted && (pc || connecting)) stopVoice();
  renderWave();
  if (typeof cbMic === 'function' && $('chatbox').classList.contains('open')) cbMic();
}

// ---------- WebSocket with reconnect ----------
var ws, backoff = 1000;
function connect() {
  ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws' + Q);
  ws.onmessage = function (e) { if (e.data !== 'pong') { backoff = 1000; render(JSON.parse(e.data)); } };
  ws.onclose = function (e) {
    connected = false; lastDisconnect = lastDisconnect && !connected ? lastDisconnect : Date.now();
    if (e.code === 4401) { $('st-text').textContent = 'HUD KEY REQUIRED'; $('st-text').style.color = C.bad; return; }
    $('st-text').textContent = 'LINK LOST'; $('st-text').style.color = C.bad;
    setTimeout(connect, backoff); backoff = Math.min(backoff * 2, 10000);
  };
  ws.onopen = function () { lastDisconnect = 0; };
}
setInterval(function () { if (ws && ws.readyState === 1) ws.send('ping'); }, 20000);
connect();

// ---------- reload after a deploy ----------
// The kiosk keeps this page open for days, so a release never reached it (11-21: the
// wall kept saying "5 RUN" for a stopped LXC after the fix shipped). render() keeps the
// first snapshot's version; a different one means a new release is live.
// Wait until the assistant is not talking and no typed message would be lost.
var pageVersion = null;
setInterval(function () {
  if (!snap || !snap.version || !pageVersion) return;
  if (snap.version === pageVersion || !connected) return;
  if (voiceState() !== 'idle' || chatBusy || $('cb-input').value) return;
  location.reload();
}, 5000);

// ---------- stand down: two taps within 3 s ----------
var standTimer = null;
$('stand').addEventListener('click', function () {
  var b = $('stand');
  if (snap && snap.killswitch && snap.killswitch.tripped) return;
  if (b.className.indexOf('armed2') < 0) {
    b.className = 'chip armed2'; b.textContent = 'TAP TO CONFIRM';
    standTimer = setTimeout(function () { b.className = 'chip'; b.textContent = 'STAND DOWN'; }, 3000);
    return;
  }
  clearTimeout(standTimer);
  fetch('/api/killswitch/stand-down', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ source: 'hud', key: KEY }) })
    .then(function () { b.className = 'chip down'; b.textContent = 'STOOD DOWN'; });
});

// ---------- voice: WebRTC to the voice service via /voice/offer ----------
// Mic button: tap to connect; once connected, tap to talk (wakes the assistant like
// "Hey Jarvis"); hold for a second to disconnect. The bars show live audio level:
// your microphone, or the assistant's voice while it speaks.
var pc = null, pcId = null, voiceLive = false, voiceTried = false, connecting = false;
var audioCtx = null, micAnalyser = null, outAnalyser = null, micStream = null;
var NBARS = 18;
$('wave').innerHTML = Array(NBARS + 1).join('<div class="wave-bar" style="height:4px"></div>');

function voiceState() { return (snap && snap.voice && snap.voice.state) || 'idle'; }

function renderWave() {
  var mic = $('mic'), hint = $('voice-hint'), st = voiceState();
  var enabled = snap && snap.voice && snap.voice.enabled;
  var muted = snap && snap.voice && snap.voice.muted;
  mic.className = muted ? 'muted' : voiceLive ? ('live' + (st === 'listening' || st === 'thinking' ? ' talk' : '')) : (connecting ? 'connecting' : '');
  var text = !enabled ? 'VOICE OFF' : muted ? 'MIC OFF · TAP TO TURN ON' : connecting ? 'CONNECTING…' : !voiceLive ? 'TAP MIC TO CONNECT'
    : st === 'listening' ? 'LISTENING…' : st === 'thinking' ? 'THINKING…' : st === 'speaking' ? 'SPEAKING'
    : 'SAY “HEY JARVIS” OR TAP MIC';
  hint.textContent = text;
  hint.className = 'mono' + (voiceLive ? ' on' : '');
}

function analyserFor(stream) {
  var a = audioCtx.createAnalyser();
  a.fftSize = 512;
  a.smoothingTimeConstant = 0.6;
  audioCtx.createMediaStreamSource(stream).connect(a);
  return a;
}

// Spread the bars across the speech band (~100 Hz - 4 kHz) and take the louder source.
var freqBuf = new Uint8Array(256), freqBuf2 = new Uint8Array(256);
function drawBars() {
  var bars = $('wave').children, t = Date.now() / 1000;
  var has = voiceLive && (micAnalyser || outAnalyser);
  if (has) {
    if (micAnalyser) micAnalyser.getByteFrequencyData(freqBuf); else freqBuf.fill(0);
    if (outAnalyser) outAnalyser.getByteFrequencyData(freqBuf2); else freqBuf2.fill(0);
    var binHz = audioCtx.sampleRate / 512, lo = Math.max(1, Math.round(100 / binHz)), hi = Math.round(4000 / binHz);
    var per = Math.max(1, Math.floor((hi - lo) / NBARS));
    for (var i = 0; i < bars.length; i++) {
      var sum = 0;
      for (var k = 0; k < per; k++) {
        var idx = lo + i * per + k;
        sum += Math.max(freqBuf[idx] || 0, freqBuf2[idx] || 0);
      }
      var v = sum / per / 255;                       // 0..1
      var h = 4 + Math.pow(v, 0.8) * 36;
      bars[i].style.height = h.toFixed(1) + 'px';
      bars[i].style.background = v > 0.12 ? '#3DDC97' : 'var(--accent)';
      bars[i].style.opacity = 1;
    }
  } else {
    // idle: a slow, low ripple so the strip doesn't look dead
    for (var j = 0; j < bars.length; j++) {
      bars[j].style.height = (4 + 3 * (0.5 + 0.5 * Math.sin(t * 1.2 * SPEED + j * 0.6))).toFixed(1) + 'px';
      bars[j].style.background = 'var(--accent)';
      bars[j].style.opacity = 0.45;
    }
  }
  requestAnimationFrame(drawBars);
}
requestAnimationFrame(drawBars);

function waitIce(conn) {
  return new Promise(function (res) {
    if (conn.iceGatheringState === 'complete') return res();
    var done = function () { if (conn.iceGatheringState === 'complete') { conn.removeEventListener('icegatheringstatechange', done); res(); } };
    conn.addEventListener('icegatheringstatechange', done);
    setTimeout(res, 2500);
  });
}

async function startVoice() {
  if (pc || connecting || !(snap && snap.voice && snap.voice.enabled) || snap.voice.muted) return;
  connecting = true; renderWave();
  try {
    micStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume().catch(function () {});
    micAnalyser = analyserFor(micStream);
    micStream.getAudioTracks().forEach(watchMicTrack);
    pc = new RTCPeerConnection({ iceServers: [] });
    micStream.getTracks().forEach(function (t) { pc.addTrack(t, micStream); });
    pc.ontrack = function (e) {
      $('voice-out').srcObject = e.streams[0];
      $('voice-out').play().catch(function () {});
      try { outAnalyser = analyserFor(e.streams[0]); } catch (err) { outAnalyser = null; }
    };
    pc.onconnectionstatechange = function () {
      if (!pc) return;
      voiceLive = pc.connectionState === 'connected';
      if (voiceLive) connecting = false;
      if (['failed', 'closed', 'disconnected'].indexOf(pc.connectionState) >= 0) { stopVoice(); setTimeout(startVoice, 5000); }  // startVoice is a no-op while muted
      renderWave();
    };
    var offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await waitIce(pc);
    var r = await fetch('/voice/offer' + Q, { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sdp: pc.localDescription.sdp, type: pc.localDescription.type, pc_id: null,
        request_data: { session_id: 'voice-hud-' + HUD_DEVICE } }) });
    if (!r.ok) throw new Error('offer ' + r.status);
    var ans = await r.json();
    pcId = ans.pc_id || null;
    await pc.setRemoteDescription({ sdp: ans.sdp, type: ans.type });
  } catch (e) {
    console.warn('voice', e); stopVoice();
  }
}

// The connection can stay up while the microphone dies (the computer sleeps, a headset
// disconnects, the default input changes). Restart voice when that happens, so the
// browser is asked for the microphone again.
function restartVoice(why) {
  if (!pc && !connecting) return;
  console.warn('voice: restarting,', why);
  stopVoice();
  setTimeout(startVoice, 2000);  // a no-op while muted
}

function watchMicTrack(track) {
  var mutedTimer = null;
  track.addEventListener('ended', function () { if (micStream && micStream.getTracks().indexOf(track) >= 0) restartVoice('microphone track ended'); });
  track.addEventListener('mute', function () {
    clearTimeout(mutedTimer);
    mutedTimer = setTimeout(function () { if (track.muted && micStream && micStream.getTracks().indexOf(track) >= 0) restartVoice('microphone muted by the system'); }, 5000);
  });
  track.addEventListener('unmute', function () { clearTimeout(mutedTimer); });
}

if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
  navigator.mediaDevices.addEventListener('devicechange', function () {
    if (voiceLive) setTimeout(function () { restartVoice('audio devices changed'); }, 1000);
  });
}

// Digital silence (every sample exactly zero) for 30 s means a dead input, not a quiet room.
var micSilentSince = null, micProbe = null;
setInterval(function () {
  // A suspended AudioContext also reads as flat, so only judge a running one.
  if (!voiceLive || !micAnalyser || !audioCtx || audioCtx.state !== 'running') { micSilentSince = null; return; }
  micProbe = micProbe && micProbe.length === micAnalyser.fftSize ? micProbe : new Uint8Array(micAnalyser.fftSize);
  micAnalyser.getByteTimeDomainData(micProbe);
  var flat = true;
  for (var i = 0; i < micProbe.length; i++) { if (micProbe[i] !== 128) { flat = false; break; } }
  if (!flat) { micSilentSince = null; return; }
  micSilentSince = micSilentSince || Date.now();
  if (Date.now() - micSilentSince > 30000) { micSilentSince = null; restartVoice('microphone sends only silence'); }
}, 1000);

function stopVoice() {
  if (pc) { pc.getSenders().forEach(function (s) { if (s.track) s.track.stop(); }); pc.close(); }
  if (micStream) micStream.getTracks().forEach(function (t) { t.stop(); });
  pc = null; pcId = null; voiceLive = false; connecting = false; micAnalyser = null; outAnalyser = null; micStream = null;
  renderWave();
}

function tapToTalk() {
  if (!pcId) return;
  $('mic').classList.add('talk');
  fetch('/voice/wake' + Q, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ pc_id: pcId }) })
    .catch(function () {});
}

// tap = connect or talk; hold 1 s = disconnect
var holdTimer = null, held = false;
function setMuted(muted) {
  if (muted) stopVoice();
  return fetch('/api/voice/mute', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ muted: muted, key: KEY }) })
    .then(function () { if (snap && snap.voice) snap.voice.muted = muted; renderWave(); if (!muted) startVoice(); })
    .catch(function () {});
}
$('mic').addEventListener('pointerdown', function () {
  held = false;
  holdTimer = setTimeout(function () { held = true; setMuted(true); }, 1000);   // hold = mic off
});
$('mic').addEventListener('pointerup', function () {
  clearTimeout(holdTimer);
  if (held) return;
  if (snap && snap.voice && snap.voice.muted) setMuted(false);
  else if (!pc) startVoice(); else if (voiceLive) tapToTalk();
});
$('mic').addEventListener('pointerleave', function () { clearTimeout(holdTimer); });

// Kiosk browsers launched with autoplay/media flags can connect without a tap.
setInterval(function () { if (!voiceTried && snap && snap.voice && snap.voice.enabled) { voiceTried = true; startVoice(); } }, 2000);


// ---------- typed chat pop-up ----------
// For when talking isn't an option: same conversation path as voice, replies stay
// on screen and are never spoken. Opens from the keyboard button, or by just typing.
var CHAT_KEY = 'cybernet-hud-chat-v1', chatHist = [], chatSession = null, chatBusy = false;
try { var savedChat = JSON.parse(localStorage.getItem(CHAT_KEY) || '{}'); chatHist = savedChat.history || []; chatSession = savedChat.session; } catch (e) {}
if (!chatSession) chatSession = 'hud-' + Math.random().toString(36).slice(2);
function saveChat() { try { localStorage.setItem(CHAT_KEY, JSON.stringify({ session: chatSession, history: chatHist.slice(-40) })); } catch (e) {} }

function cbBubble(role, text, cls) {
  var el = document.createElement('div');
  el.className = 'cb-msg cb-' + role + (cls ? ' ' + cls : '');
  el.textContent = text;
  $('cb-log').appendChild(el);
  $('cb-log').scrollTop = $('cb-log').scrollHeight;
  return el;
}
function cbRender() {
  $('cb-log').innerHTML = '';
  if (!chatHist.length) { $('cb-log').innerHTML = '<div class="cb-empty">ASK ANYTHING YOU WOULD SAY OUT LOUD</div>'; return; }
  chatHist.forEach(function (m) { cbBubble(m.role, m.text); });
}
function cbMic() {
  var muted = snap && snap.voice && snap.voice.muted;
  $('cb-mic').className = 'cb-mic ' + (muted ? 'off' : 'on');
  $('cb-mic').setAttribute('aria-checked', String(!muted));
  $('cb-mic-label').textContent = muted ? 'MIC OFF' : 'MIC ON';
  $('cb-mic').style.display = snap && snap.voice && snap.voice.enabled ? 'flex' : 'none';
}
var micWasOn = false;
function openChat(prefill) {
  var wasOpen = $('chatbox').classList.contains('open');
  $('chatbox').classList.add('open'); $('kbd').classList.add('open');
  // Typing means talking isn't wanted: mute the mic, and remember to restore it on close.
  if (!wasOpen && snap && snap.voice && snap.voice.enabled && !snap.voice.muted) { micWasOn = true; setMuted(true); }
  $('cb-title').textContent = 'TYPE TO ' + ((snap && snap.name) || 'FRIDAY').toUpperCase();
  cbRender(); cbMic();
  var input = $('cb-input');
  if (prefill) input.value += prefill;
  setTimeout(function () { input.focus(); }, 0);
}
function closeChat() {
  $('chatbox').classList.remove('open'); $('kbd').classList.remove('open'); $('cb-input').blur();
  if (micWasOn) { micWasOn = false; setMuted(false); }
}

async function cbSend(text) {
  text = (text || '').trim();
  if (chatBusy || !text) return;
  chatBusy = true; $('cb-send').disabled = true;
  if (!chatHist.length) $('cb-log').innerHTML = '';
  chatHist.push({ role: 'me', text: text }); cbBubble('me', text);
  var bot = cbBubble('bot', 'Thinking…', 'typing'), out = '';
  try {
    var r = await fetch('/api/chief/converse', { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ text: text, session_id: chatSession, source: 'hud', key: KEY }) });
    if (!r.ok) throw new Error(r.status === 401 ? 'This HUD needs its key to chat.' : 'Error ' + r.status);
    var reader = r.body.getReader(), dec = new TextDecoder(), buf = '';
    for (;;) {
      var chunk = await reader.read();
      if (chunk.done) break;
      buf += dec.decode(chunk.value, { stream: true });
      var i;
      while ((i = buf.indexOf('\n\n')) >= 0) {
        var line = buf.slice(0, i).replace(/^data: /, ''); buf = buf.slice(i + 2);
        var ev; try { ev = JSON.parse(line); } catch (e) { continue; }
        if (ev.delta) { out += ev.delta; bot.classList.remove('typing'); bot.textContent = out; }
        if (ev.done && !out) { out = ev.reply || ''; bot.classList.remove('typing'); bot.textContent = out; }
        if (ev.error) throw new Error(ev.error);
      }
      $('cb-log').scrollTop = $('cb-log').scrollHeight;
    }
    chatHist.push({ role: 'bot', text: out || '(no reply)' });
  } catch (e) {
    bot.classList.remove('typing'); bot.classList.add('err'); bot.textContent = e.message;
  } finally {
    chatBusy = false; $('cb-send').disabled = false; saveChat();
  }
}

$('kbd').addEventListener('click', function () { if ($('chatbox').classList.contains('open')) closeChat(); else openChat(); });
$('cb-close').addEventListener('click', closeChat);
$('cb-mic').addEventListener('click', function () { micWasOn = false; setMuted(!(snap && snap.voice && snap.voice.muted)).then(cbMic); });
$('cb-form').addEventListener('submit', function (e) { e.preventDefault(); var t = $('cb-input').value; $('cb-input').value = ''; cbSend(t); });
$('cb-chips').addEventListener('click', function (e) {
  var b = e.target.closest('button'); if (!b) return;
  if (b.dataset.q) cbSend(b.dataset.q); else { $('cb-input').value = b.dataset.fill; $('cb-input').focus(); }
});
document.addEventListener('keydown', function (e) {
  var open = $('chatbox').classList.contains('open');
  if (e.key === 'Escape' && open) { closeChat(); return; }
  // On a kiosk with a keyboard: start typing anywhere to open the chat.
  if (!open && e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey && document.activeElement === document.body) {
    e.preventDefault(); openChat(e.key);
  }
});



