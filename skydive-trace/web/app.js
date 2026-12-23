'use strict';
// Skydive Trace front-end. Turns raw recorder events into steps, a screen view and a swim-lane timeline.
const $ = (s) => document.querySelector(s);
const S = {
  runs: [], runId: null, live: false, events: [], d: null, sel: null, playhead: null,
  view: null, follow: false, showUser: false, es: null, dirty: false, playing: false, speed: 1,
  imgs: new Map(), status: null, lastSeq: 0,
};

// ------------------------------------------------------------------ helpers
const pad = (n, w = 2) => String(n).padStart(w, '0');
function clock(t, ms = true) {
  if (t == null) return '–';
  const d = new Date(t * 1000);
  return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds()) + (ms ? '.' + pad(d.getMilliseconds(), 3) : '');
}
const fmtMs = (s) => (s == null || !isFinite(s)) ? '–' : (Math.abs(s) < 10 ? Math.round(s * 1000) + ' ms' : s.toFixed(1) + ' s');
const fmtS = (s) => (s == null || !isFinite(s)) ? '–' : (s < 0 ? '-' : '+') + Math.abs(s).toFixed(1) + 's';
const median = (a) => { const v = a.filter((x) => x != null && isFinite(x)).sort((x, y) => x - y); return v.length ? v[Math.floor((v.length - 1) / 2)] : null; };
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
function lowerBound(arr, t, key = (x) => x.t) { let lo = 0, hi = arr.length; while (lo < hi) { const m = (lo + hi) >> 1; if (key(arr[m]) < t) lo = m + 1; else hi = m; } return lo; }
function inRange(arr, a, b, key = (x) => x.t) { const out = []; for (let i = lowerBound(arr, a, key); i < arr.length && key(arr[i]) <= b; i++) out.push(arr[i]); return out; }
function lastBefore(arr, t, key = (x) => x.t) { const i = lowerBound(arr, t + 1e-9, key) - 1; return i >= 0 ? arr[i] : null; }
async function api(p, opt) { const r = await fetch(p, opt); return r.json(); }
const post = (p, body) => api(p, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });

// ------------------------------------------------------------------ derive
function overlayKind(e) {
  if (e.name === 'Skydive Launcher' || e.name === 'Skydive composer backdrop') return 'ui';
  const big = e.w >= 600 && e.h >= 400;
  if (big && !e.name && e.layer >= 106) return 'control';
  if (big) return 'canvas';
  if (e.w <= 48 && e.h <= 64 && !e.name) return 'cursor';
  return 'panel';
}

function derive(events) {
  const ev = events.slice().sort((a, b) => a.t - b.t);
  const d = {
    screens: [], tasks: new Map(), cmds: [], results: [], reasoning: [], userText: [], pointer: [], keys: [], apps: [],
    titles: [], ax: [], control: [], cursor: [], panels: [], shots: [], streams: [], enc: [], net: [], frames: [],
    markers: [], probe: null, t0: null, t1: null, sessions: [],
  };
  const open = new Map();
  for (const e of ev) {
    if (e.type !== 'screen' && e.src !== 'probe') {
      if (d.t0 == null || e.t < d.t0) d.t0 = e.t;
      if (d.t1 == null || e.t > d.t1) d.t1 = e.t;
    }
    switch (e.src) {
      case 'db':
        if (e.type === 'command') d.cmds.push(e);
        else if (e.type === 'command_result') d.results.push(e);
        else if (e.type === 'reasoning') d.reasoning.push(e);
        else if (e.type === 'user_text') d.userText.push(e);
        else if (e.type === 'history_session') d.sessions.push(e);
        else if (e.type === 'task') {
          const prev = d.tasks.get(e.id) || { versions: [] };
          const merged = Object.assign(prev, e); merged.versions.push(e); d.tasks.set(e.id, merged);
        }
        break;
      case 'pointer': d.pointer.push(e); break;
      case 'keyboard': d.keys.push(e); break;
      case 'app': if (e.type === 'app_activated') d.apps.push(e); else if (e.type === 'window_title') d.titles.push(e); break;
      case 'ax': d.ax.push(e); break;
      case 'capture': if (e.type === 'screenshot') d.shots.push(e); else d.streams.push(e); break;
      case 'video': d.enc.push(e); break;
      case 'net': d.net.push(e); break;
      case 'frame': d.frames.push(e); break;
      case 'marker': d.markers.push(e); break;
      case 'probe':
        if (e.type === 'screen') { d.screens = d.screens.filter((s) => s.index !== e.index); d.screens.push(e); }
        if (e.type === 'started') d.probe = e;
        break;
      case 'overlay': {
        const k = overlayKind(e);
        if (k === 'ui' || k === 'canvas') break;
        const cur = open.get(e.wid);
        if (e.type === 'window_hidden') {
          if (cur) { cur.t1 = e.t; open.delete(e.wid); }
          break;
        }
        if (k === 'cursor') d.cursor.push({ t: e.t, x: e.x + 6, y: e.y + 4 });
        if (cur && cur.kind === k && k !== 'panel') break;
        if (cur) { cur.t1 = e.t; open.delete(e.wid); }
        const iv = { kind: k, t0: e.t, t1: null, x: e.x, y: e.y, w: e.w, h: e.h, wid: e.wid, name: e.name };
        open.set(e.wid, iv);
        (k === 'control' ? d.control : k === 'panel' ? d.panels : (d.cursorIv = d.cursorIv || [])).push(iv);
        break;
      }
    }
  }
  const tEnd = Math.max(d.t1 || 0, S.live ? Date.now() / 1000 : 0);
  for (const iv of [...d.control, ...d.panels, ...(d.cursorIv || [])]) if (iv.t1 == null) { iv.t1 = tEnd; iv.open = true; }
  if (S.live) d.t1 = tEnd;

  // ---- physical actions
  const nearCmd = (t, before = 0.6, after = 2.2) => {
    const i = lowerBound(d.cmds, t - after);
    return i < d.cmds.length && d.cmds[i].t <= t + before;
  };
  const inControl = (t) => d.control.some((iv) => t >= iv.t0 - 0.3 && t <= iv.t1 + 0.3);
  const acts = [];
  const P = d.pointer;
  for (let i = 0; i < P.length; i++) {
    const p = P[i];
    if (p.type !== 'mouse_down') continue;
    let up = null;
    for (let j = i + 1; j < P.length && P[j].t < p.t + 3; j++) if (P[j].type === 'mouse_up' && P[j].button === p.button) { up = P[j]; break; }
    // the pointer movement that ended at this press: long smooth movement = a person
    let human = false;
    for (let j = i - 1; j >= 0 && P[j].t > p.t - 2; j--) {
      if (P[j].type === 'move_end') { const st = P[j]; const s0 = P.slice(0, j).reverse().find((q) => q.type === 'move_start'); if (s0 && st.t - s0.t > 0.22 && st.t > p.t - 1.2) human = true; break; }
    }
    const dist = up ? Math.hypot(up.x - p.x, up.y - p.y) : 0;
    const a = { t: p.t, kind: dist > 10 ? 'drag' : 'click', button: p.button, x: p.x, y: p.y, x2: up ? up.x : p.x, y2: up ? up.y : p.y,
      app: p.front_app || '', element: p.element || null, count: 1, human, raw: [p, up].filter(Boolean) };
    const prev = acts[acts.length - 1];
    if (prev && prev.kind === 'click' && a.kind === 'click' && a.t - prev.t < 0.4 && Math.hypot(a.x - prev.x, a.y - prev.y) < 6 && a.button === prev.button) { prev.count++; prev.raw.push(...a.raw); continue; }
    acts.push(a);
  }
  for (const k of d.keys) {
    if (k.type !== 'key_down') continue;
    const prev = acts.length && acts[acts.length - 1];
    if (k.key === 'char' && prev && prev.kind === 'type' && k.t - prev.tEnd < 0.6) { prev.count++; prev.tEnd = k.t; continue; }
    acts.push({ t: k.t, tEnd: k.t, kind: k.key === 'char' ? 'type' : 'key', key: k.key, mods: k.mods || [], app: k.front_app || '', count: 1, raw: [k] });
  }
  for (const a of d.apps) acts.push({ t: a.t, kind: 'app', app: a.app, bundle: a.bundle, raw: [a] });
  acts.sort((a, b) => a.t - b.t);
  // key bursts that contain ordinary characters are a person typing (Skydive enters text without key events)
  const keyActs = acts.filter((a) => a.kind === 'key' || a.kind === 'type');
  let burst = [];
  const flush = () => { if (burst.some((a) => a.kind === 'type')) for (const a of burst) a.typing = true; burst = []; };
  for (const a of keyActs) { const last = burst[burst.length - 1]; if (last && a.t - (last.tEnd || last.t) > 1.5) flush(); burst.push(a); }
  flush();
  // macOS hides letter keys from an unprivileged probe, so editing bursts (Delete / arrows, 3+ within 2.5 s) mark a person typing
  const EDIT = new Set(['Delete', 'ForwardDelete', 'Left', 'Right', 'Up', 'Down']);
  const ed = keyActs.filter((a) => EDIT.has(a.key));
  for (let i = 0; i < ed.length; i++) { const w = ed.filter((b) => Math.abs(b.t - ed[i].t) <= 2.5); if (w.length >= 3) w.forEach((b) => { b.typing = true; }); }
  for (const a of acts) {
    if (a.typing || a.human) { a.actor = 'user'; continue; }
    const isKey = a.kind === 'key' || a.kind === 'type';
    a.actor = (isKey ? (inControl(a.t) || nearCmd(a.t, 0.3, 1.0)) : (nearCmd(a.t) || inControl(a.t))) ? 'skydive' : 'user';
  }
  d.acts = acts;
  d.skyActs = acts.filter((a) => a.actor === 'skydive');
  d.userActs = acts.filter((a) => a.actor === 'user');

  // ---- steps: one per model command
  const steps = [];
  for (let i = 0; i < d.cmds.length; i++) {
    const c = d.cmds[i], nx = d.cmds[i + 1], pv = d.cmds[i - 1];
    const wEnd = nx ? nx.t - 0.45 : c.t + 4;
    const sa = d.skyActs.filter((a) => a.t >= c.t - 0.45 && a.t < wEnd);
    const res = inRange(d.results, c.t - 0.06, nx ? nx.t - 0.06 : c.t + 4);
    const prevRes = pv ? inRange(d.results, pv.t - 0.06, c.t - 0.06) : [];
    const feedbackT = prevRes.length ? prevRes[prevRes.length - 1].t : (pv ? pv.t : null);
    const reas = inRange(d.reasoning, pv ? pv.t : c.t - 4, c.t);
    const taskId = (c.task_ids || [])[0];
    const s = {
      i: steps.length + 1, t: c.t, cmd: c, acts: sa, res, reas, taskId, task: d.tasks.get(taskId),
      gap: feedbackT != null && c.t - feedbackT < 30 ? c.t - feedbackT : null,
      exec: sa.length ? sa[0].t - c.t : null,
      resLat: res.length ? res[0].t - c.t : null,
      end: Math.max(c.t, ...sa.map((a) => a.tEnd || a.t), ...res.map((r) => r.t)),
    };
    s.label = stepLabel(s);
    steps.push(s);
  }
  // frames for steps
  for (const s of steps) {
    const anchor = s.acts.length ? s.acts[0].t : s.t;
    s.frame = inRange(d.frames, anchor, anchor + 2.5)[0] || lastBefore(d.frames, s.t + 1.5);
    if (s.frame && Math.abs(s.frame.t - anchor) > 8) s.frame = null;
  }
  d.steps = steps;

  // ---- tasks
  const tasks = [...d.tasks.values()].sort((a, b) => (a.created || a.t) - (b.created || b.t));
  for (const t of tasks) {
    t.steps = steps.filter((s) => s.taskId === t.id);
    const created = t.created || t.t;
    const firstAct = d.skyActs.find((a) => a.t >= created && a.t < created + 30);
    const firstCmd = d.cmds.find((c) => c.t >= created && c.t < created + 30);
    t.ttfa = firstAct ? firstAct.t - created : null;
    t.ttfc = firstCmd ? firstCmd.t - created : null;
    t.end = t.deactivated || (t.state === 'done' ? t.changed : null);
  }
  d.taskList = tasks;
  d.kpi = {
    ttfa: median(tasks.map((t) => t.ttfa)),
    gap: median(steps.map((s) => s.gap)),
    exec: median(steps.map((s) => s.exec).filter((x) => x != null && x > -0.5)),
  };
  return d;
}

