// Orb renderer from cybernet-hud-v6.html. Changes: the clock runs at window.HUD_SPEED
// (set from the console), beats stretch by window.HUD_PULSE, and the core and inner
// petals stay white in every mood.
// Fit the 1600x900 HUD to the window (good for a TV in kiosk/fullscreen)
function fit(){var s=Math.min(innerWidth/1600, innerHeight/900);
  document.getElementById('stage').style.transform='translate(-50%,-50%) scale('+s+')';}
addEventListener('resize', fit); fit();
var MOOD = 'calm';
// Minimal stand-in for the design tool's base class so the orb code runs as-is
class DCLogic { constructor(){ this.props = { mood: MOOD }; } }

class Component extends DCLogic {

  // ---------- helpers ----------

  // "#5FD4FF" -> [95, 212, 255]
  rgb(hex) {
    var h = hex.replace('#', '');
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    var n = parseInt(h, 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }

  // mood drives the orb's color, beat rate and energy
  moodCfg() {
    var cfg = this.baseMoodCfg();
    cfg.period = cfg.period / (window.HUD_PULSE || 1);   // console "Pulse speed"
    return cfg;
  }

  baseMoodCfg() {
    var mood = this.props.mood ?? 'calm';
    var accent = this.props.accent ?? '#5FD4FF';
    // period = seconds per cycle. calm breathes like someone asleep (~12/min);
    // busy and alert switch to a heartbeat so the change reads instantly
    if (mood === 'alert') return { mood: mood, color: '#FFB547', period: 0.9, energy: 1.4, breath: false };
    if (mood === 'busy') return { mood: mood, color: accent, period: 1.6, energy: 1.15, breath: false };
    return { mood: mood, color: accent, period: 5.0, energy: 1.0, breath: true };
  }

  // calm: slow inhale (~40% of the cycle), longer exhale, smooth 0..1
  // busy/alert: lub-dub, two soft gaussian bumps then rest
  beat(t, period) {
    var p = (t % period) / period;
    if (this.moodCfg().breath) {
      var x = p < 0.42 ? p / 0.42 : 1 - (p - 0.42) / 0.58;
      return 0.5 - 0.5 * Math.cos(Math.PI * x);
    }
    var a = Math.exp(-Math.pow((p - 0.09) / 0.075, 2));
    var b = 0.5 * Math.exp(-Math.pow((p - 0.33) / 0.085, 2));
    return a + b;
  }

  // ---------- orb renderer ----------

  componentDidMount() {
    var self = this;

    // Wisps: soft plasma bands. Each has its own lobe count, drift speed,
    // tilt, squash (how "edge-on" the band looks) and tint.
    var tints = ['base', 'base', 'white', 'base', 'gold', 'base', 'violet', 'white',
                 'base', 'gold', 'base', 'violet', 'base', 'white', 'base', 'base',
                 'gold', 'base', 'violet', 'base'];
    this.wisps = tints.map(function (tint, i) {
      return {
        tint: tint,
        lobes: 2 + (i % 4),
        phase: i * 1.37,
        speed: 0.25 + (i % 5) * 0.08,
        spin: (i % 2 ? 1 : -1) * (0.05 + (i % 3) * 0.03),
        tilt: i * 0.31,
        squash: 0.25 + ((i * 41) % 70) / 100,
        width: 1.2 + (i % 4) * 1.1
      };
    });

    // Sparks: tiny points orbiting on tilted paths
    this.sparks = [];
    for (var k = 0; k < 70; k++) {
      this.sparks.push({ r: 60 + Math.random() * 100, a: Math.random() * Math.PI * 2,
                         s: (Math.random() - 0.5) * 0.5, z: Math.random(), tw: Math.random() * 6 });
    }

    // Offscreen "light" buffer. We draw crisp light here, then stamp it onto
    // the visible canvas three times (wide blur, medium blur, sharp) = bloom.
    this.buf = document.createElement('canvas');

    // Lightning: occasional short-lived bolts. nextBolt = seconds until the next one.
    this.bolts = [];
    this.nextBolt = 2.5;

    // Scaled clock: accumulate frame time times HUD_SPEED so changing the speed never jumps.
    this.last = performance.now();
    this.clock = 0;
    var loop = function (now) {
      self.clock += Math.min(0.1, (now - self.last) / 1000) * (window.HUD_SPEED || 1);
      self.last = now;
      self.draw(self.clock);
      self.raf = requestAnimationFrame(loop);
    };
    this.raf = requestAnimationFrame(loop);
  }

  componentWillUnmount() {
    if (this.raf) cancelAnimationFrame(this.raf);
  }

  // Build one lightning bolt: a jagged main channel from near the core out to
  // the orb's edge (midpoint displacement), plus 1-2 short side branches.
  makeBolt(cx, cy, R, t) {
    function jag(x0, y0, x1, y1, rough, depth) {
      if (depth === 0) return [[x0, y0], [x1, y1]];
      var mx = (x0 + x1) / 2, my = (y0 + y1) / 2;
      var dx = x1 - x0, dy = y1 - y0, len = Math.sqrt(dx * dx + dy * dy);
      var off = (Math.random() - 0.5) * rough * len;
      mx += -dy / len * off; my += dx / len * off;          // push sideways
      var left = jag(x0, y0, mx, my, rough, depth - 1);
      return left.concat(jag(mx, my, x1, y1, rough, depth - 1).slice(1));
    }
    var a = Math.random() * Math.PI * 2;
    var r0 = R * (0.2 + Math.random() * 0.15), r1 = R * (0.95 + Math.random() * 0.45);
    var main = jag(cx + Math.cos(a) * r0, cy + Math.sin(a) * r0,
                   cx + Math.cos(a + 0.4) * r1, cy + Math.sin(a + 0.4) * r1, 0.45, 5);
    var paths = [main];
    var branches = 1 + Math.floor(Math.random() * 2);
    for (var i = 0; i < branches; i++) {
      var from = main[4 + Math.floor(Math.random() * (main.length - 8))];
      var ba = a + (Math.random() - 0.5) * 1.6, bl = R * (0.2 + Math.random() * 0.3);
      paths.push(jag(from[0], from[1], from[0] + Math.cos(ba) * bl, from[1] + Math.sin(ba) * bl, 0.5, 3));
    }
    return { paths: paths, born: t, life: 0.18 + Math.random() * 0.22 };
  }

  draw(t) {
    var cv = this.canvas;
    if (!cv) return;
    var S = 520;   // canvas covers the full core box; orb size is set by R
    var dpr = window.devicePixelRatio || 1;
    var W = Math.round(S * dpr);
    if (cv.width !== W) { cv.width = W; cv.height = W; }
    if (this.buf.width !== W) { this.buf.width = W; this.buf.height = W; }

    var cfg = this.moodCfg();
    var base = this.rgb(cfg.color);
    var gold = [255, 196, 110], violet = [178, 138, 255], white = [238, 250, 255];
    var pale = [170, 228, 255];   // used for 'white' wisps so they don't blow out
    var cx = S / 2, cy = S / 2, R = 112;
    var bt = this.beat(t, cfg.period);           // breath / beat 0..1
    var bt2 = this.beat(t + cfg.period / 2, cfg.period);  // half a breath out of step: drives the outer wisps
    var e = cfg.energy * (0.8 + 0.3 * bt);       // overall brightness
    var tt = t * cfg.energy;                     // mood speeds up time itself
    function rgba(c, a) { return 'rgba(' + c[0] + ',' + c[1] + ',' + c[2] + ',' + Math.max(0, a).toFixed(3) + ')'; }
    function tintOf(name) { return name === 'gold' ? gold : name === 'violet' ? violet : name === 'white' ? pale : base; }

    // ---------- 1) paint crisp light into the buffer ----------
    var b = this.buf.getContext('2d');
    b.setTransform(dpr, 0, 0, dpr, 0, 0);
    b.globalCompositeOperation = 'source-over';
    b.clearRect(0, 0, S, S);
    b.globalCompositeOperation = 'lighter';
    b.lineCap = 'round';
    b.lineJoin = 'round';

    // wisps: each is a wobbling closed loop drawn as a 3-strand ribbon,
    // with a gradient so one side fades out (gives the cloudy, half-lit feel)
    for (var i = 0; i < this.wisps.length; i++) {
      var d = this.wisps[i];
      var col = tintOf(d.tint);
      var rot = d.tilt + tt * d.spin;
      var cr = Math.cos(rot), sr = Math.sin(rot);
      var grad = b.createLinearGradient(cx - R * cr, cy - R * sr, cx + R * cr, cy + R * sr);
      grad.addColorStop(0, rgba(col, 0));
      // gold/violet bands get extra gain so the colors read through the blue
      var gain = ((d.tint === 'gold' || d.tint === 'violet') ? 0.42 : 0.2) * (0.55 + 0.75 * bt2);
      grad.addColorStop(0.45, rgba(col, gain * e));
      grad.addColorStop(1, rgba(col, 0.05 * e));
      for (var strand = 0; strand < 3; strand++) {
        var off = 1 + (strand - 1) * 0.06;     // strands sit slightly apart
        b.beginPath();
        for (var a = 0; a <= Math.PI * 2 + 0.01; a += 0.06) {
          var wob = 0.5 + 0.5 * Math.sin(a * d.lobes + tt * d.speed + d.phase + strand * 0.4);
          var r = R * (0.5 + 0.48 * wob) * off * (1 + 0.08 * bt2);
          var x = Math.cos(a) * r;
          var y = Math.sin(a) * r * d.squash;
          var px = cx + x * cr - y * sr;
          var py = cy + x * sr + y * cr;
          if (a === 0) b.moveTo(px, py); else b.lineTo(px, py);
        }
        b.strokeStyle = grad;
        b.lineWidth = d.width * (strand === 1 ? 1 : 0.5);
        b.stroke();
      }
    }

    // inner petal bloom: a slowly turning rose curve around the core
    for (var layer = 0; layer < 2; layer++) {
      var k = layer === 0 ? 3 : 5;
      var prot = tt * (layer === 0 ? 0.08 : -0.05);
      b.beginPath();
      for (var q = 0; q <= Math.PI * 2 + 0.01; q += 0.03) {
        // petals breathe: they grow ~40% and open up (deeper lobes) on each inhale
        var depth = 0.55 + 0.25 * bt;
        var rr = R * (0.32 + 0.14 * bt) * ((1 - depth) + depth * Math.abs(Math.cos(k * q / 2)));
        var qx = cx + Math.cos(q + prot) * rr;
        var qy = cy + Math.sin(q + prot) * rr;
        if (q === 0) b.moveTo(qx, qy); else b.lineTo(qx, qy);
      }
      // and brighten with the breath, dimming back as it exhales
      b.strokeStyle = rgba(layer === 0 ? white : pale, (layer === 0 ? 0.42 : 0.5) * (0.5 + 0.9 * bt) * e);
      b.lineWidth = 1.2;
      b.stroke();
    }

    // sparks
    for (var s = 0; s < this.sparks.length; s++) {
      var p = this.sparks[s];
      var ang = p.a + tt * p.s;
      var sx = cx + Math.cos(ang) * p.r;
      var sy = cy + Math.sin(ang) * p.r * (0.35 + p.z * 0.65);
      var tw = 0.35 + 0.65 * Math.abs(Math.sin(t * 1.3 + p.tw));
      b.fillStyle = rgba(s % 6 === 0 ? gold : white, 0.7 * tw * e);
      b.beginPath();
      b.arc(sx, sy, 0.5 + p.z * 1.1, 0, Math.PI * 2);
      b.fill();
    }

    // lightning: every few seconds a jagged blue bolt cracks from near the
    // core out to (or just past) the orb's edge, flickers, and is gone
    if (t > this.nextBolt) {
      this.bolts.push(this.makeBolt(cx, cy, R, t));
      if (Math.random() < 0.35) this.bolts.push(this.makeBolt(cx, cy, R, t));  // sometimes a double
      this.nextBolt = t + (3 + Math.random() * 6) / cfg.energy;              // busier mood = more often
    }
    // three blues, deep -> bright, so the bolt reads blue rather than white
    var elecDeep = [40, 120, 255], elec = [80, 175, 255], elecCore = [200, 235, 255];
    this.bolts = this.bolts.filter(function (bo) { return t - bo.born < bo.life; });
    for (var bi = 0; bi < this.bolts.length; bi++) {
      var bo = this.bolts[bi];
      var age = (t - bo.born) / bo.life;
      var flick = (1 - age) * (0.55 + 0.45 * Math.random());   // flicker each frame
      for (var pi = 0; pi < bo.paths.length; pi++) {
        var path = bo.paths[pi];
        var main = pi === 0;
        b.beginPath();
        b.moveTo(path[0][0], path[0][1]);
        for (var pj = 1; pj < path.length; pj++) b.lineTo(path[pj][0], path[pj][1]);
        b.strokeStyle = rgba(elecDeep, (main ? 0.55 : 0.35) * flick); // wide electric-blue halo
        b.lineWidth = main ? 10 : 5;
        b.stroke();
        b.strokeStyle = rgba(elec, (main ? 0.8 : 0.55) * flick);      // saturated blue body
        b.lineWidth = main ? 3 : 1.6;
        b.stroke();
        b.strokeStyle = rgba(elecCore, (main ? 0.8 : 0.5) * flick);   // pale-blue hot filament
        b.lineWidth = main ? 1 : 0.6;
        b.stroke();
      }
    }

    // pulse wave: each breath launches a ring of light from the core that
    // travels outward and fades. Drawn in the buffer so it gets the bloom.
    var wp = (t % cfg.period) / cfg.period;            // 0..1 through this breath
    var waveR = R * (0.25 + 2.05 * wp);                 // core edge -> out past the rings
    var waveA = Math.pow(1 - wp, 1.4);                  // bright at launch, fades out slowly
    b.strokeStyle = rgba(white, 0.18 * waveA * e);      // soft wide halo
    b.lineWidth = 14 * (1 - wp * 0.5);
    b.beginPath(); b.arc(cx, cy, waveR, 0, Math.PI * 2); b.stroke();
    b.strokeStyle = rgba(base, 0.55 * waveA * e);       // crisp leading edge
    b.lineWidth = 1.5;
    b.beginPath(); b.arc(cx, cy, waveR, 0, Math.PI * 2); b.stroke();

    // white-hot core: soft white center, quick fall-off into accent color.
    var coreR = R * (0.2 + 0.03 * bt);
    var c = b.createRadialGradient(cx, cy, 0, cx, cy, coreR);
    // white all the way out; the mood color only shows in the halo and wisps around it
    c.addColorStop(0, rgba(white, 0.98));
    c.addColorStop(0.45, rgba(white, 0.85));
    c.addColorStop(0.8, rgba(white, 0.3));
    c.addColorStop(1, rgba(white, 0));
    b.fillStyle = c;
    b.beginPath();
    b.arc(cx, cy, coreR, 0, Math.PI * 2);
    b.fill();

    // horizontal light streak through the core
    b.save();
    b.translate(cx, cy);
    b.scale(1, 0.05);
    // (dimmer and shorter than before so it accents rather than washes out)
    var f = b.createRadialGradient(0, 0, 0, 0, 0, R * 1.2);
    f.addColorStop(0, rgba(white, 0.28 * (0.6 + 0.6 * bt)));
    f.addColorStop(1, rgba(white, 0));
    b.fillStyle = f;
    b.beginPath();
    b.arc(0, 0, R * 1.2, 0, Math.PI * 2);
    b.fill();
    b.restore();

    // ---------- 2) composite onto the visible canvas with bloom ----------
    var ctx = cv.getContext('2d');
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalCompositeOperation = 'source-over';
    ctx.clearRect(0, 0, W, W);

    // ambient haze behind everything
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    var h = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * 1.65);
    h.addColorStop(0, rgba(white, 0.22 * e));
    h.addColorStop(0.18, rgba(white, 0.08 * e));
    h.addColorStop(0.55, rgba(base, 0.08 * e));
    h.addColorStop(1, rgba(base, 0));
    ctx.fillStyle = h;
    ctx.fillRect(0, 0, S, S);

    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalCompositeOperation = 'lighter';
    ctx.filter = 'blur(' + (16 * dpr) + 'px)';   // wide bloom = the "cloud"
    ctx.globalAlpha = 0.5;
    ctx.drawImage(this.buf, 0, 0);
    ctx.filter = 'blur(' + (4 * dpr) + 'px)';    // medium glow
    ctx.globalAlpha = 0.35;
    ctx.drawImage(this.buf, 0, 0);
    ctx.filter = 'none';                         // crisp detail on top
    ctx.globalAlpha = 0.5;
    ctx.drawImage(this.buf, 0, 0);
    ctx.globalAlpha = 1;

    // ---------- 3) feather the edge (solid to ~48%, gone by ~72%) ----------
    ctx.globalCompositeOperation = 'destination-in';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    var m = ctx.createRadialGradient(cx, cy, 0, cx, cy, S / 2);
    m.addColorStop(0, 'rgba(0,0,0,1)');
    m.addColorStop(0.5, 'rgba(0,0,0,1)');
    m.addColorStop(0.98, 'rgba(0,0,0,0)');
    ctx.fillStyle = m;
    ctx.fillRect(0, 0, S, S);
    ctx.globalCompositeOperation = 'source-over';
  }

