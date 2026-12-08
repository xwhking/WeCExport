/* 微信聊天记录查看器 —— 前端逻辑（无框架） */
'use strict';

const $ = (s) => document.querySelector(s);
const state = { account: '', chat: '', status: null, sessions: [], exportSessions: null, exportSessionsLoaded: false };
const PAGE_FIRST = 60, PAGE_MORE = 80, KEEP_VIEWS = 8;

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function el(html) {
  const t = document.createElement('template');
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}
function api(path, params) {
  const qs = params ? '?' + Object.entries(params).map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join('&') : '';
  return fetch('/api/' + path + qs).then(async (r) => {
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || r.statusText);
    return data;
  });
}
function post(path, body) {
  return fetch('/api/' + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) })
    .then(async (r) => { const data = await r.json(); if (!r.ok) throw new Error(data.error || r.statusText); return data; });
}

/* ---------------- 提示：右上角 toast + 按钮“进行中”状态 ---------------- */
function toast(msg, type = 'ok', ms = 3600) {
  let box = $('#toasts');
  if (!box) { box = el('<div id="toasts"></div>'); document.body.appendChild(box); }
  const t = el(`<div class="toast ${type}"><span class="tx">${esc(msg)}</span><button class="x" type="button" title="关闭">×</button></div>`);
  t.querySelector('.x').addEventListener('click', () => t.remove());
  box.appendChild(t);
  while (box.children.length > 5) box.firstElementChild.remove();
  setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 260); }, ms);
  return t;
}
const toastErr = (e) => toast(typeof e === 'string' ? e : (e && e.message) || '操作失败', 'err', 7000);
// 按钮在请求期间变成“处理中…”并禁用：避免重复点击，也让用户知道已经点了
async function busy(btn, fn, okMsg) {
  if (!btn || btn.disabled) return undefined;
  const label = btn.textContent;
  btn.disabled = true; btn.classList.add('busy'); btn.textContent = '处理中…';
  try {
    const r = await fn();
    if (okMsg) toast(typeof okMsg === 'function' ? okMsg(r) : okMsg, 'ok');
    return r;
  } catch (e) { toastErr(e); return undefined; }
  finally { btn.disabled = false; btn.classList.remove('busy'); btn.textContent = label; }
}
const setText = (sel, text) => { const n = $(sel); if (n) n.textContent = text; };

