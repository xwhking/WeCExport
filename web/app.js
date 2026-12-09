/* 微信聊天记录查看器 —— 前端逻辑（无框架） */
'use strict';

const $ = (s) => document.querySelector(s);
const state = {
  account: '', chat: '', status: null,
  sessions: [],            // 当前账号的全部会话（一次取回，分类和搜索都在本地做，秒出结果）
  kinds: {},               // 后端统计的每个大类会话数
  cat: 'all',              // 聊天页当前选中的分类
  q: '',                   // 聊天页的搜索词
  exportSessions: null, exportSessionsLoaded: false,
  exportCat: 'all',        // 导出页当前选中的分类
};
const PAGE_FIRST = 60, PAGE_MORE = 80, KEEP_VIEWS = 8;

/* 会话分类：界面上的 6 个大类。chat / group / official / wecom / other 由后端给出 */
const CATS = [
  { id: 'all', label: '全部' },
  { id: 'chat', label: '单聊' },
  { id: 'group', label: '群聊' },
  { id: 'official', label: '公众号' },
  { id: 'wecom', label: '企业微信' },
  { id: 'other', label: '其他' },
];
/* 每个会话右侧的小标签：好友不显示，其余标出类型 */
const KIND_TAG = {
  group: { t: '群聊', c: 'group' },
  official: { t: '公众号', c: 'official' },
  wecom: { t: '企微', c: 'wecom' },
  system: { t: '系统', c: 'system' },
  stranger: { t: '非好友', c: 'stranger' },
};
const catOf = (s) => s.category || (s.username && s.username.endsWith('@chatroom') ? 'group' : 'chat');

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
/* 把命中的搜索词标亮（先转义再插入 <mark>，不会破坏 HTML） */
function hl(text, q) {
  const s = String(text ?? '');
  const k = (q || '').trim().toLowerCase();
  if (!k) return esc(s);
  const low = s.toLowerCase();
  let out = '', i = 0;
  for (;;) {
    const hit = low.indexOf(k, i);
    if (hit < 0) { out += esc(s.slice(i)); break; }
    out += esc(s.slice(i, hit)) + '<mark>' + esc(s.slice(hit, hit + k.length)) + '</mark>';
    i = hit + k.length;
  }
  return out;
}
function debounce(fn, ms = 140) {
  let t = 0;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}
/* 列表加载时的占位骨架：比“加载中…”三个字更不容易让人觉得卡住 */
function skeleton(n = 6, cls = 'sk-row') {
  return Array.from({ length: n }, () => `<div class="${cls}"><i></i><span><b></b><em></em></span></div>`).join('');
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
  state.account = st.last_account;
  renderAccountSelect();
  document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));
  $('#account').addEventListener('change', () => {
    state.account = $('#account').value;
    // 换了账号：导出页的会话列表和条数都要重新加载
    state.exportSessions = null; state.exportSessionsLoaded = false; state.exportCounts = null; state.exportCountsFor = null;
    state.exportPicked = new Set();
    loadSessions();
    if ($('#tab-export').classList.contains('active')) loadExportList();
  });
  $('#session-search').addEventListener('input', () => {
    state.q = $('#session-search').value.trim();
    $('#session-clear').hidden = !state.q;
    debouncedRenderSessions();
  });
  $('#session-clear').addEventListener('click', () => {
    $('#session-search').value = '';
    state.q = '';
    $('#session-clear').hidden = true;
    renderSessions();
    $('#session-search').focus();
  });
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
  ['wheel', 'touchmove', 'keydown'].forEach((ev) =>
    $('#messages').addEventListener(ev, () => { lastUserScroll = Date.now(); }, { passive: true }));
  bindExport();
  bindData();
  renderAccounts();
  pollJob('decrypt', 'decrypt');
  resumeExport();   // 页面刷新时如果还有导出在跑，继续显示它的进度并锁定按钮
  // 支持用网址直接打开某个标签页 / 会话 / 分类 / 搜索：
  //   /?tab=export   /?tab=chat&chat=wxid_xxx   /?tab=chat&cat=group&q=项目   /?tab=export&ecat=official&eq=示例
  const params = new URLSearchParams(location.search);
  if (params.get('cat')) state.cat = params.get('cat');
  if (params.get('q')) { state.q = params.get('q'); $('#session-search').value = state.q; }
  if (params.get('ecat')) state.exportCat = params.get('ecat');
  if (params.get('eq')) $('#export-search').value = params.get('eq');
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
  // 切到“数据与解密”时重新读一次账号状态：解密可能刚刚在后台完成
  if (name === 'data') refreshStatus().catch(() => {});
}