function actText(a) {
  if (!a) return '';
  if (a.kind === 'click') return (a.count > 1 ? (a.count === 2 ? 'double_click' : 'click×' + a.count) : (a.button === 'right' ? 'right_click' : 'click')) + '(' + Math.round(a.x) + ', ' + Math.round(a.y) + ')';
  if (a.kind === 'drag') return 'drag(' + Math.round(a.x) + ', ' + Math.round(a.y) + ' → ' + Math.round(a.x2) + ', ' + Math.round(a.y2) + ')';
  if (a.kind === 'key') return 'press(' + [...(a.mods || []), a.key].join('+') + ')';
  if (a.kind === 'type') return 'type(' + a.count + ' 个字符)';
  if (a.kind === 'app') return 'activate(' + a.app + ')';
  return a.kind;
}
function stepLabel(s) {
  const A = s.acts;
  if (!A.length) {
    const kind = 'none';
    let txt = s.res.length ? '无鼠标/按键（文本·检查·等待·标注）' : '已下发，未见结果';
    if (s.cmd.bytes > 480) txt = '长命令 ' + s.cmd.bytes + 'B · 无鼠标/按键';
    return { kind, txt };
  }
  const clicks = A.filter((a) => a.kind === 'click');
  const first = A.find((a) => a.kind !== 'app') || A[0];
  const app = (A.find((a) => a.app) || {}).app || '';
  let txt;
  if (clicks.length > 1) txt = 'click ×' + clicks.reduce((n, a) => n + a.count, 0) + ' · ' + clicks.map((a) => '(' + Math.round(a.x) + ',' + Math.round(a.y) + ')').slice(0, 3).join(' ') + (clicks.length > 3 ? ' …' : '');
  else txt = actText(first);
  const el = first.element && first.element.label ? ' 「' + first.element.label + '」' : '';
  const sw = A.find((a) => a.kind === 'app');
  return { kind: first.kind, txt: txt + el + (app && first.kind !== 'app' ? ' · ' + app : '') + (sw && first.kind !== 'app' ? ' → ' + sw.app : '') };
}

// ------------------------------------------------------------------ runs & live
async function refreshRuns() {
  S.runs = await api('/api/runs');
  const sel = $('#runSelect');
  sel.innerHTML = S.runs.map((r) => {
    const when = new Date(r.started * 1000);
    const label = (r.live ? '● 实时 · ' : '') + (r.name || r.id) + ' · ' + (when.getMonth() + 1) + '/' + when.getDate() + ' ' + clock(r.started, false) + (r.kind === 'import' ? ' · 回溯' : '');
    return '<option value="' + esc(r.id) + '"' + (r.id === S.runId ? ' selected' : '') + '>' + esc(label) + '</option>';
  }).join('');
}
async function openRun(id) {
  if (S.es) { S.es.close(); S.es = null; }
  S.runId = id;
  const meta = S.runs.find((r) => r.id === id);
  S.live = !!(meta && meta.live);
  S.events = await api('/api/runs/' + encodeURIComponent(id) + '/events');
  S.lastSeq = S.events.reduce((m, e) => Math.max(m, e.seq || 0), 0);
  S.sel = null; S.view = null; S.playhead = null; S.follow = S.live; S.playing = false;
  if (S.live) connectLive();
  rebuild(true);
  $('#runSelect').value = id;
}
function connectLive() {
  S.es = new EventSource('/api/live/stream?after=' + S.lastSeq);
  S.es.onmessage = (m) => { const e = JSON.parse(m.data); if (e.seq > S.lastSeq) { S.events.push(e); S.lastSeq = e.seq; S.dirty = true; } };
  S.es.addEventListener('end', () => { S.es.close(); S.es = null; S.live = false; refreshRuns(); S.dirty = true; });
}
async function refreshStatus() {
  try { S.status = await api('/api/status'); } catch (e) { S.status = null; }
  renderStatus();
}