/* ---------------- 时间 ---------------- */
const pad = (n) => String(n).padStart(2, '0');
const WEEK = ['日', '一', '二', '三', '四', '五', '六'];
// 完整时间：2026-11-14 18:34:05
function fullTime(ts) {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
const dayKey = (ts) => fullTime(ts).slice(0, 10);
function dayLabel(key) {
  const [y, m, d] = key.split('-').map(Number);
  return `${y}年${m}月${d}日 星期${WEEK[new Date(y, m - 1, d).getDay()]}`;
}
// 会话列表里的时间：今天只显示时刻，今年带月日，跨年带年份
function shortTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000), now = new Date();
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.getFullYear() !== now.getFullYear()) return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`;
  if (d.toDateString() === now.toDateString()) return hm;
  return `${d.getMonth() + 1}月${d.getDate()}日 ${hm}`;
}
function avatarUrl(name, u) {
  return `/api/avatar?name=${encodeURIComponent(name)}&u=${encodeURIComponent(u)}`;
}
const enc = encodeURIComponent;

/* 微信自带的文字表情（消息里存的是 [微笑] 这样的代码）对应的表情符号 */
const TEXT_EMOJI = { 微笑: '😄', 撇嘴: '😖', 色: '😍', 发呆: '😳', 得意: '😎', 流泪: '😭', 害羞: '☺️', 闭嘴: '🤐', 睡: '😴',
  大哭: '😢', 尴尬: '😅', 发怒: '😡', 调皮: '😜', 呲牙: '😁', 惊讶: '😯', 难过: '😞', 惊恐: '😱', 流汗: '😓', 郁闷: '😒',
  奋斗: '💪', 破涕为笑: '😂', 捂脸: '🤦', 呆: '😐', 擦汗: '😥', 皱眉: '🙁', 可怜: '🥺', 恐惧: '😨', 委屈: '🥺', 抠鼻: '🤥',
  再见: '👋', 发抖: '🥶', 吐舌头: '😛', 发愣: '😕', 翻白眼: '🙄', 加油: '💪', 笑哭: '😂', 口罩: '😷', 裂开: '💔', 抱抱: '🤗',
  叹气: '😮‍💨', 欠揍: '😤', 哈欠: '🥱', 敲打: '🔨', 棒: '👍', 白眼: '🙄', 骷髅: '💀', 合十: '🙏', 心碎: '💔', 强: '👍',
  弱: '👎', 握手: '🤝', 胜利: '✌️', 勾引: '☝️', 拳头: '✊', OK: '👌', 亲吻: '😘', 思考: '🤔', 鼓掌: '👏', 害怕: '😨',
  心: '❤️', 破碎的心: '💔', 蛋糕: '🎂', 礼物: '🎁', 玫瑰: '🌹', 凋谢: '🥀', 咖啡: '☕️', 太阳: '☀️', 月亮: '🌙', 赞: '👍',
  踩: '👎', 飞吻: '😘', 闪电: '⚡️', 炸弹: '💣', 猪: '🐷', 螃蟹: '🦀', 篮球: '🏀', 足球: '⚽️', 米饭: '米饭', 手: '✋' };
function richText(text) {
  const frag = document.createDocumentFragment();
  String(text ?? '').split(/(\[[^\[\]\n]{1,8}\])/g).forEach((part) => {
    const m = part.match(/^\[([^\[\]\n]{1,8})\]$/);
    if (m && TEXT_EMOJI[m[1]]) frag.appendChild(el(`<span class="emj" title="${esc(part)}">${TEXT_EMOJI[m[1]]}</span>`));
    else if (part) frag.appendChild(document.createTextNode(part));
  });
  return frag;
}

/* ---------------- 顶部：账号 / 标签页 ---------------- */
async function init() {
  const st = await api('status');
  state.status = st;
  $('#data-root').value = st.data_root;
  $('#export-dir').value = st.export_dir;
  $('#account').innerHTML = st.accounts.map((a) => `<option value="${esc(a.name)}">${esc(a.name)}${a.decrypted ? '' : '（未解密）'}</option>`).join('') || '<option value="">（没有找到账号）</option>';
  state.account = st.last_account;
  $('#account').value = state.account;
  document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));
  $('#account').addEventListener('change', () => {
    state.account = $('#account').value;
    // 换了账号：导出页的会话列表和条数都要重新加载
    state.exportSessions = null; state.exportSessionsLoaded = false; state.exportCounts = null; state.exportCountsFor = null;
    state.exportPicked = new Set();
    loadSessions();
    if ($('#tab-export').classList.contains('active')) loadExportList();
  });
  $('#session-search').addEventListener('input', () => loadSessions($('#session-search').value));
  $('#chat-export').addEventListener('click', () => {
    switchTab('export');
    $('#export-all').checked = false;
    state.exportPicked = new Set(state.chat ? [state.chat] : []);
    renderExportList($('#export-search').value);
    toast('已选中当前会话，确认设置后点“开始导出”', 'info');
  });
  $('#chat-latest').addEventListener('click', () => jumpToLatest());
  $('#chat-jump').addEventListener('click', (e) => { e.stopPropagation(); toggleJumpMenu(); });
  $('#to-bottom').addEventListener('click', () => jumpToLatest());
  $('#messages').addEventListener('scroll', onScroll);
  bindTimeline();
  bindExport();
  bindData();
  renderAccounts();
  pollJob('decrypt', 'decrypt');
  resumeExport();   // 页面刷新时如果还有导出在跑，继续显示它的进度并锁定按钮
  // 支持用网址直接打开某个标签页 / 会话：/?tab=export  /?tab=chat&chat=wxid_xxx
  const params = new URLSearchParams(location.search);
  if (params.get('tab')) switchTab(params.get('tab'));
  await loadSessions();
  const want = params.get('chat');
  if (want) {
    const s = state.sessions.find((x) => x.username === want);
    if (s) openChat(s.username, s.name);
  }
}

function switchTab(name) {
  document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.panel').forEach((p) => p.classList.toggle('active', p.id === 'tab-' + name));
  if (name === 'export' && !state.exportSessionsLoaded) loadExportList();
  if (name === 'data') renderAccounts();
}

/* ---------------- 会话列表 ---------------- */
async function loadSessions(q = '') {
  if (!state.account) return;
  const list = $('#session-list');
  list.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const data = await api('sessions', { name: state.account, q, limit: 600 });
    state.sessions = data.sessions;
    list.innerHTML = '';
    if (!data.sessions.length) { list.innerHTML = '<div class="empty">没有匹配的会话</div>'; return; }
    const frag = document.createDocumentFragment();
    for (const s of data.sessions) {
      const node = el(`<div class="session${s.username === state.chat ? ' active' : ''}" data-u="${esc(s.username)}">
        <img src="${avatarUrl(state.account, s.username)}" loading="lazy" alt="">
        <div class="s-main"><div class="s-name">${esc(s.name)}${s.is_group ? ' <small style="color:#a0a5ad">群</small>' : ''}</div>
        <div class="s-sum">${esc(s.summary)}</div></div><div class="s-time">${shortTime(s.time)}</div></div>`);
      node.addEventListener('click', () => openChat(s.username, s.name));
      frag.appendChild(node);
    }
    list.appendChild(frag);
  } catch (e) {
    list.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

/* ---------------- 消息 ----------------
 * 每个打开过的会话各有一份“视图”（v）：自己的消息节点、已加载的范围、滚动位置。
 * 切换会话时整份视图留在内存里，切回来不用重新加载，滚动位置也不变。
 * 向上滚到头自动加载更早的消息，向下滚到底自动加载后面的消息。
 */
const views = new Map();
let cur = null;                 // 当前会话的视图
let statusTop = null, statusBottom = null;
const box = () => $('#messages');

function viewOf(username, name) {
  let v = views.get(username);
  if (v) {
    views.delete(username); views.set(username, v);      // 挪到“最近使用”的末尾
    return v;
  }
  v = {
    username, name, isGroup: username.endsWith('@chatroom'),
    chatToken: btoa(unescape(encodeURIComponent(username))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''),
    feed: el('<div class="feed"></div>'), nodes: [], days: null,
    oldest: 0, newest: 0, count: 0, loaded: 0, eofOld: false, eofNew: false,
    busyOld: false, busyNew: false, gen: 0, scrollTop: 0,
  };
  views.set(username, v);
  if (views.size > KEEP_VIEWS) views.delete([...views.keys()][0]);   // 只保留最近打开的几个会话
  return v;
}

async function openChat(username, name) {
  const v = viewOf(username, name);
  const b = box();
  if (cur) cur.scrollTop = b.scrollTop;                       // 记下当前会话看到的位置
  cur = v;
  state.chat = username;
  closeJumpMenu();
  $('#chat-empty')?.remove();
  if (!statusTop) {
    statusTop = el('<div class="feed-status"><span></span></div>');
    statusBottom = el('<div class="feed-bottom"></div>');
  }
  b.replaceChildren(statusTop, v.feed, statusBottom);
  document.querySelectorAll('.session').forEach((n) => n.classList.toggle('active', n.dataset.u === username));
  $('#chat-name').textContent = name;
  $('#timeline').hidden = false;
  $('#date-pill').hidden = false;
  loadDays(v);
  if (v.nodes.length) {                                       // 以前打开过：原样恢复
    b.scrollTop = v.scrollTop;
    updateChrome(v);
    return;
  }
  b.scrollTop = 0;
  setStatus(statusTop, '正在加载…');
  await loadPage(v, { latest: true });
  if (cur === v) { b.scrollTop = b.scrollHeight; updateChrome(v); setStatus(statusTop, v.eofOld ? '已经是最早的消息' : ''); }
}

/* 向服务器取一页消息。opts: {latest} 从最新一条开始；{before} 更早；{after} 更新；{at} 从某一天开始 */
async function loadPage(v, opts) {
  const gen = v.gen;
  const params = { name: state.account, chat: v.chatToken, limit: opts.latest ? PAGE_FIRST : PAGE_MORE };
  if (opts.before) params.before = v.oldest;
  if (opts.after) params.after = v.newest;
  if (opts.at) params.at = opts.at;
  let data;
  try {
    data = await api('messages', params);
  } catch (e) {
    if (gen === v.gen && cur === v) setStatus(statusTop, `加载失败：${e.message}`);
    return null;
  }
  if (gen !== v.gen || cur !== v) return null;                // 期间切换了会话或跳转了日期：丢弃过期结果
  const msgs = data.messages;
  v.count = data.count;
  if (opts.latest || opts.at) {                               // 从头开始：清空原来的内容
    v.feed.replaceChildren();
    v.nodes = [];
    v.loaded = 0;
    v.oldest = v.newest = 0;
    v.eofOld = false;
    v.eofNew = !!opts.latest;
  }
  const { frag, nodes } = build(v, msgs, opts.after ? 'append' : 'prepend');
  if (opts.after) v.feed.appendChild(frag);
  else v.feed.insertBefore(frag, v.feed.firstChild);
  if (opts.after) v.nodes.push(...nodes); else v.nodes.unshift(...nodes);
  v.loaded += nodes.length;
  if (msgs.length) {
    v.oldest = v.oldest ? Math.min(v.oldest, msgs[0].id) : msgs[0].id;
    v.newest = v.newest ? Math.max(v.newest, msgs[msgs.length - 1].id) : msgs[msgs.length - 1].id;
  }
  const limit = params.limit;
  if (!opts.after && msgs.length < limit) v.eofOld = true;
  if (opts.after && msgs.length < limit) v.eofNew = true;
  return { msgs, nodes };
}

/* 生成消息节点（连同日期分隔条）。where 说明这批消息接在已有内容的前面还是后面 */
function build(v, msgs, where) {
  const frag = document.createDocumentFragment();
  const nodes = [];
  let prev = '';
  if (v.nodes.length) prev = dayKey(v.nodes[where === 'append' ? v.nodes.length - 1 : 0].dataset.ts);
  for (const m of msgs) {
    const key = dayKey(m.time);
    if (key !== prev) { frag.appendChild(el(`<div class="day">${dayLabel(key)}</div>`)); prev = key; }
    const n = renderMessage(m, v);
    n.dataset.ts = m.time;
    n.dataset.id = m.id;
    frag.appendChild(n);
    nodes.push(n);
  }
  return { frag, nodes };
}

function setStatus(node, text) {
  node.classList.toggle('show', !!text);
  node.querySelector('span').textContent = text || '';
}

async function loadOlder(v) {
  if (v.eofOld || v.busyOld || !v.nodes.length) return;
  v.busyOld = true;
  const b = box(), gen = v.gen;
  setStatus(statusTop, '正在加载更早的消息…');
  const height = b.scrollHeight, top = b.scrollTop;
  await loadPage(v, { before: true });
  v.busyOld = false;
  if (gen !== v.gen || cur !== v) return;
  b.scrollTop = top + (b.scrollHeight - height);              // 正在看的消息保持在原处
  setStatus(statusTop, v.eofOld ? '已经是最早的消息' : '');
  updateChrome(v);
}

async function loadNewer(v) {
  if (v.eofNew || v.busyNew || !v.nodes.length) return;
  v.busyNew = true;
  const gen = v.gen;
  const r = await loadPage(v, { after: true });
  v.busyNew = false;
  if (gen !== v.gen || cur !== v) return;
  const b = box();
  if (b.scrollHeight - b.clientHeight - b.scrollTop < 80) b.scrollTop = b.scrollHeight;
  updateChrome(v);
  if (r && r.msgs.length && !v.eofNew && b.scrollHeight - b.clientHeight - b.scrollTop < 500) loadNewer(v);
}

async function jumpToLatest() {
  if (!cur) return;
  const v = cur;
  closeJumpMenu();
  if (v.eofNew && v.nodes.length) { box().scrollTop = box().scrollHeight; return; }
  v.gen++;
  v.busyOld = v.busyNew = false;
  await loadPage(v, { latest: true });
  if (cur !== v) return;
  box().scrollTop = box().scrollHeight;
  setStatus(statusTop, v.eofOld ? '已经是最早的消息' : '');
  updateChrome(v);
}

async function jumpToDay(day) {
  if (!cur) return;
  const v = cur;
  v.gen++;
  v.busyOld = v.busyNew = false;
  closeJumpMenu();
  box().scrollTop = 0;
  setStatus(statusTop, '正在跳转…');
  await loadPage(v, { at: day.id });
  if (cur !== v) return;
  box().scrollTop = 0;                                        // 这一天的第一条消息显示在最上面
  setStatus(statusTop, v.eofOld ? '已经是最早的消息' : '');
  updateChrome(v);
}

/* 滚动：到顶自动往前加载，到底自动往后加载，并更新“现在看到哪一天” */
let scrollRaf = 0;
function onScroll() {
  if (scrollRaf) return;
  scrollRaf = requestAnimationFrame(() => {
    scrollRaf = 0;
    const v = cur;
    if (!v || !v.nodes.length) return;
    const b = box();
    v.scrollTop = b.scrollTop;
    const distBottom = b.scrollHeight - b.clientHeight - b.scrollTop;
    if (b.scrollTop < 240) loadOlder(v);
    if (distBottom < 600) loadNewer(v);
    $('#to-bottom').hidden = v.eofNew || distBottom < 80;
    updateChrome(v);
  });
}

/* 顶部居中的日期标签只在滚动时出现，停下 1.6 秒后淡出，避免一直挡住消息 */
let pillTimer = 0;
function showPill(text) {
  const p = $('#date-pill');
  p.textContent = text;
  p.hidden = false;
  p.classList.add('on');
  clearTimeout(pillTimer);
  pillTimer = setTimeout(() => p.classList.remove('on'), 1600);
}

/* 更新：顶部日期标签、时间轴上的位置标记、“已显示多少条 / 大致位置” */
function updateChrome(v) {
  if (!v.nodes.length) return;
  const b = box();
  const top = b.getBoundingClientRect().top;
  let lo = 0, hi = v.nodes.length - 1;
  while (lo < hi) {                                           // 二分查找：视口顶部落在第几条消息上
    const mid = (lo + hi) >> 1;
    if (v.nodes[mid].getBoundingClientRect().bottom > top + 1) hi = mid; else lo = mid + 1;
  }
  showPill(dayLabel(dayKey(v.nodes[lo].dataset.ts)));
  const before = v.count - v.loaded + lo;                     // 这条消息前面还有多少条
  const frac = v.count ? before / v.count : 0;
  $('#tl-marker').style.top = `${(frac * 100).toFixed(2)}%`;
  $('#chat-count').textContent = `共 ${v.count.toLocaleString()} 条`;
  $('#chat-pos').textContent = v.eofOld && v.eofNew ? `已显示全部 ${v.count.toLocaleString()} 条`
    : `已显示 ${v.loaded.toLocaleString()} / ${v.count.toLocaleString()} 条 · 当前位置约 ${v.count ? Math.round(before / v.count * 100) : 0}%`;
  const atBottom = b.scrollHeight - b.clientHeight - b.scrollTop < 80;
  $('#chat-latest').disabled = v.eofNew && atBottom;
  if (v.tlDirty && v.days?.length) drawTimeline(v);
}

/* ---------------- 时间轴（右侧）：整个会话的时间跨度 + 当前位置 ---------------- */
function bindTimeline() {
  const tl = $('#timeline');
  const draw = () => { if (cur && cur.days) drawTimeline(cur); };
  tl.addEventListener('mousemove', (e) => {
    const v = cur;
    if (!v || !v.days || !v.days.length) return;
    const r = tl.getBoundingClientRect();
    const frac = Math.min(0.999, Math.max(0, (e.clientY - r.top) / r.height));
    const tip = $('#tl-tip');
    tip.hidden = false;
    tip.textContent = `${dayAt(v, frac).day}（约 ${Math.round(frac * 100)}% 处）`;
    tip.style.left = `${Math.max(8, e.clientX - tip.offsetWidth - 22)}px`;
    tip.style.top = `${e.clientY - 12}px`;
  });
  tl.addEventListener('mouseleave', () => { $('#tl-tip').hidden = true; });
  tl.addEventListener('click', (e) => {
    const v = cur;
    if (!v || !v.days || !v.days.length) return;
    const r = tl.getBoundingClientRect();
    jumpToDay(dayAt(v, (e.clientY - r.top) / r.height));
  });
  new ResizeObserver(draw).observe(tl);
}
function dayAt(v, frac) {
  let seen = 0;
  for (const d of v.days) {
    seen += d.count;
    if (seen / v.count >= frac) return d;
  }
  return v.days[v.days.length - 1];
}
/* 整条高度对应整个会话；每一天一小段，越宽表示那天消息越多 */
function drawTimeline(v) {
  const cv = $('#tl-canvas'), tl = $('#timeline');
  const w = tl.clientWidth || 14, h = tl.clientHeight;
  if (!h || !v.days.length || !v.count) return;     // 消息总数还没取到时先不画，取到后在 updateChrome 里补画
  v.tlDirty = false;
  const dpr = window.devicePixelRatio || 1;
  cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
  cv.style.width = `${w}px`; cv.style.height = `${h}px`;
  const ctx = cv.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  let seen = 0;
  const maxDay = Math.max(...v.days.map((d) => d.count));
  for (const d of v.days) {
    const y0 = seen / v.count * h;
    seen += d.count;
    const y1 = seen / v.count * h;
    const bw = 3 + 9 * Math.min(1, d.count / maxDay);
    ctx.fillStyle = `rgba(47,111,208,${(0.22 + 0.6 * Math.min(1, d.count / maxDay)).toFixed(2)})`;
    ctx.fillRect(w - bw, y0, bw, Math.max(1, y1 - y0));
  }
}
async function loadDays(v) {
  if (v.days) return;
  try {
    const data = await api('days', { name: state.account, chat: v.chatToken });
    v.days = data.days;
    v.tlDirty = true;
    if (cur === v) { drawTimeline(v); updateChrome(v); }
  } catch (e) { /* 时间轴只是辅助显示，取不到日期不影响看消息 */ }
}

/* ---------------- 跳到日期 ---------------- */
function toggleJumpMenu() {
  const menu = $('#jump-menu');
  if (!menu.hidden) { closeJumpMenu(); return; }
  const v = cur;
  if (!v) return;
  menu.innerHTML = '';
  if (!v.days || !v.days.length) {
    menu.innerHTML = '<div class="jm-head">这个会话还没有加载出日期</div>';
  } else {
    let month = '';
    const frag = document.createDocumentFragment();
    for (const d of [...v.days].reverse()) {                  // 最近的日子排在最前
      const m = d.day.slice(0, 7);
      if (m !== month) { month = m; frag.appendChild(el(`<div class="jm-head">${esc(m)}</div>`)); }
      const btn = el(`<button><span>${esc(dayLabel(d.day))}</span><small>${d.count} 条</small></button>`);
      btn.addEventListener('click', () => jumpToDay(d));
      frag.appendChild(btn);
    }
    menu.appendChild(frag);
  }
  menu.hidden = false;
}
function closeJumpMenu() { $('#jump-menu').hidden = true; }
document.addEventListener('click', (e) => {
  if (!e.target.closest('#jump-menu') && !e.target.closest('#chat-jump')) closeJumpMenu();
});

/* ---------------- 渲染一条消息 ---------------- */
function fit(w, h, maxW, maxH, defW, defH) {
  if (!w || !h) return [defW, defH];
  const k = Math.min(maxW / w, maxH / h);
  return [Math.round(w * k), Math.round(h * k)];
}
function mediaUrl(path, params) {
  return `/api/${path}?name=${enc(state.account)}&` + Object.entries(params).map(([k, val]) => `${k}=${enc(val)}`).join('&');
}
function picSrc(info) {
  const p = { image: '1', rel: info.image.hd || info.image.thumb };
  if (info.image.thumb) p.fallback = info.image.thumb;
  return mediaUrl('media', p);
}
/* 联网表情：第一次请求时后台才开始下载，页面隔一小会儿再取一次，直到取到为止 */
function emojiImg(src, b) {
  const img = el('<img class="emoji" alt="表情" loading="lazy">');
  const stop = () => b.classList.remove('loading');
  let tries = 0;
  img.addEventListener('load', () => { img.classList.add('ok'); stop(); });
  img.addEventListener('error', () => {
    if (tries >= 25) { stop(); img.replaceWith(el('<span class="note">[表情]</span>')); return; }
    setTimeout(() => { img.src = `${src}&r=${++tries}`; }, Math.min(2500, 400 + tries * 350));
  });
  b.classList.add('loading');
  img.src = src;
  return img;
}
function renderMessage(m, v) {
  if (m.kind === 'system') {
    const n = el('<div class="sysmsg"></div>');
    n.appendChild(richText(m.text));
    return n;
  }
  const me = !!m.is_send;
  const who = me ? '' : (m.sender_name || m.sender);
  const node = el(`<div class="msg${me ? ' me' : ''}"><img class="avatar" src="${avatarUrl(state.account, m.sender)}" loading="lazy" alt="">
      <div class="body"><div class="meta"><span class="who${me ? ' me' : ''}">${esc(who)}</span><time>${fullTime(m.time)}</time></div><div class="bubble"></div></div></div>`);
  const b = node.querySelector('.bubble');
  const info = m.media || {};
  const kind = m.kind;
  if (kind === 'text') b.appendChild(richText(m.text));
  else if (kind === 'quote') {
    b.innerHTML = `<div class="quote">${esc(m.quote?.name)}：${esc(m.quote?.content)}</div>`;
    b.appendChild(richText(m.text || ''));
  } else if (kind === 'link' || kind === 'app') {
    b.innerHTML = `<div class="card">${m.url ? `<a href="${esc(m.url)}" target="_blank" rel="noreferrer">${esc(m.text)}</a>` : `<span class="t">${esc(m.text)}</span>`}
      ${m.des ? `<div class="d">${esc(m.des)}</div>` : ''}${m.source ? `<div class="src">${esc(m.source)}</div>` : ''}</div>`;
  } else if (kind === 'image') {
    if (info.image) {
      const [w, h] = fit(info.image.w, info.image.h, 300, 400, 240, 240);
      const src = picSrc(info);
      const img = el(`<img class="pic" alt="图片" loading="lazy" style="width:${w}px;height:${h}px">`);
      img.addEventListener('error', () => img.replaceWith(el('<span class="note">[图片无法显示]</span>')));
      img.addEventListener('click', () => showLightbox(src));
      img.src = src;
      b.classList.add('media');
      b.appendChild(img);
    } else b.innerHTML = `<span class="note">[${esc(info.missing || '图片不可用')}]</span>`;
  } else if (kind === 'emoji' || kind === 'gif') {
    b.classList.add('only-emoji');
    if (info.emoji) b.appendChild(emojiImg(info.emoji.url, b));
    else if (info.image) {
      const img = el(`<img class="emoji" alt="表情" loading="lazy">`);
      img.addEventListener('load', () => { img.classList.add('ok'); b.classList.remove('loading'); });
      img.addEventListener('error', () => { b.classList.remove('loading'); img.replaceWith(el('<span class="note">[表情]</span>')); });
      b.classList.add('loading');
      b.appendChild(img);
      img.src = picSrc(info);
    } else b.innerHTML = '<span class="note">[表情]</span>';
  } else if (kind === 'video') {
    if (info.video) {
      const [w, h] = fit(info.video.w, info.video.h, 340, 420, 288, 200);
      b.classList.add('media');
      b.innerHTML = `<div class="video-box" style="width:${w}px;height:${h}px"><video controls preload="metadata"></video></div>`;
      const vd = b.querySelector('video');
      if (info.video.poster) vd.poster = mediaUrl('media', { rel: info.video.poster });
      vd.src = mediaUrl('media', { rel: info.video.mp4 });
    } else b.innerHTML = `<span class="note">[视频 ${m.duration}″ · ${esc(info.missing || '本地没有这个视频文件')}]</span>`;
  } else if (kind === 'voice') {
    const a = el(`<audio src="/api/voice?name=${enc(state.account)}&chat=${v.chatToken}&id=${m.id}&t=${m.time}" controls preload="none"></audio>`);
    a.addEventListener('error', () => a.replaceWith(el('<span class="note">[语音 · 本地没有这段语音]</span>')));
    if (m.transcript) b.appendChild(el(`<div class="quote">${esc(m.transcript)}</div>`));
    b.appendChild(a);
  } else if (kind === 'file') {
    if (info.file) b.innerHTML = `<a class="filelink" href="${mediaUrl('file', { rel: info.file.rel })}" download>📎 ${esc(info.file.name)}</a><div class="src">${esc(m.text)}</div>`;
    else b.innerHTML = `<span class="note">[${esc(m.text)} · ${esc(info.missing || '本地没有这个文件')}]</span>`;
  } else if (kind === 'record') {
    b.textContent = m.text;
    if (m.items?.length) b.appendChild(el(`<div class="quote">${m.items.slice(0, 6).map(esc).join('<br>')}</div>`));
  } else b.appendChild(richText(m.text || `[${kind}]`));
  return node;
}

function showLightbox(src) {
  const lb = el(`<div class="lightbox"><img src="${esc(src)}" alt=""></div>`);
  lb.addEventListener('click', () => lb.remove());
  document.body.appendChild(lb);
}

/* ---------------- 导出 ---------------- */
let exportBusy = false;   // 导出进行中：按钮锁定，不能再次点击

function pickedSet() { return state.exportPicked || (state.exportPicked = new Set()); }

function updatePicked() {
  const all = $('#export-all').checked;
  const list = state.exportSessions || [];
  const picked = pickedSet();
  const n = all ? list.length : picked.size;
  const counts = state.exportCounts || {};
  let msgs = 0;
  if (all) for (const s of list) msgs += counts[s.username] || 0;
  else for (const u of picked) msgs += counts[u] || 0;
  const tail = state.exportCounts ? (msgs ? ` · 约 ${msgs.toLocaleString()} 条消息` : '') : ' · 正在统计条数…';
  $('#export-picked').textContent = (all ? `全部 ${n} 个会话` : `已选 ${n} 个会话`) + tail;
  $('#export-picked').classList.toggle('running', n > 0);
}

async function loadExportList() {
  const list = $('#export-list');
  list.innerHTML = '<div class="empty small">正在加载会话列表…</div>';
  try {
    const data = await api('sessions', { name: state.account, limit: 100000 });
    state.exportSessions = data.sessions;
    state.exportSessionsLoaded = true;
    renderExportList($('#export-search').value);
  } catch (e) {
    list.innerHTML = `<div class="empty small">${esc(e.message)}</div>`;
    toastErr(e);
    return;
  }
  // 消息条数单独加载：会话多时要几秒，不阻塞列表显示
  if (state.exportCountsFor === state.account) return;
  state.exportCounts = null;
  try {
    const data = await api('session_counts', { name: state.account });
    state.exportCounts = data.counts || {};
    state.exportCountsFor = state.account;
    document.querySelectorAll('#export-list label.pick').forEach((lab) => {
      const c = state.exportCounts[lab.dataset.u];
      const cell = lab.querySelector('.pc');
      if (cell) cell.textContent = c ? `${c.toLocaleString()} 条` : '';
    });
    updatePicked();
  } catch (e) { state.exportCounts = {}; updatePicked(); }
}

function renderExportList(q = '') {
  const list = $('#export-list');
  const all = $('#export-all').checked;
  const key = (q || '').trim().toLowerCase();
  const picked = pickedSet();
  const counts = state.exportCounts || {};
  const items = (state.exportSessions || []).filter((s) => !key || s.name.toLowerCase().includes(key) || s.username.toLowerCase().includes(key));
  list.innerHTML = '';
  if (!items.length) {
    list.innerHTML = `<div class="empty small">${state.exportSessions ? '没有匹配的会话' : '会话列表还没有加载'}</div>`;
    updatePicked();
    return;
  }
  const frag = document.createDocumentFragment();
  for (const s of items) {
    const checked = all || picked.has(s.username);
    const c = counts[s.username];
    frag.appendChild(el(`<label class="pick" data-u="${esc(s.username)}"><input type="checkbox" value="${esc(s.username)}" ${checked ? 'checked' : ''} ${exportBusy ? 'disabled' : ''}>
      <span class="pn" title="${esc(s.username)}">${esc(s.name)}</span>${s.is_group ? '<span class="tag">群</span>' : ''}
      <span class="pc">${c ? c.toLocaleString() + ' 条' : ''}</span></label>`));
  }
  list.appendChild(frag);
  updatePicked();
}

function setExportBusy(on) {
  exportBusy = on;
  const btn = $('#export-start-btn');
  btn.disabled = on;
  btn.classList.toggle('busy', on);
  btn.textContent = on ? '正在导出…' : '开始导出';
  $('#export-lock').hidden = !on;
  // 导出期间锁定表单，避免中途改设置造成误解
  document.querySelectorAll('#export-list input, #export-all, #export-search, #export-format, #export-start, #export-end, #export-media, #export-dir')
    .forEach((n) => { n.disabled = on; });
  $('#export-log-card').classList.toggle('running', on);
}

function onExportDone(job) {
  setExportBusy(false);
  const box = $('#export-result');
  if (job.status === 'none') {
    // 任务不见了（软件重启过）：解锁按钮，不算失败
    box.innerHTML = '';
    toast('没有找到正在进行的导出任务，按钮已恢复可点', 'warn', 5000);
    return;
  }
  if (job.status === 'error') {
    box.innerHTML = `<div class="result err"><h4>导出失败</h4><p>${esc(job.error || '未知错误')}</p></div>`;
    toastErr('导出失败：' + (job.error || '未知错误'));
    return;
  }
  const r = job.result || {};
  const m = r.media || {};
  const bits = [];
  for (const [k, label] of [['image', '图片'], ['video', '视频'], ['voice', '语音'], ['file', '文件'], ['emoji', '表情']]) {
    if (m[k]) bits.push(`${label} ${m[k]}`);
  }
  const failed = r.failed_chats || [];
  box.innerHTML = `<div class="result ok">
      <h4>导出完成</h4>
      <p>${r.chats || 0} 个会话，共 ${r.messages || 0} 条消息${bits.length ? '；' + bits.join('、') : ''}。</p>
      ${m.missing ? `<p>有 ${m.missing} 条消息的媒体在本机找不到（未下载或已清理），导出文件里已标注。</p>` : ''}
      ${failed.length ? `<p class="note">有 ${failed.length} 个会话导出失败：${failed.slice(0, 5).map((f) => esc(f.name)).join('、')}${failed.length > 5 ? ' 等' : ''}，详情见上方日志。</p>` : ''}
      <p>保存位置：<code>${esc(r.dir || '')}</code></p>
      <div class="row"><button class="primary" type="button" data-open="${esc(r.dir)}">打开导出文件夹</button></div>
    </div>`;
  const openBtn = box.querySelector('[data-open]');
  if (openBtn) openBtn.addEventListener('click', () => post('open_folder', { path: r.dir }).then(() => toast('已在资源管理器中打开', 'ok')).catch(toastErr));
  toast(failed.length ? `导出完成，但有 ${failed.length} 个会话失败` : '导出完成，可以打开导出文件夹查看', failed.length ? 'warn' : 'ok', 5000);
}

async function startExport() {
  if (exportBusy) { toast('导出还在进行中，等它结束后才能再次导出', 'warn'); return; }
  const all = $('#export-all').checked;
  const chats = all ? [] : [...pickedSet()];
  const start = $('#export-start').value, end = $('#export-end').value;
  if (!all && !chats.length) { toast('请先勾选要导出的会话，或勾选“全部会话”', 'warn', 5000); return; }
  if (start && end && start > end) { toast('开始日期不能晚于结束日期', 'warn', 5000); return; }
  const body = {
    name: state.account, all, chats, format: $('#export-format').value, start, end,
    with_media: $('#export-media').checked, out_dir: $('#export-dir').value.trim(),
  };
  setExportBusy(true);
  $('#export-result').innerHTML = '';
  seenLogs.export = 0;
  $('#export-log').innerHTML = '<div class="empty-log">正在启动导出任务…</div>';
  try {
    const job = await post('export/start', body);
    if (job && job.reused) toast('已经有一个导出任务在进行中，下面显示的是它的进度', 'warn', 5000);
    else toast('导出已开始，下方显示进度和操作日志', 'info');
    pollJob('export', 'export', onExportDone);
    $('#export-log-card').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (e) {
    setExportBusy(false);
    $('#export-log').innerHTML = '';
    toastErr(e);
  }
}

// 页面刷新 / 重新打开后，如果上次导出还没跑完，继续显示进度并保持按钮锁定
async function resumeExport() {
  try {
    const job = await api('export/status');
    if (!job || job.status !== 'running') return;
    setExportBusy(true);
    toast('检测到还在进行的导出任务，已继续显示进度', 'info', 5000);
    pollJob('export', 'export', onExportDone);
  } catch (e) { /* 状态接口不可用时忽略 */ }
}

function bindExport() {
  $('#export-search').addEventListener('input', () => renderExportList($('#export-search').value));
  $('#export-all').addEventListener('change', () => {
    if (!$('#export-all').checked) {
      // 取消“全部会话”：从空选择开始，接下来勾选哪个就导出哪个
      pickedSet().clear();
    }
    renderExportList($('#export-search').value);
  });
  $('#export-list').addEventListener('change', (e) => {
    if (e.target.tagName !== 'INPUT') return;
    const picked = pickedSet();
    if ($('#export-all').checked) {
      // 勾着“全部”时手动改动某一项：自动退出“全部”，以全部会话为起点去掉这一项
      $('#export-all').checked = false;
      picked.clear();
      (state.exportSessions || []).forEach((s) => picked.add(s.username));
    }
    if (e.target.checked) picked.add(e.target.value); else picked.delete(e.target.value);
    updatePicked();
  });
  $('#export-start-btn').addEventListener('click', startExport);
  $('#export-log-copy').addEventListener('click', () => {
    const text = [...document.querySelectorAll('#export-log .ln')].map((n) => n.textContent.replace(/\s+/g, ' ').trim()).join('\n');
    if (!text) { toast('还没有日志可以复制', 'warn'); return; }
    navigator.clipboard?.writeText(text).then(() => toast('日志已复制到剪贴板', 'ok')).catch(() => toastErr('复制失败'));
  });
}

/* ---------------- 数据与解密 ---------------- */
function renderAccounts() {
  const st = state.status;
  const table = $('#account-table');
  if (!st) return;
  if (!st.accounts.length) {
    table.innerHTML = '<tr><td class="hint">没有找到账号。请确认上方“微信数据目录”正确（里面应有 wxid_xxx 文件夹），或者使用下方的“导入已解密的数据库”。</td></tr>';
    return;
  }
  table.innerHTML = '<tr><th>账号</th><th>来源</th><th>数据库</th><th>数据库密钥</th><th>图片密钥</th><th>操作</th></tr>' +
    st.accounts.map((a) => `<tr>
      <td><code>${esc(a.name)}</code></td>
      <td>${a.type === 'wechat' ? '微信目录' : '手动导入'}</td>
      <td>${a.decrypted ? '<span class="tag ok">已解密</span>' : '<span class="tag warn">未解密</span>'}</td>
      <td>${a.has_key ? '<span class="tag ok">已保存</span>' : '<span class="tag no">无</span>'}</td>
      <td>${a.image_key ? '<span class="tag ok">已保存</span>' : (a.media_exists ? '<span class="tag warn">未获取</span>' : '<span class="tag no">无媒体目录</span>')}</td>
      <td>${a.type === 'imported' ? '' : `<button class="ghost" data-act="decrypt" data-name="${esc(a.name)}">${a.decrypted ? '重新解密' : '解密'}</button>
          <button class="ghost" data-act="rescan" data-name="${esc(a.name)}">重新提取密钥</button>`}<button class="ghost" data-act="media" data-name="${esc(a.name)}" title="设置图片、视频、文件所在的微信数据目录">媒体目录</button>
          <button class="ghost" data-act="use" data-name="${esc(a.name)}" ${a.decrypted ? '' : 'disabled'}>查看</button></td></tr>`).join('');
}
function bindData() {
  $('#data-root-save').addEventListener('click', () => busy($('#data-root-save'), async () => {
    const path = $('#data-root').value.trim();
    if (!path) throw new Error('请先填写微信数据目录');
    state.status = await post('data_root', { path });
    await refresh();
    return state.status;
  }, (st) => `数据目录已保存，找到 ${st.accounts.length} 个账号`));

  $('#account-table').addEventListener('click', async (e) => {
    const btn = e.target.closest('button');
    if (!btn || btn.disabled) return;
    const name = btn.dataset.name;
    const act = btn.dataset.act;
    if (act === 'media') {
      const acc = (state.status.accounts || []).find((a) => a.name === name) || {};
      const dir = prompt('图片、视频、文件所在的微信数据目录\n（例如 D:\\WeChat Files\\xwechat_files\\wxid_xxxxxxxx，里面有 msg 文件夹）\n留空表示不使用媒体目录', acc.media_dir || '');
      if (dir === null) return;
      await busy(btn, async () => {
        const info = await post('account/update', { name, media_dir: dir.trim() });
        await refresh();
        // 配好媒体目录但还没有图片密钥时，自动获取一次
        if (info.media_exists && !info.image_key) {
          toast('媒体目录已设置，正在自动获取图片密钥…', 'info', 4500);
          await post('imagekey/start', { name });
          pollJob('imagekey', 'decrypt');
        }
        return info;
      }, (info) => (info.media_exists ? '媒体目录已更新' : '已清除媒体目录（导出时不会带图片、视频）'));
      return;
    }
    if (act === 'use') {
      await busy(btn, async () => {
        state.account = name; $('#account').value = name;
        await post('account/select', { name });
        switchTab('chat'); await loadSessions();
      }, `已切换到账号 ${name}`);
      return;
    }
    // 解密 / 重新提取密钥
    await busy(btn, async () => {
      await post('decrypt/start', { name, rescan: act === 'rescan' });
      switchTab('data');
      pollJob('decrypt', 'decrypt');
    }, act === 'rescan' ? '已重新开始提取密钥，下方查看日志' : '解密任务已开始，下方查看日志');
  });

  $('#manual-key-btn').addEventListener('click', () => {
    const key = $('#manual-key').value.trim();
    if (!key) { toast('请先输入数据库密钥', 'warn'); return; }
    if (!/^[0-9a-fA-F]{64}$/.test(key)) { toast('密钥应该是 64 位十六进制字符（32 字节），请检查是否多复制了空格或少了字符', 'warn', 6000); return; }
    busy($('#manual-key-btn'), async () => {
      await post('decrypt/start', { name: state.account, key });
      pollJob('decrypt', 'decrypt');
    }, '已提交密钥，正在验证并解密');
  });

  $('#img-key-btn').addEventListener('click', () => busy($('#img-key-btn'), async () => {
    await post('imagekey/start', { name: state.account, xor: $('#img-xor').value.trim(), aes: $('#img-aes').value.trim() });
    pollJob('imagekey', 'decrypt');
  }, '图片密钥任务已开始，下方查看日志'));

  $('#import-btn').addEventListener('click', () => {
    const path = $('#import-path').value.trim();
    if (!path) { toast('请先填写解密输出目录', 'warn'); return; }
    busy($('#import-btn'), async () => {
      await post('import', { path });
      await refresh();
    }, '导入成功，可以在账号列表里点“查看”');
  });
}
async function refresh() {
  state.status = await api('status');
  if (state.account !== state.status.last_account) {
    state.exportSessions = null; state.exportSessionsLoaded = false; state.exportCounts = null; state.exportCountsFor = null;
    state.exportPicked = new Set();
  }
  state.account = state.status.last_account;
  $('#account').value = state.account;
  renderAccounts(); loadSessions();
}

/* ---------------- 任务轮询：进度条 + 统计 + 增量日志 ---------------- */
const pollers = {}, seenLogs = {}, jobIds = {};
const STATE_TEXT = { running: '进行中', done: '已完成', error: '失败' };
function fmtDur(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (h) return `${h}小时${pad(m)}分${pad(s)}秒`;
  if (m) return `${m}分${pad(s)}秒`;
  return `${s}秒`;
}
const hms = (ts) => { const d = new Date((ts || 0) * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };

// 日志只追加新行（不整块重绘），用户往上翻看时也不会被拉回底部
function renderLog(boxId, logs) {
  const log = $(`#${boxId}-log`);
  if (!log) return;
  if (logs.length < (seenLogs[boxId] || 0)) { log.innerHTML = ''; seenLogs[boxId] = 0; }   // 后端裁剪过旧日志
  const cur = seenLogs[boxId] || 0;
  if (logs.length === cur) return;
  const auto = $(`#${boxId}-autoscroll`);
  const stick = auto ? auto.checked : true;
  const nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
  const frag = document.createDocumentFragment();
  for (let i = cur; i < logs.length; i++) {
    const l = logs[i];
    const d = document.createElement('div');
    d.className = 'ln ' + (l.t || 'i');
    d.innerHTML = `<span class="ts">${hms(l.ts)}</span><span class="m">${esc(l.m)}</span>`;
    frag.appendChild(d);
  }
  log.appendChild(frag);
  seenLogs[boxId] = logs.length;
  while (log.children.length > 3000) log.removeChild(log.firstElementChild);
  if (stick && nearBottom) log.scrollTop = log.scrollHeight;
}