/* ---------------- 会话列表 ---------------- */
const debouncedRenderSessions = debounce(() => renderSessions(), 120);
/* 分类 + 搜索都在本地过滤：会话列表一次取回，切换分类、输入关键词都是即时响应 */
function filterSessions(list, cat, q) {
  const key = (q || '').trim().toLowerCase();
  return (list || []).filter((s) => {
    if (cat && cat !== 'all' && catOf(s) !== cat) return false;
    if (!key) return true;
    return `${s.name || ''}\n${s.username || ''}\n${s.summary || ''}`.toLowerCase().includes(key);
  });
}
/* 每个分类有多少个会话（按搜索词过滤后统计，所以搜索时数字会跟着变） */
function countCats(list, q) {
  const out = { all: 0, chat: 0, group: 0, official: 0, wecom: 0, other: 0 };
  for (const s of filterSessions(list, 'all', q)) { out.all += 1; out[catOf(s)] = (out[catOf(s)] || 0) + 1; }
  return out;
}
function renderChips(sel, counts, cur, onPick) {
  const box = $(sel);
  if (!box) return;
  box.innerHTML = CATS.map((c) => `<button type="button" class="chip${c.id === cur ? ' on' : ''}" data-cat="${c.id}"
      aria-pressed="${c.id === cur}"><span>${c.label}</span><i>${counts[c.id] || 0}</i></button>`).join('');
  box.onclick = (e) => {
    const b = e.target.closest('.chip');
    if (b && b.dataset.cat !== cur) onPick(b.dataset.cat);
  };
}