// ------------------------------------------------------------------ rendering
function rebuild(first) {
  S.d = derive(S.events);
  const d = S.d;
  if (first || !S.view) fitView();
  if (S.follow && d.t1) { const span = S.view ? S.view[1] - S.view[0] : 60; S.view = [d.t1 - span, d.t1 + 1]; }
  if (S.sel != null && S.sel > d.steps.length) S.sel = null;
  if (S.follow && d.steps.length) S.sel = d.steps.length;
  renderHeader(); renderTrace(); renderSide(); drawScreen(); drawTimeline(); renderStatus();
}
function fitView() {
  const d = S.d;
  if (!d || d.t0 == null) { const n = Date.now() / 1000; S.view = [n - 60, n]; return; }
  let a = d.t0, b = d.t1;
  if (d.cmds.length) { a = Math.max(d.t0, Math.min(d.cmds[0].t, ...d.taskList.map((t) => t.created || t.t)) - 6); b = Math.min(d.t1, d.cmds[d.cmds.length - 1].t + 8); }
  if (b - a < 10) b = a + 10;
  S.view = S.live ? [Math.max(d.t0, d.t1 - 90), d.t1 + 1] : [a, b];
}
function renderHeader() {
  const d = S.d;
  $('#kpiTtfa b').textContent = fmtMs(d.kpi.ttfa);
  $('#kpiGap b').textContent = fmtMs(d.kpi.gap);
  $('#kpiExec b').textContent = fmtMs(d.kpi.exec);
  const ph = curTime();
  $('#kpiClock b').textContent = d.t0 ? fmtS(ph - d.t0).replace('+', '') : '–';
  const pill = $('#modePill');
  pill.className = 'pill' + (S.live ? ' live' : '');
  pill.textContent = S.live ? '实时录制' : '回放';
  const rec = S.status && S.status.recording;
  const b = $('#recBtn');
  b.textContent = rec ? '停止录制' : '开始录制';
  b.className = rec ? 'rec' : '';
}
function renderStatus() {
  const st = S.status, d = S.d;
  const parts = [];
  if (st) {
    parts.push('<span class="' + (st.skydive_pid ? 'ok' : 'bad') + '"><i class="dot"></i>Skydive ' + (st.skydive_pid ? 'PID ' + st.skydive_pid : '未运行') + '</span>');
    const names = { db: '任务库', log: '系统日志', net: '网络', probe: '探针', frames: '截图' };
    for (const [k, v] of Object.entries(st.sources || {})) {
      const cls = v.status === 'running' ? 'ok' : v.status === 'error' ? 'bad' : 'warn';
      parts.push('<span class="' + cls + '" title="' + esc(v.error || v.status) + '"><i class="dot"></i>' + (names[k] || k) + '</span>');
    }
    if (!st.recording) parts.push('<span class="warn"><i class="dot"></i>未在录制（查看历史回放）</span>');
  } else parts.push('<span class="bad"><i class="dot"></i>服务未连接</span>');
  if (d && d.probe) {
    if (!d.probe.ax_trusted) parts.push('<span class="note">辅助功能未授权：步骤里不会显示被点击控件的名称</span>');
  }
  parts.push('<span class="note">命令与推理在本地是密文：这里展示时间、大小和它们在屏幕上产生的效果</span>');
  $('#statusBar').innerHTML = parts.join('');
}

function taskName(t) { return t ? (t.title || t.request || 'Task ' + t.id) : '无任务归属'; }
function renderTrace() {
  const d = S.d;
  const items = [];
  for (const t of d.taskList) items.push({ k: 'task', t: t.created || t.t, task: t });
  for (const s of d.steps) items.push({ k: 'step', t: s.t, s });
  if (S.showUser) for (const a of d.userActs) items.push({ k: 'user', t: a.t, a });
  items.sort((a, b) => a.t - b.t || (a.k === 'task' ? -1 : 1));
  const html = [];
  for (const it of items) {
    if (it.k === 'task') {
      const t = it.task;
      html.push('<div class="thead' + (t.hidden ? ' hiddenTask' : '') + '" data-task="' + t.id + '"><div class="req">' + esc(t.request || '(无摘要)') + '</div><div class="meta">Task ' + t.id + (t.title ? ' · ' + esc(t.title) : '') + ' · ' + esc(t.state || '') + (t.reason ? '/' + esc(t.reason) : '') + ' · ' + clock(t.created, false) + (t.ttfa != null ? ' · 首个动作 ' + fmtMs(t.ttfa) : '') + '</div></div>');
    } else if (it.k === 'step') {
      const s = it.s;
      const sub = [fmtS(s.t - d.t0), '命令 ' + s.cmd.bytes + 'B', '结果 ' + s.res.length, s.exec != null ? '执行 ' + fmtMs(s.exec) : null, s.gap != null ? '间隔 ' + fmtMs(s.gap) : null, s.taskId ? 'T' + s.taskId : null].filter(Boolean).join(' · ');
      html.push('<div class="step' + (S.sel === s.i ? ' sel' : '') + '" data-step="' + s.i + '"><div class="idx">#' + s.i + '</div><div><div class="title"><span class="badge ' + s.label.kind + '">' + (s.label.kind === 'none' ? 'cmd' : s.label.kind) + '</span><span class="txt">' + esc(s.label.txt) + '</span></div><div class="sub">' + sub + '</div></div></div>');
    } else {
      const a = it.a;
      html.push('<div class="step user" data-t="' + a.t + '"><div class="idx">我</div><div><div class="title"><span class="badge user">' + a.kind + '</span><span class="txt">' + esc(actText(a)) + (a.app ? ' · ' + esc(a.app) : '') + '</span></div><div class="sub">' + fmtS(a.t - d.t0) + ' · 判定为用户操作</div></div></div>');
    }
  }
  if (!items.length) html.push('<div class="thead"><div class="meta">还没有事件。开始录制后对 Skydive 说一句话，步骤会实时出现在这里。</div></div>');
  const list = $('#traceList');
  const atBottom = list.scrollTop + list.clientHeight >= list.scrollHeight - 30;
  list.innerHTML = html.join('');
  $('#stepCount').textContent = d.steps.length + ' 步 · ' + d.skyActs.length + ' 个动作';
  const selEl = list.querySelector('.step.sel');
  if (S.follow && atBottom) list.scrollTop = list.scrollHeight;
  else if (selEl && S.scrollToSel) { selEl.scrollIntoView({ block: 'nearest' }); }
  S.scrollToSel = false;
}

function curStep() { return S.sel ? S.d.steps[S.sel - 1] : null; }
function curTime() {
  const s = curStep();
  if (S.playhead != null) return S.playhead;
  if (s) return s.acts.length ? s.acts[0].t : s.t;
  return S.d && S.d.t1 ? S.d.t1 : Date.now() / 1000;
}
function sampleAt(arr, t, win = 1.5) { const e = lastBefore(arr, t); return e && t - e.t <= win ? e : null; }