function renderJob(boxId, job) {
  const pct = Math.round((job.progress || 0) * 100);
  const bar = $(`#${boxId}-bar`);
  if (bar) bar.style.width = `${pct}%`;
  setText(`#${boxId}-pct`, `${pct}%`);
  setText(`#${boxId}-step`, job.progress_text || (job.status === 'running' ? '处理中…' : (STATE_TEXT[job.status] || '')));
  const pill = $(`#${boxId}-state`);
  if (pill) { pill.textContent = STATE_TEXT[job.status] || '准备中'; pill.className = 'pill ' + job.status; }
  const card = $(`#${boxId}-log-card`);
  if (card) card.classList.toggle('running', job.status === 'running');
  const st = job.stats || {}, el2 = job.elapsed || 0;
  setText(`#${boxId}-elapsed`, fmtDur(el2));
  if (st.total) {
    const done = Math.min(st.done || 0, st.total);
    const speed = el2 > 0 ? done / el2 : 0;
    setText(`#${boxId}-done`, `${done} / ${st.total} 条`);
    setText(`#${boxId}-speed`, speed > 0.5 ? `${Math.round(speed)} 条/秒` : '–');
    if (job.status === 'running') setText(`#${boxId}-eta`, speed > 0.5 ? fmtDur((st.total - done) / speed) : '计算中…');
    else setText(`#${boxId}-eta`, '–');
  } else {
    setText(`#${boxId}-done`, '–'); setText(`#${boxId}-speed`, '–'); setText(`#${boxId}-eta`, '–');
  }
}