async function loadSessions() {
  if (!state.account) return;
  const list = $('#session-list');
  list.innerHTML = skeleton(7);
  try {
    const data = await api('sessions', { name: state.account, limit: 20000 });
    state.sessions = data.sessions || [];
    state.kinds = data.kinds || {};
    renderSessions();
  } catch (e) {
    list.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

function renderSessions() {
  const list = $('#session-list');
  const counts = countCats(state.sessions, state.q);
  renderChips('#session-chips', counts, state.cat, (cat) => { state.cat = cat; renderSessions(); });
  const items = filterSessions(state.sessions, state.cat, state.q);
  const catName = (CATS.find((c) => c.id === state.cat) || CATS[0]).label;
  setText('#session-count', state.q
    ? `“${state.q}” 在${catName}里找到 ${items.length} 个会话`
    : `${catName} · 共 ${items.length} 个会话`);
  const clear = $('#session-clear');
  if (clear) clear.hidden = !state.q;
  list.replaceChildren();
  if (!items.length) {
    list.innerHTML = `<div class="empty">${state.sessions.length ? '没有匹配的会话，换个关键词或分类试试' : '这个账号还没有会话'}</div>`;
    return;
  }
  const frag = document.createDocumentFragment();
  for (const s of items) {
    const tag = KIND_TAG[s.kind] || (s.is_group ? KIND_TAG.group : null);
    const unread = s.unread > 0 ? `<b class="s-unread">${s.unread > 99 ? '99+' : s.unread}</b>` : '';
    const node = el(`<div class="session${s.username === state.chat ? ' active' : ''}" data-u="${esc(s.username)}">
      <img class="s-ava" src="${avatarUrl(state.account, s.username)}" loading="lazy" alt="">
      <div class="s-main">
        <div class="s-top"><span class="s-name">${hl(s.name, state.q)}</span>${tag ? `<span class="tag ${tag.c}">${tag.t}</span>` : ''}</div>
        <div class="s-sum">${hl(s.summary, state.q) || '<span class="s-none">（没有消息）</span>'}</div>
      </div>
      <div class="s-side"><span class="s-time">${shortTime(s.time)}</span>${unread}</div></div>`);
    node.addEventListener('click', () => openChat(s.username, s.name));
    frag.appendChild(node);
  }
  list.appendChild(frag);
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
    oldest: '', newest: '', count: 0, loaded: 0, eofOld: false, eofNew: false,
    busyOld: false, busyNew: false, daysBusy: false, loading: false, failed: false, gen: 0, scrollTop: 0,
  };
  views.set(username, v);
  if (views.size > KEEP_VIEWS) views.delete([...views.keys()][0]);   // 只保留最近打开的几个会话
  return v;
}

/* 整屏还没有消息时的大块加载动画：转圈 + 几行气泡骨架，比顶部一个小黑胶囊体面得多 */
function feedLoading(v, text = '正在加载消息…') {
  let n = v.feed.querySelector('.feed-loading');
  if (!n) {
    const rows = ['left', 'right', 'left', 'left', 'right'].map((side, i) =>
      `<div class="fl-b ${side}"><i></i><span style="width:${[46, 34, 58, 40, 52][i]}%"></span></div>`).join('');
    n = el(`<div class="feed-loading"><div class="fl-ring"></div><div class="fl-text"></div><div class="fl-bubbles">${rows}</div></div>`);
    v.feed.replaceChildren(n);
  }
  n.querySelector('.fl-text').textContent = text;
}
function feedLoadingOff(v) { v.feed.querySelector('.feed-loading')?.remove(); }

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
  const info = state.sessions.find((x) => x.username === username);
  const tag = KIND_TAG[(info && info.kind) || (username.endsWith('@chatroom') ? 'group' : '')];
  const kindEl = $('#chat-kind');
  if (kindEl) { kindEl.hidden = !tag; if (tag) { kindEl.textContent = tag.t; kindEl.className = 'tag ' + tag.c; } }
  $('#date-pill').hidden = false;
  loadDays(v);
  if (v.nodes.length) {                                       // 以前打开过：原样恢复
    scrollTo(v.scrollTop);
    updateChrome(v, true);
    return;
  }
  // 换会话时先把上一条会话的条数清掉，否则新会话没消息时会顶着旧数字
  setText('#chat-count', '加载中…');
  setText('#chat-pos', '');
  scrollTo(0);
  setStatus(statusTop, '');                                   // 整屏加载动画已经说明一切，不要再压一个小黑胶囊
  v.loading = true;
  feedLoading(v);
  await loadPage(v, { latest: true });
  v.loading = false;
  if (cur === v) {
    feedLoadingOff(v);
    scrollTo(box().scrollHeight);
    updateChrome(v, true);
    setStatus(statusTop, v.nodes.length && v.eofOld ? '已经是最早的消息' : '');
  }
}

/* 向服务器取一页消息。opts: {latest} 从最新一条开始；{before} 更早；{after} 更新；{at} 从某个时间点开始
   分页用游标（"库序号:毫秒时间:行号"）而不是行号：同一个会话的消息分散在多个库里，各库的行号会重复。 */