function renderSide() {
  const d = S.d, s = curStep(), t = curTime();
  // task tabs
  const vis = d.taskList.filter((x) => !x.hidden);
  const activeTask = s && s.task ? s.task : [...vis].reverse().find((x) => (x.created || x.t) <= t);
  $('#taskTabs').innerHTML = vis.slice(-4).map((x) => '<div class="ttab' + (activeTask && activeTask.id === x.id ? ' active' : '') + '" data-task="' + x.id + '">Task ' + x.id + '<small>' + esc(x.state || '') + '</small></div>').join('');
  // task card
  const tk = activeTask;
  $('#taskCard').innerHTML = tk ? '<h3>Task ' + tk.id + ' <span>/ ' + esc(tk.source === 'spoken_summary' ? '语音' : tk.source || '') + '</span><span class="r">' + clock(tk.created, false) + '</span></h3>' +
    '<div class="big">' + esc(tk.request || '') + '</div>' +
    '<div class="kv"><span>标题</span><span>' + esc(tk.title || '—') + '</span><span>状态</span><span>' + esc(tk.state || '') + (tk.reason ? ' · ' + esc(tk.reason) : '') + '</span>' +
    '<span>步骤 / 动作</span><span>' + tk.steps.length + ' / ' + tk.steps.reduce((n, x) => n + x.acts.length, 0) + '</span>' +
    '<span>首条命令 / 首个动作</span><span>' + fmtMs(tk.ttfc) + ' / ' + fmtMs(tk.ttfa) + '</span>' +
    (tk.end ? '<span>任务耗时</span><span>' + fmtMs(tk.end - (tk.activated || tk.created)) + '</span>' : '') + '</div>'
    : '<h3>任务</h3><div class="muted">选择左侧步骤，或等待 Skydive 接到新的语音请求。任务文字是 Skydive 对你说的话所做的摘要（明文保存在本地任务库）。</div>';
  // model card: reasoning density + command
  if (s) {
    const lo = s.t - 8, hi = s.t + 2, bins = 40, w = (hi - lo) / bins, cnt = new Array(bins).fill(0);
    for (const r of inRange(d.reasoning, lo, hi)) cnt[Math.min(bins - 1, Math.floor((r.t - lo) / w))]++;
    const cmdBin = Math.floor((s.t - lo) / w), mx = Math.max(1, ...cnt);
    $('#modelCard').innerHTML = '<h3>模型 <span>#' + s.i + '</span><span class="r">' + s.reas.length + ' 个推理块 · ' + s.reas.reduce((n, r) => n + (r.cipher_bytes || 0), 0) + ' B 密文</span></h3>' +
      '<div class="kv"><span>命令</span><span>' + esc(s.cmd.item) + ' · ' + s.cmd.bytes + ' B</span><span>执行结果</span><span>' + s.res.length + ' 条' + (s.res.length ? '（' + s.res.map((r) => r.bytes + 'B').slice(0, 6).join(', ') + (s.res.length > 6 ? ' …' : '') + '）' : '') + '</span>' +
      '<span>上次反馈 → 本命令</span><span>' + fmtMs(s.gap) + '</span></div>' +
      '<div class="spark" title="命令前 8 秒的推理块密度，橙色是本条命令">' + cnt.map((c, i) => '<i class="' + (i === cmdBin ? 'cmd' : '') + '" style="height:' + (i === cmdBin ? 100 : Math.max(3, c / mx * 100)) + '%"></i>').join('') + '</div>' +
      '<div class="note">推理文本和命令参数在 Skydive 本地库中只有密文；这里的推理块数量和大小可以反映模型在这段时间的输出节奏。</div>';
  } else $('#modelCard').innerHTML = '<h3>模型</h3><div class="muted">选中一个步骤后显示该命令前后的推理块、命令大小和执行结果。</div>';
  // action card
  const ac = $('#actionCard');
  if (s) {
    const a = s.acts.find((x) => x.kind !== 'app') || s.acts[0];
    const kind = a ? ({ click: 'Click', drag: 'Drag', key: 'Key', type: 'Type', app: 'App' }[a.kind]) : 'Cmd';
    const what = a ? (a.element && a.element.label ? a.element.label : a.kind === 'app' ? a.app : (a.app || '')) : '没有检测到鼠标或按键';
    ac.innerHTML = '<h3>ACTION <span>/ ' + (a ? a.kind : 'command') + '</span><span class="r">' + esc(s.task ? 'Task ' + s.task.id : '') + ' ' + s.i + ' / ' + d.steps.length + '</span></h3>' +
      '<div class="row"><span class="kind">' + kind + '</span><div><div class="what">' + esc(what) + '</div><div class="code">' + esc(a ? actText(a) : s.label.txt) + '</div></div><canvas id="thumb" width="380" height="212"></canvas></div>' +
      (s.acts.length > 1 ? '<div class="more">' + s.acts.map((x) => fmtS(x.t - s.t) + '  ' + esc(actText(x)) + (x.app && x.kind !== 'app' ? '  · ' + esc(x.app) : '')).join('<br>') + '</div>' : '');
    drawThumb(s, a);
  } else ac.innerHTML = '<h3>ACTION</h3><div class="muted">还没有选中的步骤。</div>';
  // metrics
  const net = sampleAt(d.net, t, 2.5), enc = sampleAt(d.enc, t, 2.5);
  const shots = inRange(d.shots, t - 2, t).length / 2;
  const m = [
    ['反馈 → 命令', fmtMs(s && s.gap), false],
    ['命令 → 执行', fmtMs(s && s.exec), true],
    ['命令 → 结果', fmtMs(s && s.resLat), false],
    ['上行', net ? Math.round(net.up_kbps) + ' kbps' : '–', false],
    ['视频', enc ? Math.round(enc.enc_fps) + 'fps ' + enc.w + '×' + enc.h : '–', false],
    ['截屏', shots ? shots.toFixed(1) + ' /s' : '–', false],
  ];
  $('#metricRow').innerHTML = m.map(([l, v, hl]) => '<div class="metric' + (hl ? ' hl' : '') + '"><label>' + l + '</label><b>' + v + '</b></div>').join('');
  // raw
  if ($('#rawCard').open) {
    const lo = s ? s.t - 0.6 : t - 2, hi = s ? Math.max(s.end, s.t) + 0.6 : t;
    const evs = S.events.filter((e) => e.t >= lo && e.t <= hi && !(e.src === 'db' && e.type === 'reasoning') && e.type !== 'move' && e.type !== 'screenshot');
    $('#raw').textContent = evs.slice(0, 300).map((e) => clock(e.t) + '  ' + JSON.stringify(Object.fromEntries(Object.entries(e).filter(([k]) => k !== 't' && k !== 'seq')))).join('\n') || '（空）';
  }
}

function getImg(f) {
  if (!f) return null;
  const url = '/runs/' + encodeURIComponent(S.runId) + '/' + f.file;
  let im = S.imgs.get(url);
  if (!im) { im = new Image(); im.onload = () => { drawScreen(); renderSideThumbOnly(); }; im.src = url; S.imgs.set(url, im); }
  return im.complete && im.naturalWidth ? im : null;
}
function renderSideThumbOnly() { const s = curStep(); if (s) drawThumb(s, s.acts.find((x) => x.kind !== 'app') || s.acts[0]); }
function drawThumb(s, a) {
  const c = document.getElementById('thumb');
  if (!c) return;
  const g = c.getContext('2d');
  g.fillStyle = '#e9eef8'; g.fillRect(0, 0, c.width, c.height);
  const f = s.frame, im = getImg(f);
  if (!im || !f) { g.fillStyle = '#7b8aa8'; g.font = '22px -apple-system'; g.textAlign = 'center'; g.fillText(f ? '加载中…' : '无截图', c.width / 2, c.height / 2 + 8); return; }
  const [rx, ry, rw, rh] = f.rect; const sx = im.naturalWidth / rw, sy = im.naturalHeight / rh;
  const cx = a && a.x != null ? a.x : rx + rw / 2, cy = a && a.y != null ? a.y : ry + rh / 2;
  const vw = 300, vh = vw * c.height / c.width;
  const x0 = Math.max(0, Math.min(im.naturalWidth - vw * sx, (cx - rx - vw / 2) * sx)), y0 = Math.max(0, Math.min(im.naturalHeight - vh * sy, (cy - ry - vh / 2) * sy));
  g.drawImage(im, x0, y0, vw * sx, vh * sy, 0, 0, c.width, c.height);
  if (a && a.x != null) {
    const px = ((cx - rx) * sx - x0) / (vw * sx) * c.width, py = ((cy - ry) * sy - y0) / (vh * sy) * c.height;
    g.strokeStyle = '#ff6a3d'; g.lineWidth = 4; g.beginPath(); g.arc(px, py, 22, 0, Math.PI * 2); g.stroke();
  }
}