function pollJob(kind, boxId, onDone) {
  const card = $(`#${boxId}-log-card`);
  if (card) card.hidden = false;
  clearInterval(pollers[boxId]);
  const tick = async () => {
    try {
      const job = await api(`${kind}/status`);
      if (!job || job.status === 'none') {
        clearInterval(pollers[boxId]);
        if (card) card.hidden = true;
        if (onDone) onDone({ status: 'none' });   // 让调用方解锁按钮等状态
        return;
      }
      // 换了一个新任务（重新点了按钮 / 换了任务类型）：日志从头显示
      if (job.id && jobIds[boxId] !== job.id) {
        jobIds[boxId] = job.id;
        seenLogs[boxId] = 0;
        const log = $(`#${boxId}-log`);
        if (log) log.innerHTML = '';
      }
      renderJob(boxId, job);
      renderLog(boxId, job.logs || []);
      if (job.status === 'done' || job.status === 'error') {
        clearInterval(pollers[boxId]);
        if (job.status === 'done') {
          try { state.status = await api('status'); renderAccounts(); loadSessions(); } catch (e) { /* 忽略 */ }
        }
        if (onDone) onDone(job);
      }
    } catch (e) { /* 页面刚刷新时任务接口偶发不可用，下一轮重试 */ }
  };
  pollers[boxId] = setInterval(tick, 700);
  tick();
}

init().catch((e) => {
  document.body.insertAdjacentHTML('afterbegin', `<div class="sysmsg">初始化失败：${esc(e.message)}</div>`);
  toastErr(e);
});