  // ---------- template values ----------

  renderVals() {
    var self = this;
    if (!this._setCanvas) this._setCanvas = function (el) { self.canvas = el; };
    var cfg = this.moodCfg();
    var accent = cfg.color;
    var ok = '#3DDC97', warn = '#FFB547', idle = '#6E8FA6';

    // status arcs: 70° spans of an r=248 circle; dasharray "<drawn> <gap>"
    var C = 2 * Math.PI * 248;
    var span = C * 70 / 360;
    function arc(pct) { return (span * pct / 100).toFixed(1) + ' ' + C.toFixed(1); }

    var status = cfg.mood === 'alert'
      ? { t: 'ATTENTION REQUIRED', c: warn }
      : cfg.mood === 'busy' ? { t: 'AGENTS WORKING', c: accent } : { t: 'ALL SYSTEMS NOMINAL', c: ok };

    var heights = [10, 18, 28, 22, 34, 16, 26, 38, 20, 30, 14, 24, 36, 18, 28, 12, 22, 16];
    return {
      setCanvas: this._setCanvas,
      accent: accent,
      accentGlow: accent + '99',
      accentGlowSoft: accent + '40',
      // text that rides the inner ring; textLength stretches it to close the loop
      ringText: 'FRIDAY · HOMELAB CORE · ' + status.t + ' · STACKS 6 · HIVE 3 ACTIVE · PULSE ' + Math.round(60 / cfg.period) + ' · ',
      statusText: status.t,
      statusColor: status.c,
      beatDur: cfg.period + 's',
      rippleDur: (cfg.period * 2) + 's',
      rippleDelay: cfg.period + 's',
      bpm: Math.round(60 / cfg.period),
      arcs: { track: arc(100), a1: arc(38), a2: arc(54), a3: arc(81), a4: arc(23) },
      arcLabels: [
        { label: 'CPU', value: '38%', x: '378px', y: '68px', align: 'left', color: '#EAF8FF' },
        { label: 'MEMORY', value: '54%', x: '378px', y: '404px', align: 'left', color: '#EAF8FF' },
        { label: 'STORAGE', value: '81%', x: '32px', y: '404px', align: 'right', color: warn },
        { label: 'NETWORK', value: '23%', x: '32px', y: '68px', align: 'right', color: '#EAF8FF' }
      ],
      stacks: [
        { name: 'gitea', state: 'ONLINE', load: '34%', color: ok },
        { name: 'renovate', state: 'ONLINE', load: '12%', color: ok },
        { name: 'kea-dhcp', state: 'ONLINE', load: '22%', color: ok },
        { name: 'keanexus', state: 'ONLINE', load: '18%', color: ok },
        { name: 'monitoring', state: 'RESTART', load: '64%', color: warn },
        { name: 'media', state: 'ONLINE', load: '47%', color: ok }
      ],
      bees: [
        { id: 'BEE-01', state: 'WORKING', task: 'warp-gate · portal sync', pct: '72%', color: accent },
        { id: 'BEE-02', state: 'WORKING', task: 'keanexus · lease export', pct: '40%', color: accent },
        { id: 'BEE-03', state: 'REVIEW', task: 'homelab-stacks · pin versions', pct: '100%', color: warn },
        { id: 'BEE-04', state: 'REAPED', task: 'wrapup · recap template', pct: '100%', color: idle }
      ],
      wave: heights.map(function (h, i) { return { h: h + 'px', d: (i * 0.12).toFixed(2) + 's' }; })
    };
  }
}

var orb = new Component();
orb.canvas = document.getElementById('orb');
orb.componentDidMount();