// ------------------------------------------------------------------ screen canvas
function fitCanvas(c) {
  const r = c.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  const w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
  if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
  const g = c.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0);
  return [g, r.width, r.height];
}
function drawScreen() {
  const c = $('#screen');
  const [g, W, H] = fitCanvas(c);
  g.fillStyle = '#050d1d'; g.fillRect(0, 0, W, H);
  const d = S.d; if (!d) return;
  const s = curStep(), t = curTime();
  let f = s && s.frame && S.playhead == null ? s.frame : lastBefore(d.frames, t);
  if (f && t - f.t > 30) f = null;
  const im = getImg(f);
  let map, region;
  if (im && f) {
    const [rx, ry, rw, rh] = f.rect;
    const k = Math.min(W / rw, H / rh), ox = (W - rw * k) / 2, oy = (H - rh * k) / 2;
    g.drawImage(im, ox, oy, rw * k, rh * k);
    map = (x, y) => [ox + (x - rx) * k, oy + (y - ry) * k];
    region = f.rect;
  } else {
    // schematic of the displays
    const sc = d.screens.length ? d.screens : [{ x: 0, y: 0, w: 2048, h: 1152, main: true }];
    const minX = Math.min(...sc.map((q) => q.x)), minY = Math.min(...sc.map((q) => q.y));
    const maxX = Math.max(...sc.map((q) => q.x + q.w)), maxY = Math.max(...sc.map((q) => q.y + q.h));
    const k = Math.min((W - 40) / (maxX - minX), (H - 40) / (maxY - minY)), ox = (W - (maxX - minX) * k) / 2, oy = (H - (maxY - minY) * k) / 2;
    map = (x, y) => [ox + (x - minX) * k, oy + (y - minY) * k];
    for (const q of sc) {
      const [x, y] = map(q.x, q.y);
      g.fillStyle = q.main ? '#0f2146' : '#0b1a38'; g.strokeStyle = '#2b4580'; g.lineWidth = 1;
      g.fillRect(x, y, q.w * k, q.h * k); g.strokeRect(x, y, q.w * k, q.h * k);
      g.fillStyle = '#4a6396'; g.font = '12px -apple-system'; g.fillText((q.main ? '主屏 ' : '屏幕 ') + q.w + '×' + q.h, x + 8, y + 18);
    }
    g.fillStyle = '#8ea3cc'; g.font = '13px -apple-system'; g.textAlign = 'center';
    g.fillText(d.frames.length ? '这个时间点附近没有截图' : '这次录制没有截图帧：下面按真实坐标画出 Skydive 的动作位置', W / 2, H - 14); g.textAlign = 'left';
  }
  // overlays: Skydive panels visible at t
  for (const p of d.panels) if (t >= p.t0 && t <= p.t1) {
    const [x, y] = map(p.x, p.y), [x2, y2] = map(p.x + p.w, p.y + p.h);
    g.strokeStyle = 'rgba(77,141,255,.9)'; g.setLineDash([5, 4]); g.lineWidth = 1.5; g.strokeRect(x, y, x2 - x, y2 - y); g.setLineDash([]);
  }
  // actions around t (selected step: all of its actions)
  const acts = s && S.playhead == null ? s.acts : inRange(d.skyActs, t - 2.5, t + 0.2);
  let n = 0;
  for (const a of acts) {
    if (a.x == null) continue;
    n++;
    const [x, y] = map(a.x, a.y);
    if (a.kind === 'drag') {
      const [x2, y2] = map(a.x2, a.y2);
      g.strokeStyle = '#ff9f43'; g.lineWidth = 3; g.beginPath(); g.moveTo(x, y); g.lineTo(x2, y2); g.stroke();
    }
    g.strokeStyle = '#ff6a3d'; g.lineWidth = 3; g.beginPath(); g.arc(x, y, 16, 0, Math.PI * 2); g.stroke();
    g.fillStyle = 'rgba(255,106,61,.25)'; g.fill();
    g.fillStyle = '#fff'; g.font = '600 12px ui-monospace,Menlo'; g.fillText(String(n), x + 18, y - 12);
  }
  // Skydive cursor overlay
  const cur = lastBefore(d.cursor, t);
  if (cur && t - cur.t < 1.5) {
    const [x, y] = map(cur.x, cur.y);
    g.fillStyle = '#ffd34d'; g.beginPath(); g.moveTo(x, y); g.lineTo(x + 4, y + 20); g.lineTo(x + 9, y + 13); g.lineTo(x + 17, y + 15); g.closePath(); g.fill();
  }
  const app = lastBefore(d.apps, t), ttl = lastBefore(d.titles, t);
  $('#screenHead').innerHTML = '<span>屏幕</span><span class="muted">' + (f && im ? clock(f.t) + ' · ' + esc(f.reason || '') : '示意图') + (app ? ' · 前台：' + esc(app.app) : '') + (ttl ? ' · ' + esc(ttl.title) : '') + (acts.length ? ' · 标出 ' + n + ' 个动作位置' : '') + '</span>';
}