async function loadPage(v, opts) {
  const gen = v.gen;
  const params = { name: state.account, chat: v.chatToken, limit: opts.latest ? PAGE_FIRST : PAGE_MORE };
  if (opts.before && v.oldest) params.before = v.oldest;
  if (opts.after && v.newest) params.after = v.newest;
  if (opts.at) params.at = opts.at;
  let data;
  try {
    data = await api('messages', params);
  } catch (e) {
    if (gen === v.gen && cur === v) { v.failed = true; setStatus(statusTop, `加载失败：${e.message}`); }
    return null;
  }
  if (gen !== v.gen || cur !== v) return null;                // 期间切换了会话或跳转了日期：丢弃过期结果
  v.failed = false;
  const msgs = data.messages;
  v.count = data.count;
  if (opts.latest || opts.at) {                               // 从头开始：清空原来的内容
    v.feed.replaceChildren();
    v.nodes = [];
    v.loaded = 0;
    v.oldest = v.newest = '';
    v.eofOld = false;
    v.eofNew = !!opts.latest;
  }
  if (msgs.length) v.feed.querySelector('.empty')?.remove();  // 有消息了，把“空会话”的提示撤掉
  const { frag, nodes } = build(v, msgs, opts.after ? 'append' : 'prepend');
  if (opts.after) v.feed.appendChild(frag);
  else v.feed.insertBefore(frag, v.feed.firstChild);
  if (opts.after) v.nodes.push(...nodes); else v.nodes.unshift(...nodes);
  v.loaded += nodes.length;
  if (msgs.length) {
    if (!opts.after) v.oldest = msgs[0].cur;                  // 这批里最旧的一条
    if (opts.after || opts.latest || opts.at) v.newest = msgs[msgs.length - 1].cur;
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

/* 程序自己改滚动位置时浏览器同样会触发 scroll 事件：只有用户真的在滚（滚轮 / 触摸 / 键盘）
   才弹“当前日期”标签，否则刚打开会话就有一个标签压在日期分隔条上。 */
let lastUserScroll = -1e12;
function scrollTo(top) {
  box().scrollTop = top;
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
  scrollTo(top + (b.scrollHeight - height));                   // 正在看的消息保持在原处
  setStatus(statusTop, v.eofOld ? '已经是最早的消息' : '');
  updateChrome(v, true);
}

async function loadNewer(v) {
  if (v.eofNew || v.busyNew || !v.nodes.length) return;
  v.busyNew = true;
  const gen = v.gen;
  const r = await loadPage(v, { after: true });
  v.busyNew = false;
  if (gen !== v.gen || cur !== v) return;
  const b = box();
  if (b.scrollHeight - b.clientHeight - b.scrollTop < 80) scrollTo(b.scrollHeight);
  updateChrome(v, true);
  if (r && r.msgs.length && !v.eofNew && b.scrollHeight - b.clientHeight - b.scrollTop < 500) loadNewer(v);
}

async function jumpToLatest() {
  if (!cur) return;
  const v = cur;
  closeJumpMenu();
  if (v.eofNew && v.nodes.length) { scrollTo(box().scrollHeight); return; }
  v.gen++;
  v.busyOld = v.busyNew = false;
  await loadPage(v, { latest: true });
  if (cur !== v) return;
  feedLoadingOff(v);
  scrollTo(box().scrollHeight);
  setStatus(statusTop, v.eofOld ? '已经是最早的消息' : '');
  updateChrome(v, true);
}

async function jumpToDay(day) {
  if (!cur || !day) return;
  const v = cur;
  v.gen++;
  v.busyOld = v.busyNew = false;
  closeJumpMenu();
  scrollTo(0);
  setStatus(statusTop, '');                                   // 同样是整屏重载：用大块加载动画，不要小黑胶囊
  v.loading = true;
  feedLoading(v, '正在跳到这一天…');
  await loadPage(v, { at: day.ts });                          // 从这一天第一条消息的时间点开始
  v.loading = false;
  if (cur !== v) return;
  feedLoadingOff(v);
  scrollTo(0);                                                 // 这一天的第一条消息显示在最上面
  setStatus(statusTop, v.eofOld ? '已经是最早的消息' : '');
  updateChrome(v, true);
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
    updateChrome(v, Date.now() - lastUserScroll > 600);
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

/* 更新：顶部日期标签、“已显示多少条” */
function updateChrome(v, quiet = false) {
  if (!v.nodes.length) {
    // 还在加载 / 请求失败：只更新条数，绝不显示“数据库里没有消息记录”的空卡片（那是加载完之后的结论）
    if (v.loading || v.failed) {
      setText('#chat-count', v.loading ? '加载中…' : `共 ${(v.count || 0).toLocaleString()} 条`);
      setText('#chat-pos', '');
      $('#chat-latest').disabled = true;
      return;
    }
    // 确实加载完了但一条都没有：把条数写清楚，并给一句说明
    setText('#chat-count', `共 ${(v.count || 0).toLocaleString()} 条`);
    setText('#chat-pos', v.count ? '' : '数据库里没有这个会话的消息记录');
    $('#chat-latest').disabled = true;
    if (!v.feed.querySelector('.empty')) {
      v.feed.appendChild(el('<div class="empty">这个会话在数据库里没有消息记录<br><span class="empty-sub">可能是空会话，或消息还没同步到这台电脑</span></div>'));
    }
    return;
  }
  const b = box();
  const top = b.getBoundingClientRect().top;
  let lo = 0, hi = v.nodes.length - 1;
  while (lo < hi) {                                           // 二分查找：视口顶部落在第几条消息上
    const mid = (lo + hi) >> 1;
    if (v.nodes[mid].getBoundingClientRect().bottom > top + 1) hi = mid; else lo = mid + 1;
  }
  // 刚打开 / 刚跳转时不弹日期标签（屏幕上本来就看得到日期），只有滚动时才提示
  if (!quiet) showPill(dayLabel(dayKey(v.nodes[lo].dataset.ts)));
  // 只报“已经显示了多条少”这种实打实的数字；不估算“当前位置百分之几”——按条数估的位置和实际滚动位置对不上
  $('#chat-count').textContent = `共 ${v.count.toLocaleString()} 条`;
  $('#chat-pos').textContent = v.eofOld && v.eofNew ? `已显示全部 ${v.count.toLocaleString()} 条`
    : `已显示 ${v.loaded.toLocaleString()} / ${v.count.toLocaleString()} 条`;
  const atBottom = b.scrollHeight - b.clientHeight - b.scrollTop < 80;
  $('#chat-latest').disabled = v.eofNew && atBottom;
}

async function loadDays(v) {
  if (v.days || v.daysBusy) return;
  v.daysBusy = true;
  let pending = false;
  try {
    const data = await api('days', { name: state.account, chat: v.chatToken });
    if (data.pending) { pending = true; return; }             // 后台还在统计：过一会儿再来取
    v.days = data.days || [];
    if (cur === v) updateChrome(v, true);
  } catch (e) { /* 日期列表只是“跳到日期”用，取不到不影响看消息 */ }
  finally {
    v.daysBusy = false;
    if (pending) setTimeout(() => loadDays(v), 1200);
  }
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
/* 兜底清洗：后端已经把引用 / 系统提示里的标签翻成人话了，这里再挡一道，任何残留的 <标签> 都不许上屏 */
function cleanText(s) {
  return String(s ?? '').replace(/<[^<>]{0,8000}>/g, '').replace(/\s+/g, ' ').trim();
}
/* 红包 / 转账卡片的小图标（用线条图标，不用彩色 emoji，保持整体克制） */
const ICON_HB = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16a1 1 0 011 1v12a1 1 0 01-1 1H4a1 1 0 01-1-1V6a1 1 0 011-1z" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M3 9.5c2.6 1.9 5.5 2.8 9 2.8s6.4-.9 9-2.8" fill="none" stroke="currentColor" stroke-width="1.6"/><circle cx="12" cy="12.4" r="1.9" fill="currentColor"/></svg>';
const ICON_TF = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h13m0 0l-3.2-3.2M17 8l-3.2 3.2M20 16H7m0 0l3.2-3.2M7 16l3.2 3.2" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>';
function renderMessage(m, v) {
  if (m.kind === 'system') {
    const n = el('<div class="sysmsg"></div>');
    n.appendChild(richText(cleanText(m.text)));
    return n;
  }
  const me = !!m.is_send;
  const who = me ? '我' : (m.sender_name || m.sender);
  const node = el(`<div class="msg${me ? ' me' : ''}"><img class="avatar" src="${avatarUrl(state.account, m.sender)}" loading="lazy" alt="">
      <div class="body"><div class="meta"><span class="who${me ? ' me' : ''}">${esc(who)}</span><time>${fullTime(m.time)}</time></div><div class="bubble"></div></div></div>`);
  const b = node.querySelector('.bubble');
  const info = m.media || {};
  const kind = m.kind;
  if (kind === 'text') b.appendChild(richText(m.text));
  else if (kind === 'quote') {
    const q = m.quote || {};
    b.innerHTML = `<div class="quote">${q.name ? esc(q.name) + '：' : ''}${esc(cleanText(q.content) || '[消息]')}</div>`;
    b.appendChild(richText(m.text || ''));
  } else if (kind === 'transfer' || kind === 'redpacket') {
    const hb = kind === 'redpacket';
    b.classList.add('pay');
    b.innerHTML = `<div class="pay-card ${hb ? 'hb' : 'tf'}"><div class="pay-ico">${hb ? ICON_HB : ICON_TF}</div>`
      + `<div class="pay-main"><div class="pay-t">${hb ? '微信红包' : '转账'}</div>`
      + `<div class="pay-a">${esc(hb ? (m.greeting || m.amount || '恭喜发财，大吉大利') : (m.amount || '—'))}</div>`
      + `${m.pay_status ? `<div class="pay-s">${esc(m.pay_status)}</div>` : ''}`
      + `${m.memo ? `<div class="pay-s">备注：${esc(m.memo)}</div>` : ''}</div></div>`;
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
    const a = el(`<audio src="/api/voice?name=${enc(state.account)}&chat=${v.chatToken}&cur=${enc(m.cur || '')}&id=${m.id}&t=${m.time}" controls preload="none"></audio>`);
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
  list.innerHTML = skeleton(6, 'sk-row thin');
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
  const key = (q || '').trim();
  const picked = pickedSet();
  const counts = state.exportCounts || {};
  const all2 = state.exportSessions || [];
  renderChips('#export-chips', countCats(all2, key), state.exportCat, (cat) => {
    state.exportCat = cat;
    renderExportList($('#export-search').value);
  });
  const items = filterSessions(all2, state.exportCat, key);
  list.replaceChildren();
  if (!items.length) {
    list.innerHTML = `<div class="empty small">${state.exportSessions ? '没有匹配的会话，换个关键词或分类试试' : '会话列表还没有加载'}</div>`;
    updatePicked();
    return;
  }
  const frag = document.createDocumentFragment();
  for (const s of items) {
    const checked = all || picked.has(s.username);
    const c = counts[s.username];
    const tag = KIND_TAG[s.kind] || (s.is_group ? KIND_TAG.group : null);
    frag.appendChild(el(`<label class="pick" data-u="${esc(s.username)}"><input type="checkbox" value="${esc(s.username)}" ${checked ? 'checked' : ''} ${exportBusy ? 'disabled' : ''}>
      <span class="pn" title="${esc(s.username)}">${hl(s.name, key)}</span>${tag ? `<span class="tag ${tag.c}">${tag.t}</span>` : ''}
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
  document.querySelectorAll('#export-list input, #export-all, #export-search, #export-format, #export-start, #export-end, #export-media, #export-dir, #export-chips .chip, #export-select-visible, #export-clear')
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
  $('#export-search').addEventListener('input', debounce(() => renderExportList($('#export-search').value), 120));
  // 把当前筛选出来的（某个分类 / 搜索结果）全部勾上，或全部取消
  $('#export-select-visible').addEventListener('click', () => {
    const items = filterSessions(state.exportSessions || [], state.exportCat, $('#export-search').value);
    if (!items.length) { toast('当前筛选下没有会话', 'warn'); return; }
    $('#export-all').checked = false;
    const picked = pickedSet();
    const allPicked = items.every((s) => picked.has(s.username));
    for (const s of items) { if (allPicked) picked.delete(s.username); else picked.add(s.username); }
    renderExportList($('#export-search').value);
    toast(allPicked ? `已取消勾选这 ${items.length} 个会话` : `已勾选这 ${items.length} 个会话`, 'info');
  });
  $('#export-clear').addEventListener('click', () => {
    $('#export-all').checked = false;
    pickedSet().clear();
    renderExportList($('#export-search').value);
    toast('已清空选择', 'info');
  });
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
/* 下拉框里的文字：有昵称就显示“昵称（wxid）”，没有就只显示账号名 */
function accountLabel(a) {
  const base = a.nickname ? `${a.nickname}（${a.name}）` : a.name;
  return a.decrypted ? base : `${base}（未解密）`;
}
function renderAccountSelect() {
  const st = state.status;
  if (!st) return;
  const sel = $('#account');
  sel.innerHTML = st.accounts.map((a) => `<option value="${esc(a.name)}">${esc(accountLabel(a))}</option>`).join('') ||
    '<option value="">（没有找到账号）</option>';
  if (!st.accounts.some((a) => a.name === state.account)) state.account = st.last_account || '';
  sel.value = state.account;
}
/* 只刷新账号状态（列表 + 下拉框），不重新加载会话 */
async function refreshStatus() {
  state.status = await api('status');
  renderAccountSelect();
  renderAccounts();
  return state.status;
}
function accountAvatarUrl(a) {
  return `/api/account_avatar?name=${enc(a.name)}&v=${a.has_avatar ? 1 : 0}`;
}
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
      <td><div class="acc-cell">
        <img class="acc-ava" src="${accountAvatarUrl(a)}" alt="" loading="lazy">
        <div class="acc-meta"><code>${esc(a.name)}</code>${a.nickname ? `<span class="acc-nick">${esc(a.nickname)}</span>` : ''}</div>
      </div></td>
      <td>${a.type === 'wechat' ? '微信目录' : '手动导入'}</td>
      <td>${a.decrypted ? '<span class="tag ok">已解密</span>' : '<span class="tag warn">未解密</span>'}</td>
      <td>${a.has_key ? '<span class="tag ok">已保存</span>' : '<span class="tag no">无</span>'}</td>
      <td>${a.image_key ? '<span class="tag ok">已保存</span>' : (a.media_exists ? '<span class="tag warn">未获取</span>' : '<span class="tag no">无媒体目录</span>')}</td>
      <td>${a.type === 'imported' ? '' : `<button class="ghost" data-act="decrypt" data-name="${esc(a.name)}">${a.decrypted ? '重新解密' : '解密'}</button>
          <button class="ghost" data-act="rescan" data-name="${esc(a.name)}">重新提取密钥</button>`}<button class="ghost" data-act="media" data-name="${esc(a.name)}" title="设置图片、视频、文件所在的微信数据目录">媒体目录</button>
          <button class="ghost" data-act="use" data-name="${esc(a.name)}" ${a.decrypted ? '' : 'disabled'}>查看</button></td></tr>`).join('');
}
function bindData() {
  // 页面切回来时（比如在别处解完密）重新读一次账号状态
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshStatus().catch(() => {}); });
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
  const prev = state.account;
  const st = await refreshStatus();
  if (prev !== st.last_account) {
    state.exportSessions = null; state.exportSessionsLoaded = false; state.exportCounts = null; state.exportCountsFor = null;
    state.exportPicked = new Set();
  }
  state.account = st.last_account;
  $('#account').value = state.account;
  loadSessions();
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
  // 刚开始（还在提取密钥等没有进度可报的阶段）：整条蓝色来回流动，让人看得出“正在跑”
  const waiting = job.status === 'running' && pct < 2;
  if (bar) {
    bar.style.width = waiting ? '100%' : `${pct}%`;
    bar.parentElement.classList.toggle('indeterminate', waiting);
  }
  setText(`#${boxId}-pct`, waiting ? '…' : `${pct}%`);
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
  // 解密 / 密钥任务会改变账号状态：运行中定时刷新账号列表和下拉框，不用等任务结束
  const live = kind === 'decrypt' || kind === 'imagekey';
  let ticks = 0;
  const tick = async () => {
    try {
      const job = await api(`${kind}/status`);
      if (!job || job.status === 'none') {
        clearInterval(pollers[boxId]);
        if (card) card.hidden = true;
        if (live) refreshStatus().catch(() => {});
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
      if (live && job.status === 'running' && ++ticks % 3 === 0) refreshStatus().catch(() => {});
      if (job.status === 'done' || job.status === 'error') {
        clearInterval(pollers[boxId]);
        try { await refreshStatus(); loadSessions(); } catch (e) { /* 忽略 */ }
        if (job.status === 'done' && kind === 'decrypt') toast('解密完成，账号列表已更新', 'ok');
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