// ------------------------------------------------------------------ timeline
const LANES = [
  { k: 'task', label: '任务 / 语音' }, { k: 'reason', label: '推理块' }, { k: 'cmd', label: '模型命令' },
  { k: 'res', label: '执行结果' }, { k: 'act', label: 'Skydive 动作' }, { k: 'user', label: '我的操作' },
  { k: 'ovl', label: '覆盖层' }, { k: 'shot', label: '截屏 / 流 / 帧' }, { k: 'video', label: '视频编码 fps' },
  { k: 'net', label: '网络 kbps', h: 2 },
];
const LABEL_W = 118;
let TL = null;
function drawTimeline() {
  const c = $('#timeline');
  const [g, W, H] = fitCanvas(c);
  const d = S.d; if (!d || !S.view) return;
  if (S.follow && S.live) { const span = S.view[1] - S.view[0]; const n = Date.now() / 1000; S.view = [n - span + 1, n + 1]; }
  const [v0, v1] = S.view;
  const units = LANES.reduce((n, l) => n + (l.h || 1), 0);
  const axisH = 18, laneH = (H - axisH) / units;
  const X = (t) => LABEL_W + (t - v0) / (v1 - v0) * (W - LABEL_W - 8);
  const lanes = {}; let y = 0;
  for (const l of LANES) { lanes[l.k] = { y, h: laneH * (l.h || 1) }; y += laneH * (l.h || 1); }
  TL = { X, lanes, v0, v1, W, H, laneH };
  g.fillStyle = '#0a1834'; g.fillRect(0, 0, W, H);
  // lane backgrounds
  LANES.forEach((l, i) => {
    const L = lanes[l.k];
    g.fillStyle = i % 2 ? '#0c1c3d' : '#0e2045'; g.fillRect(LABEL_W, L.y, W - LABEL_W, L.h);
    g.fillStyle = ['task', 'cmd', 'act'].includes(l.k) ? '#ffd34d' : '#9fb3dc'; g.font = '600 12px -apple-system'; g.fillText(l.label, 10, L.y + Math.min(L.h, laneH) / 2 + 4);
  });
  g.save(); g.beginPath(); g.rect(LABEL_W, 0, W - LABEL_W, H); g.clip();
  // grid + axis
  const span = v1 - v0, stepOpts = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600];
  const st = stepOpts.find((x) => span / x <= 14) || 1200;
  g.font = '11px ui-monospace,Menlo'; g.textAlign = 'center';
  const ref = S.live ? (d.t1 || v1) : null;
  for (let tt = Math.ceil(v0 / st) * st; tt <= v1; tt += st) {
    const x = X(tt); g.strokeStyle = 'rgba(255,255,255,.05)'; g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H - axisH); g.stroke();
    g.fillStyle = '#7d90b8'; g.fillText(ref ? (tt - ref).toFixed(st < 1 ? 1 : 0) + 's' : clock(tt, st < 1), x, H - 5);
  }
  g.textAlign = 'left';
  // selected step band
  const s = curStep();
  if (s) { const x0 = X(s.t), x1 = Math.max(X(s.end) , x0 + 3); g.fillStyle = 'rgba(255,127,102,.13)'; g.fillRect(x0, 0, x1 - x0, H - axisH); }
  // control intervals as faint background across action lanes
  const Lo = lanes.ovl;
  for (const iv of d.control) { if (iv.t1 < v0 || iv.t0 > v1) continue; const x0 = X(iv.t0), x1 = X(iv.t1); g.fillStyle = 'rgba(167,139,250,.35)'; g.fillRect(x0, Lo.y + 4, x1 - x0, Lo.h * 0.42); g.fillStyle = 'rgba(167,139,250,.06)'; g.fillRect(x0, lanes.act.y, x1 - x0, lanes.act.h); }
  for (const iv of d.panels) { if (iv.t1 < v0 || iv.t0 > v1) continue; const x0 = X(iv.t0), x1 = Math.max(X(iv.t1), x0 + 2); g.fillStyle = 'rgba(77,141,255,.85)'; g.fillRect(x0, Lo.y + Lo.h * 0.55, x1 - x0, Lo.h * 0.3); }
  for (const cu of d.cursor) { if (cu.t < v0 || cu.t > v1) continue; g.fillStyle = '#ffd34d'; g.fillRect(X(cu.t) - 1, Lo.y + Lo.h * 0.5, 2, Lo.h * 0.45); }
  // tasks
  const Lt = lanes.task;
  for (const t of d.taskList) {
    const a = t.created || t.t; const b = t.end || (S.live ? d.t1 : a + 1);
    if (b < v0 || a > v1) continue;
    const x0 = X(a), x1 = Math.max(X(b), x0 + 4);
    if (t.hidden) { g.fillStyle = '#9fb3dc'; g.beginPath(); g.moveTo(x0, Lt.y + 4); g.lineTo(x0 + 5, Lt.y + Lt.h / 2); g.lineTo(x0, Lt.y + Lt.h - 4); g.lineTo(x0 - 5, Lt.y + Lt.h / 2); g.fill(); continue; }
    g.fillStyle = '#ff7f66'; g.fillRect(x0, Lt.y + 3, x1 - x0, Lt.h - 6);
    g.fillStyle = '#1e0a05'; g.font = '600 11px -apple-system';
    const label = 'Task ' + t.id + ' ' + (t.title || t.request || '');
    g.save(); g.beginPath(); g.rect(x0, Lt.y, x1 - x0, Lt.h); g.clip(); g.fillText(label, x0 + 4, Lt.y + Lt.h / 2 + 4); g.restore();
  }
  // reasoning
  const Lr = lanes.reason;
  for (const r of inRange(d.reasoning, v0, v1)) { const hh = Math.min(1, (r.cipher_bytes || 40) / 160) * (Lr.h - 6); g.fillStyle = '#a78bfa'; g.fillRect(X(r.t), Lr.y + Lr.h - 3 - hh, 1.5, hh); }
  // commands
  const Lc = lanes.cmd;
  for (const st2 of d.steps) {
    if (st2.t < v0 - 5 || st2.t > v1) continue;
    const x0 = X(st2.t), x1 = Math.max(X(st2.end), x0 + 5);
    g.fillStyle = S.sel === st2.i ? '#ff7f66' : '#ff9f43'; g.fillRect(x0, Lc.y + 3, x1 - x0, Lc.h - 6);
    if (x1 - x0 > 18 || (v1 - v0) < 40) { g.fillStyle = '#ffe3b0'; g.font = '600 10px ui-monospace,Menlo'; g.fillText('#' + st2.i, x0 + 2, Lc.y + 2 - 1 + Lc.h - 6); }
  }
  // results
  const Lres = lanes.res;
  for (const r of inRange(d.results, v0, v1)) { g.fillStyle = '#ffd34d'; g.fillRect(X(r.t) - 0.75, Lres.y + 4, 1.5, Lres.h - 8); }
  // actions
  const drawAct = (a, L, color) => {
    const x = X(a.t), cy = L.y + L.h / 2;
    g.fillStyle = color;
    if (a.kind === 'click' || a.kind === 'drag') { g.beginPath(); g.arc(x, cy, Math.min(6, L.h / 2 - 2), 0, Math.PI * 2); g.fill(); if (a.count > 1) { g.fillStyle = '#000'; g.font = '700 9px Menlo'; g.fillText(String(a.count), x - 3, cy + 3); } }
    else if (a.kind === 'app') { g.beginPath(); g.moveTo(x, cy - 6); g.lineTo(x + 6, cy + 5); g.lineTo(x - 6, cy + 5); g.fill(); if ((v1 - v0) < 120) { g.font = '10px -apple-system'; g.fillText(a.app, x + 8, cy + 4); } }
    else { g.fillRect(x - 4, cy - 4, 8, 8); }
  };
  for (const a of inRange(d.skyActs, v0, v1)) drawAct(a, lanes.act, a.kind === 'app' ? '#a78bfa' : a.kind === 'key' || a.kind === 'type' ? '#4cc9f0' : '#ffd34d');
  for (const a of inRange(d.userActs, v0, v1)) drawAct(a, lanes.user, '#6f7fa3');
  // screenshots / streams / frames
  const Ls = lanes.shot;
  for (const e of inRange(d.shots, v0, v1)) { g.fillStyle = 'rgba(76,201,240,.7)'; g.fillRect(X(e.t), Ls.y + 4, 1, Ls.h * 0.45); }
  for (const e of inRange(d.streams, v0, v1)) { g.fillStyle = e.type === 'stream_start' ? '#3ddc97' : '#ff5c7a'; const x = X(e.t); g.beginPath(); if (e.type === 'stream_start') { g.moveTo(x, Ls.y + 3); g.lineTo(x + 5, Ls.y + 12); g.lineTo(x - 5, Ls.y + 12); } else { g.moveTo(x, Ls.y + 12); g.lineTo(x + 5, Ls.y + 3); g.lineTo(x - 5, Ls.y + 3); } g.fill(); }
  for (const e of inRange(d.frames, v0, v1)) { g.fillStyle = '#ffffff'; g.fillRect(X(e.t) - 2, Ls.y + Ls.h - 9, 4, 6); }
  // video fps
  const Lv = lanes.video, encs = inRange(d.enc, v0 - 2, v1 + 2);
  const byEnc = {}; for (const e of encs) (byEnc[e.enc] = byEnc[e.enc] || []).push(e);
  let lastRes = '';
  for (const arr of Object.values(byEnc)) {
    g.strokeStyle = '#3ddc97'; g.lineWidth = 1.5; g.beginPath();
    arr.forEach((e, i) => { const x = X(e.t), yy = Lv.y + Lv.h - 3 - Math.min(1, e.enc_fps / 32) * (Lv.h - 6); i ? g.lineTo(x, yy) : g.moveTo(x, yy); });
    g.stroke();
    const r = arr[0].w + '×' + arr[0].h;
    if (r !== lastRes) { g.fillStyle = '#9be9c4'; g.font = '10px Menlo'; g.fillText(r, Math.max(LABEL_W + 2, X(arr[0].t)) + 2, Lv.y + 10); lastRes = r; }
  }
  // network
  const Ln = lanes.net, ns = inRange(d.net, v0 - 2, v1 + 2);
  const mx = Math.max(200, ...ns.map((e) => Math.max(e.up_kbps, e.down_kbps)));
  if (ns.length) {
    g.fillStyle = 'rgba(255,159,67,.45)'; g.beginPath(); g.moveTo(X(ns[0].t), Ln.y + Ln.h);
    for (const e of ns) g.lineTo(X(e.t), Ln.y + Ln.h - e.up_kbps / mx * (Ln.h - 6));
    g.lineTo(X(ns[ns.length - 1].t), Ln.y + Ln.h); g.closePath(); g.fill();
    g.strokeStyle = '#4cc9f0'; g.lineWidth = 1.5; g.beginPath();
    ns.forEach((e, i) => { const x = X(e.t), yy = Ln.y + Ln.h - e.down_kbps / mx * (Ln.h - 6); i ? g.lineTo(x, yy) : g.moveTo(x, yy); }); g.stroke();
    g.fillStyle = '#ffb877'; g.font = '10px Menlo'; g.fillText('↑上行  ↓下行(蓝)  峰值 ' + Math.round(mx) + ' kbps', LABEL_W + 6, Ln.y + 11);
  }
  // markers
  for (const m of inRange(d.markers, v0, v1)) { const x = X(m.t); g.strokeStyle = 'rgba(255,255,255,.5)'; g.setLineDash([3, 3]); g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H - axisH); g.stroke(); g.setLineDash([]); g.fillStyle = '#fff'; g.font = '10px -apple-system'; g.fillText(m.label, x + 3, 10); }
  // playhead
  const ph = curTime();
  if (ph >= v0 && ph <= v1) { const x = X(ph); g.strokeStyle = '#ffffff'; g.lineWidth = 1.5; g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H - axisH); g.stroke(); }
  g.restore();
  // header
  $('#tlSpan').textContent = (S.live && S.follow ? '最近 ' : '视窗 ') + span.toFixed(span < 10 ? 1 : 0) + ' s';
  $('#tlSel').textContent = s ? '#' + s.i + '  ' + clock(s.t) : clock(ph);
  const vc = inRange(d.cmds, v0, v1).length, va = inRange(d.skyActs, v0, v1).length, vs = inRange(d.shots, v0, v1).length;
  const up = ns.length ? ns.reduce((n, e) => n + e.up_kbps, 0) / ns.length : null;
  $('#tlCounts').textContent = '命令 ' + vc + ' · 动作 ' + va + ' · 截屏 ' + vs + (up != null ? ' · 平均上行 ' + Math.round(up) + ' kbps' : '');
  $('#followBtn').style.borderColor = S.follow ? 'var(--coral)' : '';
  $('#playBtn').textContent = S.playing ? '⏸ 暂停' : '▶ 回放';
}

function hitTest(mx, my) {
  if (!TL || mx < LABEL_W) return null;
  const d = S.d; const lane = LANES.find((l) => my >= TL.lanes[l.k].y && my < TL.lanes[l.k].y + TL.lanes[l.k].h);
  if (!lane) return null;
  const t = TL.v0 + (mx - LABEL_W) / (TL.W - LABEL_W - 8) * (TL.v1 - TL.v0);
  const tol = 7 / (TL.W - LABEL_W) * (TL.v1 - TL.v0);
  const near = (arr) => { let best = null, bd = 1e9; for (const e of inRange(arr, t - tol, t + tol)) { const dd = Math.abs(e.t - t); if (dd < bd) { bd = dd; best = e; } } return best; };
  let txt = null;
  switch (lane.k) {
    case 'task': { const tk = d.taskList.find((x) => t >= (x.created || x.t) - tol && t <= (x.end || x.created + 1) + tol); if (tk) txt = 'Task ' + tk.id + (tk.hidden ? '（子请求）' : '') + '\n' + (tk.request || '') + (tk.title ? '\n标题：' + tk.title : '') + '\n' + clock(tk.created) + ' · ' + (tk.state || ''); break; }
    case 'cmd': { const st = d.steps.find((x) => t >= x.t - tol && t <= x.end + tol); if (st) txt = '#' + st.i + ' ' + st.label.txt + '\n' + clock(st.t) + ' · ' + st.cmd.bytes + 'B · 结果 ' + st.res.length; break; }
    case 'act': { const a = near(d.skyActs); if (a) txt = actText(a) + (a.app ? '\n' + a.app : '') + '\n' + clock(a.t); break; }
    case 'user': { const a = near(d.userActs); if (a) txt = '我的操作：' + actText(a) + '\n' + clock(a.t); break; }
    case 'res': { const r = near(d.results); if (r) txt = '执行结果 ' + r.bytes + 'B\n' + clock(r.t); break; }
    case 'reason': { const r = near(d.reasoning); if (r) txt = '推理块 ' + (r.cipher_bytes || '?') + 'B 密文\n' + clock(r.t); break; }
    case 'net': { const e = lastBefore(d.net, t); if (e) txt = '上行 ' + e.up_kbps + ' kbps\n下行 ' + e.down_kbps + ' kbps\n' + clock(e.t, false); break; }
    case 'video': { const e = lastBefore(d.enc, t); if (e) txt = e.w + '×' + e.h + ' · ' + e.enc_fps + ' fps\n码率 ' + e.kbps + ' / 目标 ' + e.target_kbps + ' kbps\n编码 ' + (e.enc_ms ?? '?') + ' ms'; break; }
    case 'shot': { const f = near(d.frames) || near(d.streams) || near(d.shots); if (f) txt = (f.src === 'frame' ? '截图帧（本工具） ' + (f.reason || '') : f.type === 'screenshot' ? 'Skydive 截屏调用' : f.type === 'stream_start' ? '屏幕流开始' : '屏幕流停止') + '\n' + clock(f.t); break; }
    case 'ovl': { const iv = d.control.find((x) => t >= x.t0 && t <= x.t1); const p = d.panels.find((x) => t >= x.t0 && t <= x.t1); if (p) txt = '覆盖面板 ' + Math.round(p.w) + '×' + Math.round(p.h) + ' @(' + Math.round(p.x) + ',' + Math.round(p.y) + ')'; else if (iv) txt = 'Skydive 操作层（接管中）\n' + clock(iv.t0, false) + ' → ' + clock(iv.t1, false); break; }
  }
  return { t, txt };
}

// ------------------------------------------------------------------ interaction
function selectStep(i, scroll = true) {
  S.sel = i; S.playhead = null; S.scrollToSel = scroll;
  const s = curStep();
  if (s && S.view && (s.t < S.view[0] || s.t > S.view[1])) { const sp = S.view[1] - S.view[0]; S.view = [s.t - sp / 2, s.t + sp / 2]; S.follow = false; }
  renderTrace(); renderSide(); drawScreen(); drawTimeline(); renderHeader();
}
function setPlayhead(t) {
  S.playhead = t;
  const d = S.d;
  const st = [...d.steps].reverse().find((x) => x.t <= t);
  S.sel = st ? st.i : null;
  renderTrace(); renderSide(); drawScreen(); drawTimeline(); renderHeader();
}
function bind() {
  $('#runSelect').onchange = (e) => openRun(e.target.value);
  $('#showUser').onchange = (e) => { S.showUser = e.target.checked; renderTrace(); };
  $('#traceList').onclick = (e) => {
    const st = e.target.closest('.step[data-step]'); if (st) { S.follow = false; return selectStep(+st.dataset.step, false); }
    const u = e.target.closest('.step[data-t]'); if (u) { S.follow = false; return setPlayhead(+u.dataset.t); }
    const th = e.target.closest('.thead[data-task]'); if (th) { const tk = S.d.tasks.get(+th.dataset.task); S.follow = false; if (tk && tk.steps.length) selectStep(tk.steps[0].i, false); else if (tk) setPlayhead(tk.created); }
  };
  $('#taskTabs').onclick = (e) => { const tb = e.target.closest('.ttab'); if (!tb) return; const tk = S.d.tasks.get(+tb.dataset.task); S.follow = false; if (tk && tk.steps.length) selectStep(tk.steps[0].i); };
  $('#rawCard').addEventListener('toggle', renderSide);
  $('#recBtn').onclick = async () => {
    if (S.status && S.status.recording) { await post('/api/record/stop'); }
    else { const name = prompt('给这次录制起个名字（可留空）', '') ?? ''; const r = await post('/api/record/start', { name }); await refreshRuns(); await refreshStatus(); return openRun(r.recording); }
    await refreshStatus(); await refreshRuns(); S.live = false; if (S.es) { S.es.close(); S.es = null; } rebuild();
  };
  $('#markBtn').onclick = async () => { const label = prompt('标记内容', '我在这里说了一句话'); if (label) await post('/api/marker', { label }); };
  $('#importBtn').onclick = async () => {
    const now = new Date(); const def = now.getFullYear() + '-' + pad(now.getMonth() + 1) + '-' + pad(now.getDate()) + ' ' + pad(now.getHours()) + ':' + pad(Math.max(0, now.getMinutes() - 5)) + ':00';
    const start = prompt('从哪个时间开始（本地时间 YYYY-MM-DD HH:MM:SS）', def); if (!start) return;
    const end = prompt('到哪个时间结束', start.replace(/:(\d\d):00$/, (m, mm) => ':' + pad(Math.min(59, +mm + 5)) + ':00')); if (!end) return;
    const r = await post('/api/import', { start, end, name: '回溯 ' + start.slice(11, 16) });
    if (r.error) return alert(r.error);
    await refreshRuns(); openRun(r.run);
  };
  $('#followBtn').onclick = () => { S.follow = true; S.playhead = null; if (S.d.steps.length) S.sel = S.d.steps.length; rebuild(); };
  $('#fitBtn').onclick = () => { S.follow = false; const d = S.d; if (d.t0) S.view = [d.t0, d.t1 + 1]; drawTimeline(); };
  $('#speedSel').onchange = (e) => { S.speed = +e.target.value; };
  $('#playBtn').onclick = togglePlay;
  const c = $('#timeline');
  let drag = null;
  c.addEventListener('wheel', (e) => {
    e.preventDefault(); if (!TL) return;
    S.follow = false;
    const r = c.getBoundingClientRect(), mx = e.clientX - r.left;
    const [v0, v1] = S.view, span = v1 - v0;
    if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) { const dt = (e.shiftKey ? e.deltaY : e.deltaX) / (TL.W - LABEL_W) * span; S.view = [v0 + dt, v1 + dt]; }
    else { const tm = v0 + Math.max(0, mx - LABEL_W) / (TL.W - LABEL_W - 8) * span; const k = Math.exp(e.deltaY * 0.0022); const ns = Math.min(Math.max(span * k, 0.5), 7200); S.view = [tm - (tm - v0) / span * ns, tm + (v1 - tm) / span * ns]; }
    drawTimeline();
  }, { passive: false });
  c.addEventListener('mousedown', (e) => { drag = { x: e.clientX, v: S.view.slice(), moved: false }; });
  window.addEventListener('mouseup', (e) => {
    if (!drag) return;
    const moved = drag.moved; drag = null;
    if (moved) return;
    const r = c.getBoundingClientRect(); const h = hitTest(e.clientX - r.left, e.clientY - r.top);
    if (!h) return;
    S.follow = false;
    const st = S.d.steps.find((x) => h.t >= x.t - 0.3 && h.t <= x.end + 0.3);
    const lane = LANES.find((l) => (e.clientY - r.top) >= TL.lanes[l.k].y && (e.clientY - r.top) < TL.lanes[l.k].y + TL.lanes[l.k].h);
    if (st && lane && ['cmd', 'act', 'res', 'reason'].includes(lane.k)) selectStep(st.i); else setPlayhead(h.t);
  });
  window.addEventListener('mousemove', (e) => {
    const r = c.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
    if (drag) {
      const dx = e.clientX - drag.x; if (Math.abs(dx) > 3) drag.moved = true;
      if (drag.moved) { S.follow = false; const span = drag.v[1] - drag.v[0]; const dt = -dx / (TL.W - LABEL_W) * span; S.view = [drag.v[0] + dt, drag.v[1] + dt]; drawTimeline(); }
      return;
    }
    const tip = $('#tip');
    if (mx < 0 || my < 0 || mx > r.width || my > r.height) { tip.style.display = 'none'; return; }
    const h = hitTest(mx, my);
    if (h && h.txt) { tip.textContent = h.txt; tip.style.display = 'block'; tip.style.left = Math.min(mx + 14, r.width - 300) + 'px'; tip.style.top = Math.max(0, my - 60) + 'px'; }
    else tip.style.display = 'none';
  });
  window.addEventListener('keydown', (e) => {
    if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT') return;
    const n = S.d.steps.length; if (!n && e.key !== ' ') return;
    if (e.key === 'ArrowRight' || e.key === 'j') { S.follow = false; selectStep(Math.min(n, (S.sel || 0) + 1)); e.preventDefault(); }
    else if (e.key === 'ArrowLeft' || e.key === 'k') { S.follow = false; selectStep(Math.max(1, (S.sel || 2) - 1)); e.preventDefault(); }
    else if (e.key === ' ') { togglePlay(); e.preventDefault(); }
  });
  window.addEventListener('resize', () => { drawScreen(); drawTimeline(); });
}
let lastFrameTs = 0;
function togglePlay() {
  S.playing = !S.playing; S.follow = false;
  if (S.playing) {
    if (S.playhead == null) { const s = curStep(); S.playhead = s ? s.t - 1 : S.view[0]; }
    lastFrameTs = performance.now(); requestAnimationFrame(playLoop);
  }
  drawTimeline();
}
function playLoop(ts) {
  if (!S.playing) return;
  const dt = (ts - lastFrameTs) / 1000 * S.speed; lastFrameTs = ts;
  const t = S.playhead + dt;
  if (t > S.d.t1) { S.playing = false; drawTimeline(); return; }
  const [v0, v1] = S.view; if (t > v1 - (v1 - v0) * 0.1) { const sp = v1 - v0; S.view = [t - sp * 0.3, t + sp * 0.7]; }
  const prevSel = S.sel; S.playhead = t;
  const st = [...S.d.steps].reverse().find((x) => x.t <= t); S.sel = st ? st.i : null;
  if (S.sel !== prevSel) { S.scrollToSel = true; renderTrace(); renderSide(); }
  drawScreen(); drawTimeline(); renderHeader();
  requestAnimationFrame(playLoop);
}

async function init() {
  bind();
  await refreshStatus();
  await refreshRuns();
  const pick = (S.status && S.status.recording) || (S.runs[0] && S.runs[0].id);
  if (pick) await openRun(pick); else rebuild(true);
  setInterval(() => {
    if (S.dirty) { S.dirty = false; rebuild(); }
    else if (S.live) { drawTimeline(); renderHeader(); }
  }, 500);
  setInterval(refreshStatus, 3000);
}
init();

