/* Local operator interface. No generated text is interpreted as HTML. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const token = document.querySelector('meta[name="operator-token"]')?.content || '';
  const VIEWS = {
    overview: ['实验总览', '在同一处查看运行状态、十三步进度、记忆健康与可核验证据。'],
    events: ['事件时间线', '按预设、参与者、类别与级别检索实验活动；支持 #序号 直达。'],
    programs: ['程序与后台任务', '追踪源码摘要、报错标签、提交回执与后台任务。'],
    chat: ['协作聊天', '阅读参与者协作过程、投递卫生，并区分服务端证据与客户端观察。'],
    memory: ['记忆文件', '只读实时浏览团队共享与各 Agent 私有记忆，监控符号链接与 Pi 50KB 水位。'],
    evidence: ['证据与评估', '从可核验证据理解结果，区分十三步里程碑、成就与配方解锁。'],
    observer: ['Observer 审阅', '独立模型的证据审阅、矛盾告警、滚动笔记与基础设施观察。'],
    resources: ['资源与 LLM', '查看上下文锯齿、压缩健康、思考链分布、缓存与费用分账。'],
    figures: ['论文图表', '按论文图 1/3/4/5/6/8/12/13/14 的口径动态回放本 run 的过程、阶段与证据。'],
    live: ['实时多视角导播台', '同源低延迟 WebGL 画面 · 原版 1.20.1 真实 HUD / 背包 [E] 与锁定第三视角环绕 [F5]。']
  };
  const PAGE_ICONS = {
    overview: 'map.png', events: 'clock.png', programs: 'redstone.png', chat: 'writable_book.png',
    memory: 'bookshelf.png', evidence: 'spyglass.png', observer: 'ender_eye.png',
    resources: 'gold_ingot.png', figures: 'painting.png', live: 'ender_pearl.png'
  };
  const LABELS = {
    running: '运行中', succeeded: '已完成', failed: '失败', timed_out: '超时', cancelled: '已取消',
    interrupted: '基础设施中断', invalidated: '已失效', rejected: '已拒绝', accepted: '已接收', submitted: '已提交',
    pending: '等待中', queued: '排队中', applying: '执行中', applied: '已执行', completed: '已完成',
    stopped: '已停止', stopping: '停止中', paused: '已暂停', frozen: '已冻结', success: '已核验成功',
    capability_success: '已核验成功', diagnostic_pass: '诊断通过', diagnostic_only: '诊断运行',
    budget_exhausted: '预算耗尽', infra_failed: '基础设施失败', model_failed: '模型失败',
    stalled: '无进展停止', unknown: '未知', observe_only: '仅观察', not_started: '尚未开始',
    not_succeeded: '尚未满足任务标准', insufficient_evidence: '证据不足', unsupported: '暂无可用评估规则',
    verified: '已验证', player_claim: '玩家声明', contradicted: '相互矛盾',
    agent_decision: '玩家决策', observer_review: 'Observer 审阅', context_compaction: '上下文交接',
    player: '玩家', observer: 'Observer', server: '服务器', runtime: '运行时', harness: '框架',
    agent_claim: 'Agent 声明', client: '客户端', strict: '严格模式', paper_aligned: '论文对齐模式',
    warning: '预警', rescue: '救援', shared_storage: '共享储物', lesson: '经验', lessons: '经验', coordinates: '坐标'
  };
  const EVENTS = {
    execution_started: '程序开始', execution_accepted: '程序已接收', execution_submitted: '程序已提交',
    execution_finished: '程序结束', execution_succeeded: '程序完成', execution_failed: '程序失败',
    execution_timed_out: '程序超时', execution_cancelled: '程序已取消', execution_interrupted: '程序中断',
    job_started: '后台任务开始', job_finished: '后台任务结束', job_cancelled: '后台任务已取消',
    model_admitted: '模型调用已准入', model_request: '模型请求', model_response: '模型返回', model_usage: '模型用量结算',
    context_compacted: '上下文完成交接', observer_report: 'Observer 提交审阅', observer_degraded: 'Observer 已降级',
    observer_outcome: 'Observer 状态变化', observer_infra_issue: 'Observer 基础设施请求',
    observer_review_session_reset: 'Observer 会话重置',
    bot_chat: '游戏聊天', game_chat: '游戏聊天', server_chat: '服务器聊天',
    bot_death: '客户端死亡观察', server_player_death: '服务器死亡记录', server_log_segment: '服务端日志证据',
    server_advancement: '服务器进度记录', first_success_verified: '首次成功已核验',
    world_restored: '世界已恢复', runtime_reset: '运行时已重建', soft_reset: '软重置',
    run_started: '实验开始', run_resumed: '实验恢复', run_finished: '实验结束', run_stopped: '实验停止',
    control_applied: '操作者指令已执行', control_failed: '操作者指令失败', control_requested: '操作者请求',
    checkpoint_saved: '检查点已保存', resource_sample: '资源采样', resource_guard_sample: '资源采样',
    effective_environment_verified: '实际环境已核验', deployment_provenance_verified: '部署来源已记录',
    web_usage: 'Web 检索'
  };
  const CHAT_LABEL_DEFS = [
    ['warning', '预警'], ['rescue', '救援'], ['shared_storage', '共享储物'],
    ['lesson', '经验'], ['coordinates', '坐标']
  ];
  const PAPER_COLORS = ['#4f74b8', '#d97a26', '#2f8f63', '#a83f9b'];
  const CHAT_DARK_COLORS = ['#8cb4ff', '#ffb566', '#72e3a8', '#e594dc'];
  const PRICE_MODES = {
    peak: { input: 0.30, cached_input: 0.006, output: 1.20, label: 'DeepSeek 标准日间 (0.30 / 0.006 / 1.20 USD/1M)' },
    offpeak: { input: 0.15, cached_input: 0.003, output: 0.60, label: 'DeepSeek 夜间半价 (0.15 / 0.003 / 0.60 USD/1M)' }
  };

  const pageState = () => ({
    items: [], cursor: null, hasMore: false, loaded: false, busy: false,
    revision: 0, queuedReset: false, scope: {}, completeness: {}, filters: {}, summary: {}
  });
  const state = {
    run: new URLSearchParams(location.search).get('run') || '', runs: [],
    overview: {}, status: {}, report: null, reportState: 'not_loaded', reportSource: 'none',
    view: 'overview', programTab: 'programs', measurementWindow: 'full_session',
    stageTab: 'milestones', observerFilter: 'all',
    eventPreset: 'signal', pendingEvents: [],
    chatOrder: 'desc', chatLabel: '',
    priceMode: 'ledger', sawtoothActor: 'all',
    llmHealth: null, llmHealthAt: 0, llmHealthBusy: false,
    liveHud: null, liveHudAt: 0,
    memoryIndex: null, memoryAt: 0, memoryBusy: false, memoryQuery: '',
    memorySelected: null, memoryFile: null, memoryDiffMode: false,
    memoryPrevMeta: Object.create(null), memoryPrevContent: Object.create(null),
    // Live broadcast deck state
    liveLayout: 'grid22', liveFocus: 'player1', liveCameraMode: 'first',
    liveQuality: 'fast', liveShowHud: true, liveInvOpen: false, liveMapOpen: false,
    liveMountedSig: '', liveCards: new Map(), liveFrames: new Map(), liveCardMeta: new Map(), liveLeaveTimer: null, livePendingInv: new Set(),
    worldDeepLink: null,
    generation: 0, poll: true, coreBusy: null, resourcesBusy: null,
    resourceItems: [], resourceCursor: null, resourceMore: false,
    resourceScope: {}, resourceCompleteness: {}, resourceLoaded: false, resourceHistory: false,
    liveReportAt: 0, figuresAt: 0,
    pages: Object.fromEntries(['events', 'programs', 'jobs', 'chat', 'observer'].map(key => [key, pageState()])),
    drawerGeneration: 0, drawerFocus: null, drawerEventSeq: null,
    pendingControl: null, controlCommand: null, lastError: '', stageLimit: 40
  };

  const node = (tag, text, className) => {
    const result = document.createElement(tag);
    if (text !== undefined && text !== null) result.textContent = String(text);
    if (className) result.className = className;
    return result;
  };
  const svgEl = (tag, attrs = {}, text = null) => {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) el.setAttribute(k, String(v));
    if (text !== null) el.textContent = String(text);
    return el;
  };
  const obj = value => value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  const arr = value => Array.isArray(value) ? value : [];
  const num = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
  const label = value => LABELS[value] || (value == null || value === '' ? '未知' : String(value));
  const number = (value, digits = 0) => num(value) === null ? '未知' : value.toLocaleString('zh-CN', {maximumFractionDigits: digits});
  const compactTokens = value => {
    const n = num(value);
    if (n === null) return '未知';
    if (n >= 1e6) return (n / 1e6).toLocaleString('en-US', {maximumFractionDigits: 1}) + 'M';
    if (n >= 1e3) return (n / 1e3).toLocaleString('en-US', {maximumFractionDigits: 1}) + 'K';
    return number(n);
  };
  const partialNumber = (exact, partialSum, unknownCount) => {
    if (num(exact) !== null) return number(exact);
    if (num(partialSum) !== null) {
      const unk = num(unknownCount);
      return number(partialSum) + (unk ? '（' + number(unk) + ' 次未知）' : '（含未知）');
    }
    return '未知';
  };
  const pricingMissing = () => state.overview.completeness?.pricing_configured === false;
  const displayPricesActive = () => state.overview.completeness?.display_prices_active === true;
  const displayRateText = () => {
    const r = obj(state.overview.costs?.display_prices);
    const parts = [];
    if (num(r.input) !== null) parts.push('in ' + r.input);
    if (num(r.cached_input) !== null) parts.push('hit ' + r.cached_input);
    if (num(r.output) !== null) parts.push('out ' + r.output);
    if (num(r.reasoning) !== null) parts.push('reason ' + r.reasoning);
    return parts.length ? parts.join(' / ') + ' USD/1M' : '参考价';
  };
  const money = value => num(value) === null ? '未知' : '$' + value.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 4});
  const costDisplay = (value, {fallback = '未知'} = {}) => num(value) !== null ? money(value) : (pricingMissing() ? '未配价格表' : fallback);
  const short = (value, length = 120) => value == null ? '未知' : String(value).slice(0, length) + (String(value).length > length ? '…' : '');
  const jsonText = value => { try { return JSON.stringify(value, null, 2); } catch { return '无法显示该记录'; } };

  function time(value, full = false) {
    if (value == null || value === '') return '未知';
    const date = new Date(typeof value === 'number' && value < 1e11 ? value * 1000 : value);
    if (!Number.isFinite(date.getTime())) return short(value, 36);
    return date.toLocaleString('zh-CN', full
      ? {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false}
      : {hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false});
  }
  function duration(value) {
    if (num(value) === null) return '未知';
    const seconds = Math.max(0, value);
    if (seconds > 0 && seconds < .001) return '< 1 毫秒';
    if (seconds > 0 && seconds < 1) return number(seconds * 1000, 1) + ' 毫秒';
    if (seconds < 60) return number(seconds, seconds < 10 ? 1 : 0) + ' 秒';
    if (seconds < 3600) return Math.floor(seconds / 60) + ' 分 ' + Math.floor(seconds % 60) + ' 秒';
    return Math.floor(seconds / 3600) + ' 小时 ' + Math.floor(seconds % 3600 / 60) + ' 分';
  }
  function bytes(value) {
    if (num(value) === null) return '未知';
    if (value >= 1024 ** 3) return number(value / 1024 ** 3, 2) + ' GiB';
    if (value >= 1024 ** 2) return number(value / 1024 ** 2, 1) + ' MiB';
    if (value >= 1024) return number(value / 1024, 1) + ' KiB';
    return number(value) + ' B';
  }
  const percent = value => num(value) === null ? '未知' : number(value * 100, 1) + '%';
  function tone(value) {
    if (['failed', 'infra_failed', 'model_failed', 'contradicted', 'timed_out', 'error', 'bad', 'rejected'].includes(value)) return 'bad';
    if (value === 'running') return 'running';
    if (['succeeded', 'success', 'capability_success', 'verified', 'applied', 'completed', 'good'].includes(value)) return 'good';
    if (['warning', 'paused', 'frozen', 'interrupted', 'budget_exhausted', 'player_claim', 'diagnostic_pass', 'insufficient_evidence', 'degraded'].includes(value)) return 'warning';
    return 'neutral';
  }
  function badge(text, style = 'neutral') { return node('span', text, 'badge ' + style); }
  function playerIndex(actor) {
    const s = String(actor || '');
    const m = s.match(/^player(\d+)$/i);
    if (m) return Math.max(0, (Number(m[1]) - 1) % 4);
    return [...s].reduce((acc, ch) => acc + ch.charCodeAt(0), 0) % 4;
  }
  function actorColor(actor, darkBg = false) {
    const idx = playerIndex(actor);
    if (actor === 'observer') return darkBg ? '#d6a4ff' : '#7b2fbe';
    if (!/^player/i.test(String(actor || ''))) return darkBg ? '#d8d8d8' : '#555';
    return (darkBg ? CHAT_DARK_COLORS : PAPER_COLORS)[idx];
  }
  function actorAvatar(actor) {
    const name = String(actor || 'system');
    if (/^player/i.test(name)) {
      const idx = playerIndex(name);
      const wrap = node('span', null, 'mc-avatar p-color-' + idx);
      const img = document.createElement('img');
      img.src = '/figure-assets/avatar_' + idx + '.png';
      img.alt = '';
      img.setAttribute('aria-hidden', 'true');
      wrap.append(img);
      return wrap;
    }
    if (name === 'observer') {
      const wrap = node('span', null, 'mc-avatar');
      const img = document.createElement('img');
      img.src = '/ui-assets/ender_eye.png';
      img.alt = '';
      img.setAttribute('aria-hidden', 'true');
      wrap.append(img);
      return wrap;
    }
    const color = [...name].reduce((total, char) => total + char.charCodeAt(0), 0) % 4;
    return node('span', name.slice(0, 2).toUpperCase(), 'avatar color-' + color);
  }
  function actorCell(actor) {
    const cell = node('div', null, 'actor-cell');
    cell.append(actorAvatar(actor), node('span', actor || '系统', 'actor-label'));
    return cell;
  }
  function empty(container, title, description, columns) {
    const body = node('div', null, 'empty-state');
    body.append(node('div', '—', 'empty-symbol'), node('strong', title));
    if (description) body.append(node('p', description));
    if (columns) {
      const row = node('tr'), cell = node('td');
      cell.colSpan = columns; cell.append(body); container.replaceChildren(row); row.append(cell);
    } else container.replaceChildren(body);
  }
  function metric(container, title, value, unit, foot, accent = false) {
    const card = node('article', null, 'metric-card' + (accent ? ' accent' : ''));
    const heading = node('div', title, 'metric-label');
    const amount = node('div', value, 'metric-value' + (value === '未知' ? ' value-unknown' : ''));
    if (unit && value !== '未知') amount.append(node('small', unit));
    card.append(heading, amount, node('p', foot, 'metric-foot'));
    container.append(card);
    return card;
  }
  function facts(container, entries, className = 'metadata-grid') {
    const list = node('dl', null, className);
    for (const [title, value] of entries) {
      const group = node('div');
      group.append(node('dt', title), node('dd', value == null || value === '' ? '未知' : value));
      list.append(group);
    }
    container.replaceChildren(...list.children);
  }
  function errorMessage(error) {
    if (error?.name === 'AbortError') return '读取超时，请重试或缩小筛选范围。';
    return short(error?.message || error || '请求失败', 240);
  }
  function reportError(error) {
    const message = errorMessage(error);
    $('error-message').textContent = message; $('error-banner').hidden = false; state.lastError = message;
  }
  let toastTimer;
  function toast(message) {
    $('toast').textContent = message; $('toast').hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { $('toast').hidden = true; }, 4500);
  }
  async function api(path, parameters = {}, options = {}) {
    const url = new URL(path, location.origin);
    if (state.run && !['/api/runs', '/api/control'].includes(path)) url.searchParams.set('run', state.run);
    for (const [key, value] of Object.entries(parameters)) if (value !== undefined && value !== null && value !== '') url.searchParams.set(key, String(value));
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), 25000);
    try {
      const response = await fetch(url, {...options, signal: controller.signal, credentials: 'same-origin', cache: 'no-store'});
      const document = await response.json();
      if (!response.ok) { const error = new Error(document.error || '请求失败（HTTP ' + response.status + '）'); error.status = response.status; throw error; }
      return document;
    } finally { clearTimeout(timeout); }
  }
  function runInfo() {
    return {...(state.runs.find(run => run.id === state.run) || {}), ...obj(state.overview.run)};
  }
  function setConnection(kind, text) {
    $('connection').className = 'connection ' + kind;
    $('connection').lastElementChild.textContent = text;
  }

  // Deep-link coordinate jump to 3D saved-world map
  function jumpToWorld(x, y, z, dim = 'overworld', labelText = '') {
    const rx = Math.round(Number(x)), rz = Math.round(Number(z));
    if (!Number.isFinite(rx) || !Number.isFinite(rz)) return;
    state.worldDeepLink = { x: rx, y: Number.isFinite(Number(y)) ? Math.round(Number(y)) : null, z: rz, dim: dim || 'overworld', label: labelText };
    fig.tab = 'world';
    if (location.hash === '#figures') navigate('figures');
    else location.hash = 'figures';
    toast('已定位 3D 地图坐标 (' + rx + ', ' + rz + ')');
  }

  // Safely append text with clickable (x,y,z) coordinate chips + optional search <mark>
  const COORD_RE = /\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)/g;
  function appendTextHighlight(container, text, query) {
    if (!query) { container.append(document.createTextNode(text)); return; }
    const lower = text.toLowerCase(), q = query.toLowerCase();
    let idx = 0, pos = lower.indexOf(q);
    while (pos !== -1) {
      if (pos > idx) container.append(document.createTextNode(text.slice(idx, pos)));
      container.append(node('mark', text.slice(pos, pos + q.length), 'chat-hl'));
      idx = pos + q.length;
      pos = lower.indexOf(q, idx);
    }
    if (idx < text.length) container.append(document.createTextNode(text.slice(idx)));
  }
  function appendBoldAndHighlight(container, text, query) {
    const parts = String(text || '').split(/(\*\*[^*]{1,160}\*\*|`[^`]{1,160}`)/g);
    for (const part of parts) {
      if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
        const strong = node('strong');
        appendTextHighlight(strong, part.slice(2, -2), query);
        container.append(strong);
      } else if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
        const code = node('code', null, 'mem-inline-code');
        appendTextHighlight(code, part.slice(1, -1), query);
        container.append(code);
      } else if (part) {
        appendTextHighlight(container, part, query);
      }
    }
  }
  function appendWithCoords(container, text, { highlight = '', markdown = false } = {}) {
    const str = String(text || '');
    const emit = (t) => markdown ? appendBoldAndHighlight(container, t, highlight) : appendTextHighlight(container, t, highlight);
    COORD_RE.lastIndex = 0;
    let last = 0, m;
    while ((m = COORD_RE.exec(str)) !== null) {
      if (m.index > last) emit(str.slice(last, m.index));
      const x = Number(m[1]), y = Number(m[2]), z = Number(m[3]);
      if (Math.abs(x) <= 50000 && y >= -64 && y <= 320 && Math.abs(z) <= 50000) {
        const chip = node('button', '⌖ ' + Math.round(x) + ',' + Math.round(y) + ',' + Math.round(z), 'coord-chip');
        chip.type = 'button';
        chip.title = '在 3D 存档地图中定位此坐标';
        chip.addEventListener('click', ev => { ev.stopPropagation(); jumpToWorld(x, y, z, 'overworld', m[0]); });
        container.append(chip);
      } else {
        emit(m[0]);
      }
      last = m.index + m[0].length;
    }
    if (last < str.length) emit(str.slice(last));
  }

  async function loadRuns() {
    let cursor = null, catalog = null, first = null, seen = new Set(), discoveryTruncated = false, unavailable = 0;
    state.runs = [];
    do {
      catalog = await api('/api/runs', {cursor, limit: 100}); first = first || catalog;
      discoveryTruncated = discoveryTruncated || catalog.discovery_truncated === true;
      unavailable = Math.max(unavailable, num(catalog.unavailable_runs) ?? 0);
      for (const run of arr(catalog.runs)) if (!seen.has(run.id)) { seen.add(run.id); state.runs.push(run); }
      if (!catalog.has_more || catalog.next_cursor == null || String(catalog.next_cursor) === String(cursor)) break;
      cursor = catalog.next_cursor;
    } while (state.runs.length < 1000);
    state.runs = state.runs.slice(0, 1000);
    const issues = [];
    if (catalog?.has_more === true) issues.push('页面实验目录显示上限 1,000 项');
    if (discoveryTruncated) issues.push('目录扫描触及服务端时间或数量边界，发现结果可能不完整');
    if (unavailable) issues.push(number(unavailable) + ' 个实验目录暂不可读');
    state.catalogNotice = issues.join('；'); state.catalogTruncated = issues.length > 0;
    if (!state.runs.some(run => run.id === state.run)) state.run = first?.selected_run_id || state.runs[0]?.id || '';
    const select = $('run-select'); select.replaceChildren();
    for (const run of state.runs) {
      const title = run.name && run.name !== run.id ? run.name + ' · ' + run.id : run.id;
      const option = node('option', title + (run.active ? ' · 运行中' : '') + (run.diagnostic_only ? ' · 诊断' : ''));
      option.value = run.id; option.title = run.id; select.append(option);
    }
    if (!state.runs.length) { const option = node('option', '当前实验'); option.value = state.run; select.append(option); }
    select.value = state.run; select.title = state.run;
    if (state.catalogNotice) toast(state.catalogNotice + '。');
  }

  function renderChrome() {
    const overview = state.overview, info = runInfo();
    $('run-select').title = state.run;
    const status = typeof overview.status === 'string' ? overview.status : state.status.status;
    $('run-status').textContent = label(status); $('run-status').className = 'badge ' + tone(status);
    $('profile-badge').textContent = label(info.profile); $('profile-badge').hidden = !info.profile;
    $('diagnostic-badge').hidden = info.diagnostic_only !== true;
    $('nav-event-count').textContent = number(overview.counts?.events ?? state.status.event_count);
    if (state.memoryIndex?.sentinels) $('nav-memory-count').textContent = number(state.memoryIndex.sentinels.total_files);
    $('last-updated').textContent = '同步于 ' + time(Date.now());
    if (state.poll) setConnection('online', '实时同步'); else setConnection('paused', '刷新已暂停');
    const high = overview.scope?.ledger_through_event_seq;
    const diagnostic = info.diagnostic_only ? '诊断数据不代表真实游戏能力。' : '';
    $('scope-text').textContent = diagnostic + '总览基于全账本聚合' + (high != null ? '（截至事件 #' + high + '）' : '') + '；列表有界分页。未知值不按零计算。' + (state.catalogNotice ? state.catalogNotice + '。' : '');
    for (const [id, format] of [['report-download-json', 'json'], ['report-download-md', 'md']]) {
      const url = new URL('/download/report.' + format, location.origin);
      if (state.run) url.searchParams.set('run', state.run);
      $(id).href = url;
    }
    const viewName = VIEWS[state.view]?.[0] || '实验观测台';
    document.title = viewName + ' · ' + (info.name || '实验') + ' · 实验观测台';
    populateHud();
    populateActors();
    updateControlFeedback();
  }

  function populateHud() {
    const overview = state.overview;
    const status = typeof overview.status === 'string' ? overview.status : state.status.status;
    const budget = obj(state.status.budget || overview.budget), costs = obj(overview.costs);
    const observer = obj(overview.observer), counts = obj(overview.counts);
    const set = (id, text, t) => { const element = $(id); if (!element) return; element.textContent = text; element.className = 'hud-value' + (t ? ' ' + t : ''); };
    set('hud-status', label(status), tone(status) === 'running' ? 'good' : tone(status));
    set('hud-time', duration(overview.active_wall_seconds ?? state.status.active_wall_seconds ?? state.report?.metrics?.wall_time_s));
    set('hud-programs', number(counts.programs) + ' 次提交');
    const calls = num(budget.calls), cost = num(costs.cost_usd) ?? (pricingMissing() || displayPricesActive() ? null : num(budget.cost_usd));
    const modelTail = cost !== null ? money(cost) + (displayPricesActive() ? ' (估)' : '') : (pricingMissing() && (num(budget.input_tokens) !== null || num(budget.output_tokens) !== null) ? compactTokens(budget.input_tokens) + '/' + compactTokens(budget.output_tokens) + ' tok' : costDisplay(cost));
    set('hud-model', number(calls) + ' 次 · ' + modelTail);
    const lh = state.llmHealth;
    if (lh && lh.prompt_stats) {
      const pMean = compactTokens(lh.prompt_stats.mean);
      const hitPct = lh.cache_stats?.hit_rate != null ? number(lh.cache_stats.hit_rate * 100, 1) + '%' : '—';
      set('hud-ctx', pMean + ' · ' + hitPct + ' 命中', (lh.cache_stats?.hit_rate || 0) >= 0.8 ? 'good' : 'warning');
    } else {
      set('hud-ctx', '—');
    }
    const observerText = observer.degraded ? '已降级' : counts.observer_reports ? number(counts.observer_reports) + ' 份报告' : (observer.outcome?.status ? label(observer.outcome.status) : '等待审阅');
    set('hud-observer', observerText, observer.degraded ? 'bad' : counts.observer_reports ? 'good' : null);
  }

  function populateActors() {
    const actors = new Set(arr(state.overview.actors).map(value => value.actor_id).filter(a => a && a !== 'server_collector'));
    arr(runInfo().players).forEach(value => actors.add(value));
    for (const select of document.querySelectorAll('.actor-select')) {
      const selected = select.value;
      for (const option of [...select.options].slice(1)) option.remove();
      for (const actor of [...actors].sort()) { const option = node('option', actor); option.value = actor; select.append(option); }
      if (selected && !actors.has(selected)) { const option = node('option', selected); option.value = selected; select.append(option); }
      select.value = selected;
    }
  }

  async function loadCore() {
    const generation = state.generation;
    if (state.coreBusy === generation) return;
    state.coreBusy = generation;
    try {
      const results = await Promise.allSettled([api('/api/overview'), api('/api/status')]);
      if (generation !== state.generation) return;
      if (results[0].status === 'rejected' && results[1].status === 'rejected') throw results[0].reason;
      if (results[1].status === 'fulfilled') state.status = obj(results[1].value);
      if (results[0].status === 'fulfilled') state.overview = obj(results[0].value);
      else state.overview = {status: state.status.status, budget: state.status.budget, resources: state.status.resources, evaluation: state.status.evaluation, counts: {events: state.status.event_count}, costs: {cost_usd: null}};
      renderChrome(); renderOverview(); renderResources(); renderEvaluation(); renderObserverSummary();
      if (state.view === 'live') renderLive();
    } catch (error) { if (generation === state.generation) { setConnection('offline', '连接异常'); reportError(error); } }
    finally { if (state.coreBusy === generation) state.coreBusy = null; }
  }

  async function loadLiveHud() {
    const gen = state.generation;
    try {
      const data = await api('/api/live-hud');
      if (gen !== state.generation) return;
      state.liveHud = data; state.liveHudAt = Date.now();
      if (state.view === 'overview') renderActors();
      if (state.view === 'live') updateLiveHudPills();
    } catch { /* optional enrichment */ }
  }

  async function loadLlmHealth() {
    if (state.llmHealthBusy) return;
    const gen = state.generation;
    state.llmHealthBusy = true;
    try {
      const data = await api('/api/llm-health');
      if (gen !== state.generation) return;
      state.llmHealth = data; state.llmHealthAt = Date.now();
      populateHud();
      if (state.view === 'resources') renderResources();
      if (state.view === 'overview') renderOverview();
      if (state.view === 'evidence') renderEvaluation();
      if (state.view === 'figures' && $('fig-overlay-llm')?.checked && fig.tab === 'timeline') renderFigTimeline();
    } catch { /* optional */ }
    finally { state.llmHealthBusy = false; }
  }

  // ---- Page 1: Overview ---------------------------------------------------
  function renderOverviewStages() {
    const container = $('overview-stages');
    if (!container) return;
    const stages = arr(fig.data?.stages);
    if (!stages.length) {
      container.replaceChildren(node('span', '正在读取十三步里程碑…', 'subtle'));
      return;
    }
    const reachedCount = stages.filter(s => s.t != null).length;
    const sub = $('overview-progress-sub');
    if (sub) sub.textContent = '已完成 ' + reachedCount + ' / ' + stages.length + ' 步 · 点击任一步骤查看对应证据事件';
    container.replaceChildren();
    for (const st of stages) {
      const reached = st.t != null;
      const slot = node('button', null, 'stage-slot ' + (reached ? 'reached' : 'pending'));
      slot.type = 'button';
      slot.append(figItem(st.key, 22, st.label));
      const copy = node('div', null, 'stage-slot-copy');
      copy.append(node('strong', st.label), node('small', reached ? figPlusTime(st.t) + (st.agent ? ' · ' + st.agent : '') : '待到达'));
      slot.append(copy);
      slot.addEventListener('click', () => {
        if (st.evidence?.event_seq != null) showEventById(st.evidence.event_seq);
        else { fig.tab = 'progress'; location.hash = 'figures'; }
      });
      container.append(slot);
    }
  }

  function renderOverview() {
    const o = state.overview, counts = obj(o.counts), info = runInfo(), costs = obj(o.costs);
    const metrics = $('overview-metrics'); metrics.replaceChildren();
    const elapsed = o.active_wall_seconds ?? state.status.active_wall_seconds ?? state.report?.metrics?.wall_time_s;
    metric(metrics, '实验运行时长', duration(elapsed), '', '实际运行时间 · 停服时间单独记录', true);
    metric(metrics, '程序提交', number(counts.programs), '次', '以持久提交账本为准');
    const budget = obj(o.budget || state.status.budget);
    const hitRate = state.llmHealth?.cache_stats?.hit_rate;
    const costValText = num(costs.cost_usd) !== null ? money(costs.cost_usd) : (num(costs.known_cost_usd) !== null ? money(costs.known_cost_usd) + '*' : costDisplay(costs.cost_usd));
    const costFoot = (hitRate != null ? '缓存命中 ' + number(hitRate * 100, 1) + '% · ' : '')
      + (displayPricesActive() ? ('参考价估算 · ' + displayRateText()) : num(costs.cost_usd) !== null ? '玩家、Observer 与交接合计' : num(costs.known_cost_usd) !== null ? ('* 已知部分（' + number(costs.unknown_cost_calls) + ' 次未知）') : pricingMissing() ? '累计 ' + compactTokens(budget.input_tokens) + ' in / ' + compactTokens(budget.output_tokens) + ' out' : '总额未知');
    metric(metrics, displayPricesActive() ? '估算模型费用' : '已结算模型费用', costValText, '', costFoot);
    metric(metrics, '已记录事件', number(counts.events ?? state.status.event_count), '条', '全账本统计 · 列表按需分页');

    renderOverviewStages();

    const health = $('health-items'); health.replaceChildren();
    const observer = obj(o.observer), active = state.status.supervisor_active;
    healthRow(health, 'Supervisor', active === true ? '在线' : active === false ? '已退出' : '未知', '持久控制队列由 Supervisor 处理', active === true ? 'good' : 'neutral', 'resources');
    healthRow(health, '实验评估', evaluationTitle(o.evaluation), '确定性 Evaluator 的已记录结果', o.evaluation?.capability_success === true ? 'good' : 'neutral', 'evidence');
    healthRow(health, 'Observer', observer.degraded ? '已降级' : observer.outcome?.status ? label(observer.outcome.status) : counts.observer_reports > 0 ? number(counts.observer_reports) + ' 份审阅' : '尚无审阅', '独立审阅不替代成功判定', observer.degraded ? 'warning' : 'good', 'observer');
    const memS = state.memoryIndex?.sentinels;
    if (memS) {
      const memOk = memS.symlinks_ok === memS.symlinks_total && !memS.split_brain?.length && !memS.any_corrupt;
      healthRow(health, '记忆与链接', memS.symlinks_ok + '/' + memS.symlinks_total + ' 链接 · ' + (memS.split_brain?.length || 0) + ' 脑裂', memS.total_files + ' 个记忆文件 · 最大 ' + bytes(memS.max_file_bytes), memOk ? 'good' : 'warning', 'memory');
    } else {
      const gaps = Object.values(obj(o.evidence?.gaps)).reduce((total, value) => total + (num(value) || 0), 0);
      healthRow(health, '证据记录', gaps ? number(gaps) + ' 项缺口事件' : '完整性待核验', '没有缺口事件不等于证据完整', gaps ? 'warning' : 'neutral', 'evidence');
    }
    $('health-indicator').style.backgroundColor = ['infra_failed', 'model_failed'].includes(o.status) ? '#b46d5d' : '#74c85b';
    renderActors();

    const recent = $('recent-activity'); recent.replaceChildren();
    const recentList = arr(o.recent_activity).filter(ev => !['resource_sample', 'resource_guard_sample', 'pi_session_sample'].includes(ev.kind)).slice(0, 6);
    for (const event of recentList) {
      const item = node('div', null, 'activity-item'); item.tabIndex = 0; item.setAttribute('role', 'button');
      const content = node('div');
      content.append(node('div', eventName(event), 'activity-title'), node('div', (event.actor_id || '系统') + ' · ' + eventSummary(event), 'activity-description'));
      item.append(node('span', null, 'activity-bullet ' + (event.severity === 'error' ? 'bad' : event.severity === 'info' ? 'good' : '')), content, node('time', time(event.received_at), 'activity-time'));
      clickable(item, () => showEvent(event));
      recent.append(item);
    }
    if (!recent.children.length) empty(recent, '暂无动态', '产生事件后，最近动态会显示在这里。');

    const rtEpoch = info.runtime_epoch ?? state.status.runtime_epoch;
    facts($('run-metadata'), [
      ['运行名称', info.name || state.run], ['运行 ID', info.run_id],
      ['实验模式', label(info.profile)], ['开始记录', time(info.created_at, true)],
      ['世界 epoch', info.world_epoch ?? state.status.world_epoch],
      ['运行时 epoch', rtEpoch != null ? rtEpoch : (arr(info.players).length ? '各玩家独立' : '未知')],
      ['数据性质', info.diagnostic_only ? '合成／诊断数据' : info.diagnostic_only === false ? '真实环境运行' : '未知'],
      ['目标', info.goal || state.report?.task || '未提供目标']
    ]);
    drawResourceCharts();
  }

  function healthRow(container, title, value, description, style, targetView = null) {
    const row = node('div', null, 'health-row' + (targetView ? ' is-link' : ''));
    const copy = node('div', null, 'health-copy');
    copy.append(node('strong', title), node('small', description));
    row.append(node('span', style === 'good' ? '✓' : style === 'warning' ? '!' : '·', 'health-icon ' + style), copy, node('span', value, 'health-value ' + style));
    if (targetView) {
      row.tabIndex = 0; row.setAttribute('role', 'button');
      clickable(row, () => { location.hash = targetView; });
    }
    container.append(row);
  }

  function renderActors() {
    const table = $('actors-table'); table.replaceChildren();
    const players = arr(state.report?.paper_metrics?.full_session?.players), groups = arr(state.overview.costs?.groups);
    const hudPlayers = obj(state.liveHud?.players);
    const actors = arr(state.overview.actors).filter(actor => actor.actor_id && !['system', 'server', 'supervisor', 'server_collector'].includes(actor.actor_id));
    for (const actor of actors.slice(0, 16)) {
      const row = node('tr');
      const player = players.find(value => value.actor_id === actor.actor_id);
      const costGroups = groups.filter(value => value.actor_id === actor.actor_id);
      const hud = hudPlayers[actor.actor_id];
      const programCount = player ? Object.values(obj(player.execution_status_counts)).reduce((sum, count) => sum + (num(count) || 0), 0) : null;
      const cell = node('td');
      cell.append(actorCell(actor.actor_id));
      if (hud && hud.available) {
        const mini = node('div', null, 'player-mini-meta');
        if (num(hud.health) !== null) mini.append(node('span', '❤ ' + Math.round(hud.health) + '/20', 'player-mini-pill'));
        if (num(hud.food) !== null) mini.append(node('span', '🍖 ' + Math.round(hud.food), 'player-mini-pill'));
        if (hud.position && num(hud.position.x) !== null) {
          const posBtn = node('button', '⌖ ' + Math.round(hud.position.x) + ',' + Math.round(hud.position.y) + ',' + Math.round(hud.position.z), 'coord-chip');
          posBtn.type = 'button';
          posBtn.addEventListener('click', ev => { ev.stopPropagation(); jumpToWorld(hud.position.x, hud.position.y, hud.position.z, hud.dimension || 'overworld', actor.actor_id); });
          mini.append(posBtn);
        }
        cell.append(mini);
      }
      const statusCell = node('td');
      if (actor.actor_id === 'observer') statusCell.append(badge('审阅角色', 'neutral'));
      else if (hud?.dimension) statusCell.append(badge(hud.dimension, hud.dimension === 'overworld' ? 'good' : 'warning'));
      else statusCell.append(badge('已记录活动', 'neutral'));
      const deathStr = hud && num(hud.deaths) !== null ? ' / ' + number(hud.deaths) + ' 死' : '';
      const programText = actor.actor_id === 'observer' ? '—' : (number(programCount) + deathStr);
      const callsText = costGroups.length ? number(costGroups.reduce((sum, group) => sum + (num(group.calls) || 0), 0)) : '未知';
      row.append(cell, node('td', programText), node('td', callsText), statusCell);
      if (/^player/i.test(actor.actor_id)) {
        row.style.cursor = 'pointer';
        row.title = '点击切换至该玩家的实时视角';
        row.addEventListener('click', () => { state.liveFocus = actor.actor_id; state.liveLayout = 'focus13'; location.hash = 'live'; });
      }
      table.append(row);
    }
    if (!table.children.length) empty(table, '尚无参与者活动', '参与者首次产生事件后会出现在这里。', 4);
  }

  function eventName(event) { return EVENTS[event.kind] || event.kind || '事件'; }
  function inner(event) { const payload = obj(event.payload); return Object.keys(obj(payload.payload)).length ? payload.payload : payload; }
  function eventSummary(event) {
    const p = inner(event), outer = obj(event.payload);
    if (event.kind === 'context_compacted') {
      const reason = p.reason || outer.reason || 'compaction';
      return '上下文交接完成（' + reason + '）· 点击查看压缩摘要产物';
    }
    const text = p.message ?? p.reason ?? p.error?.message ?? p.error ?? p.claim ?? p.command ?? p.status ?? p.tool ?? outer.tool;
    if (typeof text === 'string') return short(text, 170);
    if (event.kind === 'observer_report') return number(arr(p.findings).length) + ' 条审阅结论';
    if (event.kind === 'model_usage') return label(p.purpose) + ' · 输入 ' + number(p.normalized_usage?.input_tokens ?? p.usage?.input_tokens) + ' / 缓存 ' + number(p.normalized_usage?.cached_input_tokens ?? p.usage?.cached_input_tokens) + ' / 输出 ' + number(p.normalized_usage?.output_tokens ?? p.usage?.output_tokens);
    if (p.execution_id || event.execution_id) return short(p.execution_id || event.execution_id, 64);
    if (p.job_id || p.job?.job_id) return short(p.job_id || p.job.job_id, 64);
    if (outer.preview) return '内容较长，打开详情分页读取';
    const names = Object.keys(p).filter(key => !['operator_only', 'schema_version'].includes(key)).slice(0, 4);
    return names.length ? names.join(' · ') : '查看原始记录与关联证据';
  }
  function clickable(element, action) {
    element.addEventListener('click', action);
    element.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); action(); } });
  }
  function formFilters(name) {
    const form = $(name === 'jobs' ? 'programs-filter' : name + '-filter');
    const entries = form ? Object.fromEntries(new FormData(form).entries()) : {};
    if (name === 'events' && state.eventPreset && state.eventPreset !== 'all') entries.preset = state.eventPreset;
    if (name === 'chat' && state.chatLabel) entries.label = state.chatLabel;
    return entries;
  }
  function itemKey(name, item) {
    if (name === 'chat') return item.event_seq + ':' + (item.item_index ?? 0) + ':' + (item.actor_id || '');
    if (name === 'programs') return item.actor_id + ':' + (item.execution_id || item.request_id);
    if (name === 'jobs') return item.actor_id + ':' + item.job_id;
    return String(item.event_seq);
  }

  async function loadPage(name, {reset = false, refresh = false} = {}) {
    const page = state.pages[name];
    if (reset) { page.revision++; if (name === 'events') { state.pendingEvents = []; updatePendingEventsBtn(); } }
    if (page.busy) { if (reset) page.queuedReset = true; return; }
    const revision = page.revision; page.queuedReset = false;
    page.busy = true; const generation = state.generation;
    const parameters = {...page.filters, limit: name === 'observer' ? 30 : 50};
    if (name === 'events') {
      parameters.recent = 1;
      if (refresh && page.items.length) {
        const allSeqs = [...page.items, ...state.pendingEvents].map(item => Number(item.event_seq) || 0);
        parameters.after = Math.max(...allSeqs);
      } else if (!reset && page.cursor !== null) parameters.before = page.cursor;
    } else if (!reset && !refresh && page.cursor !== null) parameters.cursor = page.cursor;
    const button = $(name === 'jobs' ? 'programs-more' : name + '-more'); if (button) button.disabled = true;
    try {
      const result = await api('/api/' + name, parameters);
      if (generation !== state.generation || revision !== page.revision) return;
      const incoming = arr(result.items || result.events);
      // Non-disruptive events polling buffer: if refreshing on #events and user scrolled down or drawer open, queue!
      if (name === 'events' && refresh && page.loaded && incoming.length) {
        const tableScroll = document.querySelector('#panel-events .table-scroll');
        const scrolled = (tableScroll && tableScroll.scrollTop > 36) || window.scrollY > 120 || !$('detail-drawer').hidden;
        if (scrolled) {
          const seen = new Set([...page.items, ...state.pendingEvents].map(it => itemKey('events', it)));
          for (const ev of incoming) if (!seen.has(itemKey('events', ev))) state.pendingEvents.push(ev);
          updatePendingEventsBtn();
          return;
        }
      }
      if (reset) page.items = [];
      const merged = new Map();
      for (const item of [...incoming, ...page.items]) if (!merged.has(itemKey(name, item))) merged.set(itemKey(name, item), item);
      page.items = [...merged.values()];
      page.items.sort((first, second) => {
        if (name === 'programs') return Number(second.cursor ?? second.last_event_seq ?? 0) - Number(first.cursor ?? first.last_event_seq ?? 0);
        const order = (second.event_seq ?? second.last_event_seq ?? 0) - (first.event_seq ?? first.last_event_seq ?? 0);
        return order || (name === 'chat' ? (second.item_index ?? 0) - (first.item_index ?? 0) : 0);
      });
      if (page.items.length > 1000) { page.items.length = 1000; toast('浏览器保留最近 1,000 条记录；请缩小筛选范围查看更早数据。'); }
      if (!refresh || !page.loaded) { page.cursor = result.next_cursor ?? null; page.hasMore = result.has_more ?? incoming.length === 50; }
      page.scope = obj(result.scope); page.completeness = obj(result.completeness);
      if (result.summary) page.summary = obj(result.summary);
      page.loaded = true;
      renderPage(name);
    } catch (error) { if (generation === state.generation && revision === page.revision) reportError(error); }
    finally {
      page.busy = false;
      if (generation === state.generation && button && (!['programs', 'jobs'].includes(name) || state.programTab === name)) {
        button.disabled = !page.hasMore || page.items.length >= 1000;
        button.hidden = !page.hasMore;
      }
      if (generation === state.generation && page.queuedReset) { page.queuedReset = false; loadPage(name, {reset: true}); }
    }
  }

  function updatePendingEventsBtn() {
    const btn = $('events-pending-btn');
    if (!btn) return;
    if (!state.pendingEvents.length) { btn.hidden = true; return; }
    btn.hidden = false;
    btn.textContent = '+' + state.pendingEvents.length + ' 条新事件 · 点击载入';
  }
  function flushPendingEvents() {
    if (!state.pendingEvents.length) return;
    const page = state.pages.events;
    const merged = new Map();
    for (const item of [...state.pendingEvents, ...page.items]) merged.set(itemKey('events', item), item);
    page.items = [...merged.values()].sort((a, b) => (b.event_seq ?? 0) - (a.event_seq ?? 0)).slice(0, 1000);
    state.pendingEvents = [];
    updatePendingEventsBtn();
    renderEvents();
    const sc = document.querySelector('#panel-events .table-scroll');
    if (sc) sc.scrollTop = 0;
  }

  function scopeLabel(page) {
    const parts = ['已加载 ' + number(page.items.length) + ' 条'];
    if (page.scope.ledger_through_event_seq != null) parts.push('账本截至 #' + page.scope.ledger_through_event_seq);
    if (page.completeness.history_complete === false) parts.push('历史范围受采集窗口限制');
    if (page.completeness.payload_previews) parts.push('长内容请打开详情');
    if (page.items.length >= 1000) parts.push('浏览器显示上限 1,000 条');
    return parts.join(' · ');
  }
  function renderPage(name) {
    if (name === 'events') renderEvents();
    else if (name === 'programs' || name === 'jobs') { if (state.programTab === name) renderPrograms(); }
    else if (name === 'chat') renderChat();
    else if (name === 'observer') renderObserver();
  }

  // ---- Page 2: Events -----------------------------------------------------
  function renderEvents() {
    const page = state.pages.events, table = $('events-table'); table.replaceChildren();
    const presetLabel = { signal: '关键事件', compaction: '压缩·思考', reset: '重置·告警', all: '全部原始' }[state.eventPreset] || '事件记录';
    $('events-count').textContent = presetLabel + ' · ' + number(page.items.length) + ' 条已加载';
    $('events-scope').textContent = scopeLabel(page);
    for (const event of page.items) {
      const sevClass = event.severity === 'error' ? 'sev-error'
        : event.kind === 'context_compacted' ? 'sev-compaction'
        : (event.severity === 'warning' || ['runtime_reset', 'soft_reset', 'observer_degraded'].includes(event.kind)) ? 'sev-warning'
        : (['execution_succeeded', 'first_success_verified', 'server_advancement'].includes(event.kind) ? 'sev-good' : '');
      const row = node('tr', null, sevClass);
      row.tabIndex = 0; row.setAttribute('aria-label', '#' + event.event_seq + ' ' + eventName(event));
      const clock = node('td'); clock.append(node('span', '#' + event.event_seq, 'seq-label'), node('time', time(event.received_at), 'time-label'));
      const actor = node('td'); actor.append(actorCell(event.actor_id));
      const kind = node('td'); kind.append(node('strong', eventName(event), 'event-kind'), node('small', event.kind, 'event-subtitle'));
      const summary = node('td');
      const prev = node('span', null, 'cell-preview');
      appendWithCoords(prev, eventSummary(event));
      summary.append(prev);
      const source = node('td');
      const srcStyle = event.kind === 'context_compacted' ? 'compaction' : event.source === 'agent_claim' ? 'warning' : 'neutral';
      source.append(badge(label(event.source), srcStyle));
      row.append(clock, actor, kind, summary, source, node('td', '↗', 'row-arrow'));
      clickable(row, () => showEvent(event));
      table.append(row);
    }
    if (!table.children.length) empty(table, '没有匹配的事件', '请切换顶部预设或调整参与者、类别、级别与搜索条件（支持 #序号 直达）。', 6);
  }

  // ---- Page 3: Programs & Jobs --------------------------------------------
  function renderPrograms() {
    const jobs = state.programTab === 'jobs', page = state.pages[state.programTab];
    const head = node('tr');
    for (const text of jobs ? ['任务 / 创建程序', '参与者', '最近记录状态', '开始时间', '期限', ''] : ['程序摘要 / 执行 ID', '参与者', '状态 / 故障标签', '提交时间', '执行耗时', '']) {
      const th = node('th', text); th.scope = 'col'; head.append(th);
    }
    $('programs-head').replaceChildren(head); $('programs-table').replaceChildren();
    $('programs-caption').textContent = jobs ? '受监管后台任务 · 最近已记录状态' : '前台程序 · 持久提交账本';
    $('programs-scope').textContent = scopeLabel(page) + (jobs ? ' · 记录为运行中不保证当前仍存活' : '');
    $('program-count').textContent = state.overview.counts?.programs != null ? number(state.overview.counts.programs) : '';
    $('job-count').textContent = state.pages.jobs.loaded ? state.pages.jobs.items.length + (state.pages.jobs.hasMore ? '+' : '') : '';
    const nowMs = Date.now();
    for (const item of page.items) {
      const row = node('tr'); row.tabIndex = 0;
      const identifier = jobs ? item.job_id : item.execution_id || item.request_id;
      const idCell = node('td');
      idCell.append(node('strong', short(identifier, 28), 'cell-id'));
      if (!jobs && item.summary) idCell.append(node('span', item.summary, 'prog-summary'));
      else idCell.append(node('small', short(jobs ? item.execution_id : item.request_id, 34), 'event-subtitle'));
      if (!jobs && item.error_preview) idCell.append(node('span', '⚠ ' + item.error_preview, 'prog-error-line'));
      idCell.title = (identifier || '') + (item.summary ? '\n' + item.summary : '');
      const actor = node('td'); actor.append(actorCell(item.actor_id));
      const statusCell = node('td');
      statusCell.append(badge(label(item.status), tone(item.status)));
      if (!jobs && arr(item.fault_tags).length) {
        const tagBox = node('div', null, 'fault-tags');
        for (const ft of item.fault_tags.slice(0, 4)) {
          tagBox.append(node('span', ft, 'fault-tag' + (ft.includes('Timeout') ? ' warn' : '')));
        }
        statusCell.append(tagBox);
      }
      let durText;
      if (jobs) durText = duration(num(item.ttl_ms) === null ? null : item.ttl_ms / 1000);
      else if (num(item.duration_ms) !== null) durText = duration(item.duration_ms / 1000);
      else if (item.status === 'running' && (item.started_at || item.submitted_at)) {
        const elapsedS = Math.max(0, (nowMs - new Date(item.started_at || item.submitted_at).getTime()) / 1000);
        durText = Number.isFinite(elapsedS) ? '运行中 ' + duration(elapsedS) : '运行中';
      } else durText = '未知';
      row.append(idCell, actor, statusCell, node('td', time(jobs ? item.started_at : item.submitted_at || item.accepted_at, true), 'time-label'), node('td', durText), node('td', '↗', 'row-arrow'));
      row.setAttribute('aria-label', label(item.status) + ' ' + identifier);
      clickable(row, () => jobs ? showJob(item) : showProgram(item));
      $('programs-table').append(row);
    }
    if (!$('programs-table').children.length) empty($('programs-table'), jobs ? '暂无匹配的后台任务' : '暂无匹配的程序', jobs ? '只有 Agent 显式登记的任务会在前台程序结束后继续运行。' : '程序提交后会显示源码摘要、故障标签、状态和原始回执。', 6);
    $('programs-more').hidden = !page.hasMore; $('programs-more').disabled = page.busy || !page.hasMore;
  }

  // ---- Page 4: Collab Chat ------------------------------------------------
  function renderChat() {
    const page = state.pages.chat, feed = $('chat-feed'); feed.replaceChildren();
    $('chat-scope').textContent = scopeLabel(page);
    const sum = obj(page.summary);
    const uniqueCnt = num(sum.unique_count) ?? page.items.length;
    $('chat-unique-badge').textContent = number(uniqueCnt) + ' 条消息';
    $('chat-caption').textContent = page.completeness.history_complete === false ? '有界近期窗口 · 服务端证据优先并自动合并重复投递' : '逐条标明服务端核验或客户端投递';

    const labelWrap = $('chat-active-label-wrap');
    if (state.chatLabel) {
      labelWrap.hidden = false;
      $('chat-active-label-text').textContent = label(state.chatLabel);
    } else labelWrap.hidden = true;

    const queryText = String(page.filters?.q || '').trim();
    const list = state.chatOrder === 'asc' ? [...page.items].reverse() : page.items;
    for (const item of list) {
      const message = node('article', null, 'chat-message'), content = node('div', null, 'chat-content');
      const meta = node('div', null, 'chat-meta');
      const nameEl = node('strong', item.actor_id || '未知发言者', 'actor-label');
      nameEl.style.color = actorColor(item.actor_id, true);
      meta.append(nameEl, node('time', time(item.source_time || item.received_at, true)));
      const verified = ['server_normalized', 'server_event'].includes(item.verification);
      meta.append(badge(verified ? '服务端核验' : '客户端观察', verified ? 'good' : 'neutral'));
      for (const tg of arr(item.labels || item.classification?.labels).slice(0, 4)) {
        meta.append(node('span', label(tg), 'tag'));
      }
      const msgP = node('p', null, 'chat-text');
      appendWithCoords(msgP, item.message || '消息内容未知', { highlight: queryText });
      content.append(meta, msgP);
      const footer = node('div', null, 'chat-footer');
      footer.append(node('span', '世界 epoch ' + (item.world_epoch ?? '未知')));
      if (item.duplicate_deliveries) {
        const mergedList = arr(item.merged_deliveries);
        if (mergedList.length) {
          const det = node('details', null, 'chat-dup-details');
          det.append(node('summary', '已合并 ' + item.duplicate_deliveries + ' 次投递'));
          const box = node('div', null, 'chat-dup-list');
          box.textContent = mergedList.map(m => (m.actor_id || '?') + ' #' + m.event_seq + (m.self_echo ? ' (self-echo!)' : '')).join(' · ');
          det.append(box);
          footer.append(det);
        } else footer.append(node('span', '合并 ' + item.duplicate_deliveries + ' 次重复投递'));
      }
      const detail = node('button', '事件 #' + item.event_seq + ' ↗', 'text-button');
      detail.type = 'button';
      detail.addEventListener('click', () => showEventById(item.event_seq));
      footer.append(detail);
      content.append(footer);
      message.append(actorAvatar(item.actor_id), content);
      feed.append(message);
    }
    if (!feed.children.length) empty(feed, '暂无匹配消息', '调整发言者、搜索词或标签筛选条件即可恢复查看。');

    // Hygiene summary in sidebar
    const hyg = $('chat-hygiene');
    if (hyg) {
      hyg.replaceChildren();
      const dupTotal = num(sum.duplicate_deliveries) ?? 0;
      const r1 = node('div', null, 'hygiene-row'); r1.append(node('span', '当前唯一消息'), node('strong', number(uniqueCnt) + ' 条'));
      const r2 = node('div', null, 'hygiene-row'); r2.append(node('span', '合并重复投递'), node('strong', number(dupTotal) + ' 次'));
      hyg.append(r1, r2);
      const byActor = Object.entries(obj(sum.by_actor)).sort((a, b) => b[1] - a[1]);
      const maxA = Math.max(1, ...byActor.map(([, c]) => c));
      for (const [act, cnt] of byActor.slice(0, 6)) {
        const ar = node('div', null, 'hygiene-actor-row');
        const bar = node('div', null, 'hygiene-bar');
        const fill = node('i'); fill.style.width = Math.round(cnt / maxA * 100) + '%'; fill.style.background = actorColor(act, false);
        bar.append(fill);
        ar.append(node('span', act), bar, node('span', number(cnt)));
        hyg.append(ar);
      }
    }

    // Clickable tag filter buttons with counts
    const byLabel = obj(sum.by_label);
    const labelsEl = $('chat-labels'); labelsEl.replaceChildren();
    for (const [key, zh] of CHAT_LABEL_DEFS) {
      const btn = node('button', null, 'tag-btn' + (state.chatLabel === key ? ' active' : ''));
      btn.type = 'button';
      btn.setAttribute('aria-pressed', String(state.chatLabel === key));
      btn.append(node('span', zh));
      if (num(byLabel[key]) !== null) btn.append(node('small', number(byLabel[key])));
      btn.addEventListener('click', () => {
        state.chatLabel = state.chatLabel === key ? '' : key;
        state.pages.chat.filters = formFilters('chat');
        loadPage('chat', {reset: true});
      });
      labelsEl.append(btn);
    }
  }

  // ---- Page 5: Memory Filesystem Explorer (NEW!) --------------------------
  function memFileKey(scope, actor, path) { return scope + ':' + (actor || '') + ':' + path; }

  async function loadMemory({ silent = false } = {}) {
    if (state.memoryBusy) return;
    const gen = state.generation;
    state.memoryBusy = true;
    try {
      const data = await api('/api/memory', { q: state.memoryQuery || undefined });
      if (gen !== state.generation) return;
      // Record byte deltas compared to previous poll
      const allFiles = [
        ...arr(data.groups?.team),
        ...Object.values(obj(data.groups?.players)).flat(),
        ...arr(data.groups?.observer)
      ];
      for (const f of allFiles) {
        const k = memFileKey(f.scope, f.actor, f.path);
        const prev = state.memoryPrevMeta[k];
        if (prev && prev.sha256 && f.sha256 && prev.sha256 !== f.sha256) {
          f._deltaBytes = (f.bytes || 0) - (prev.bytes || 0);
          f._justUpdatedAt = Date.now();
        } else if (prev && prev._justUpdatedAt && Date.now() - prev._justUpdatedAt < 30000) {
          f._deltaBytes = prev._deltaBytes;
          f._justUpdatedAt = prev._justUpdatedAt;
        }
        state.memoryPrevMeta[k] = { bytes: f.bytes, sha256: f.sha256, _deltaBytes: f._deltaBytes, _justUpdatedAt: f._justUpdatedAt };
      }
      state.memoryIndex = data;
      state.memoryAt = Date.now();
      if ($('nav-memory-count')) $('nav-memory-count').textContent = number(data.sentinels?.total_files);
      if (state.view === 'memory') {
        renderMemoryIndex();
        if (!state.memorySelected && allFiles.length) {
          const first = arr(data.groups?.team)[0] || allFiles[0];
          openMemoryFile(first.scope, first.actor, first.path, { preserveScroll: false });
        } else if (state.memorySelected) {
          // Silently refresh currently open file if hash changed
          const selKey = memFileKey(state.memorySelected.scope, state.memorySelected.actor, state.memorySelected.path);
          const match = allFiles.find(f => memFileKey(f.scope, f.actor, f.path) === selKey);
          if (match && state.memoryFile && match.sha256 !== state.memoryFile.sha256) {
            openMemoryFile(match.scope, match.actor, match.path, { preserveScroll: true });
          }
        }
      }
      if (state.view === 'overview') renderOverview();
      if (state.view === 'evidence') renderEvaluation();
    } catch (error) {
      if (!silent && gen === state.generation) reportError(error);
    } finally {
      state.memoryBusy = false;
    }
  }

  function renderMemoryIndex() {
    const data = state.memoryIndex;
    if (!data) return;
    const s = obj(data.sentinels);
    const sent = $('memory-sentinels'); sent.replaceChildren();
    const symOk = s.symlinks_ok === s.symlinks_total;
    metric(sent, '符号链接完整性', (s.symlinks_ok ?? 0) + '/' + (s.symlinks_total ?? 15), '', symOk ? '全部指向共享 /memory/team 与私有目录' : '发现失效链接：' + arr(s.broken).slice(0, 2).join(', '), symOk);
    const sbCnt = arr(s.split_brain).length;
    metric(sent, '脑裂与损坏检测', sbCnt + (s.any_corrupt ? ' · 乱码' : ''), '项异常', sbCnt === 0 && !s.any_corrupt ? '零重复孤岛文件 · 全部 UTF-8 完好' : '检测到脑裂或 NUL 异常，请核查');
    const piPct = s.pi_limit_bytes ? Math.round((s.max_file_bytes || 0) / s.pi_limit_bytes * 100) : 0;
    metric(sent, '最大文件 / Pi 50KB', bytes(s.max_file_bytes), piPct + '%', piPct >= 80 ? '接近 Pi 50KB 截断线，建议关注压缩' : '远低于 Pi 50KB 读取上限（安全）');
    metric(sent, 'Observer 滚动笔记', s.observer_single_file_ok ? '单文件正常' : number(s.observer_file_count) + ' 个文件', '', s.observer_cursor_seq != null ? '游标推进至事件 #' + s.observer_cursor_seq : '尚未读取游标标记');

    if ($('mem-total-badge')) $('mem-total-badge').textContent = number(s.total_files) + ' 文件 · ' + bytes(s.total_bytes);
    if ($('mem-sync-status')) $('mem-sync-status').textContent = '同步于 ' + time(state.memoryAt) + ' · 每 5 秒只读刷新';

    const tree = $('memory-tree'); tree.replaceChildren();
    const addGroup = (title, files) => {
      const grp = node('div', null, 'mem-group');
      const head = node('div', null, 'mem-group-head');
      head.append(node('span', title), node('span', number(files.length)));
      grp.append(head);
      if (!files.length) {
        grp.append(node('p', '暂无文件', 'data-hint'));
        tree.append(grp);
        return;
      }
      for (const f of files) {
        const isSel = state.memorySelected && state.memorySelected.scope === f.scope && state.memorySelected.actor === f.actor && state.memorySelected.path === f.path;
        const btn = node('button', null, 'mem-file-btn' + (isSel ? ' active' : ''));
        btn.type = 'button';
        const top = node('div', null, 'mem-file-top');
        top.append(node('span', f.path, 'mem-file-name'));
        const rightBadges = node('span');
        if (f._justUpdatedAt) {
          const sign = (f._deltaBytes || 0) >= 0 ? '+' : '';
          rightBadges.append(node('span', '刚更新 ' + sign + (f._deltaBytes || 0) + 'B', 'mem-delta-badge'));
        }
        if (f.match_count > 0) rightBadges.append(node('span', f.match_count + ' 处匹配', 'mem-match-badge'));
        top.append(rightBadges);
        const meta = node('div', null, 'mem-file-meta');
        meta.append(node('span', bytes(f.bytes)), node('span', number(f.lines) + ' 行'), node('span', time(f.mtime_ms)));
        if (f.coord_count > 0) meta.append(node('span', '⌖ ' + f.coord_count));
        const bar = node('div', null, 'mem-pi-mini');
        const fill = node('i');
        const ratio = Math.min(100, Math.round((f.pi_ratio || 0) * 100));
        fill.style.width = Math.max(2, ratio) + '%';
        if (ratio >= 80) fill.className = 'bad'; else if (ratio >= 50) fill.className = 'warn';
        bar.append(fill);
        btn.append(top, meta, bar);
        btn.addEventListener('click', () => openMemoryFile(f.scope, f.actor, f.path, { preserveScroll: false }));
        grp.append(btn);
      }
      tree.append(grp);
    };

    addGroup('团队共享 · memory/team/', arr(data.groups?.team));
    for (const [actor, files] of Object.entries(obj(data.groups?.players)).sort()) {
      addGroup(actor + ' 私有笔记', arr(files));
    }
    addGroup('Observer 滚动笔记', arr(data.groups?.observer));
  }

  async function openMemoryFile(scope, actor, relPath, { preserveScroll = false } = {}) {
    const gen = state.generation;
    const key = memFileKey(scope, actor, relPath);
    const reader = $('mem-reader');
    const prevScroll = preserveScroll && reader ? reader.scrollTop : 0;
    state.memorySelected = { scope, actor, path: relPath };
    if (!preserveScroll) state.memoryDiffMode = false;
    renderMemoryIndex();
    try {
      const prevContent = state.memoryFile && memFileKey(state.memoryFile.scope, state.memoryFile.actor, state.memoryFile.path) === key
        ? state.memoryFile.content : state.memoryPrevContent[key];
      const file = await api('/api/memory/file', { scope, actor, path: relPath });
      if (gen !== state.generation) return;
      if (prevContent != null && prevContent !== file.content) state.memoryPrevContent[key] = prevContent;
      else if (state.memoryPrevContent[key] == null) state.memoryPrevContent[key] = file.content;
      state.memoryFile = file;
      renderMemoryReader(prevScroll);
    } catch (error) {
      if (gen === state.generation) reportError(error);
    }
  }

  function computeLineDiff(beforeText, afterText) {
    const a = String(beforeText || '').split('\n');
    const b = String(afterText || '').split('\n');
    const setA = new Set(a), setB = new Set(b);
    const out = [];
    let i = 0, j = 0;
    while (i < a.length || j < b.length) {
      if (i < a.length && j < b.length && a[i] === b[j]) { out.push(['ctx', a[i]]); i++; j++; }
      else if (i < a.length && !setB.has(a[i])) { out.push(['del', a[i]]); i++; }
      else if (j < b.length && !setA.has(b[j])) { out.push(['add', b[j]]); j++; }
      else {
        if (i < a.length) { out.push(['del', a[i]]); i++; }
        if (j < b.length) { out.push(['add', b[j]]); j++; }
      }
    }
    return out;
  }

  function renderMemoryReader(restoreScroll = 0) {
    const f = state.memoryFile;
    if (!f) return;
    $('mem-file-title').textContent = f.display_path || f.path;
    $('mem-file-meta').textContent = bytes(f.bytes) + ' · ' + number(f.lines) + ' 行 · 更新于 ' + time(f.mtime_ms, true) + (f.truncated ? ' · 已按 256 KiB 只读截断' : '');
    const key = memFileKey(f.scope, f.actor, f.path);
    const hasDiff = state.memoryPrevContent[key] != null && state.memoryPrevContent[key] !== f.content;
    const diffBtn = $('mem-diff-btn');
    diffBtn.disabled = !hasDiff;
    diffBtn.setAttribute('aria-pressed', String(state.memoryDiffMode));
    diffBtn.textContent = state.memoryDiffMode ? '返回原文阅读' : (hasDiff ? '查看最近变动' : '暂无变动可对比');
    $('mem-copy-btn').disabled = false;

    const piWrap = $('mem-pi-bar-wrap'); piWrap.hidden = false;
    const pct = Math.min(100, Math.round((f.pi_ratio || 0) * 100));
    $('mem-pi-label').textContent = 'Pi 50KB 水位 ' + pct + '%';
    const fill = $('mem-pi-fill');
    fill.style.width = Math.max(2, pct) + '%';
    fill.className = 'progress-fill' + (pct >= 80 ? ' bad' : pct >= 50 ? ' warning' : '');
    $('mem-sha-label').textContent = 'sha256:' + String(f.sha256 || '').slice(0, 10);

    const coordsBox = $('mem-coords');
    const coords = arr(f.coords);
    if (coords.length) {
      coordsBox.hidden = false;
      coordsBox.replaceChildren(node('span', '文中提取坐标（点击定位 3D 地图）：'));
      for (const c of coords.slice(0, 16)) {
        const chip = node('button', '⌖ ' + Math.round(c.x) + ',' + Math.round(c.y) + ',' + Math.round(c.z), 'coord-chip');
        chip.type = 'button';
        chip.addEventListener('click', () => jumpToWorld(c.x, c.y, c.z, 'overworld', f.path));
        coordsBox.append(chip);
      }
    } else coordsBox.hidden = true;

    const reader = $('mem-reader'); reader.replaceChildren();
    if (state.memoryDiffMode && hasDiff) {
      const diffRows = computeLineDiff(state.memoryPrevContent[key], f.content);
      for (const [kind, line] of diffRows) {
        const prefix = kind === 'add' ? '+ ' : kind === 'del' ? '- ' : '  ';
        reader.append(node('div', prefix + line, 'mem-diff-line mem-diff-' + kind));
      }
    } else {
      const lines = String(f.content || '').split('\n');
      let inCode = false, codeBuf = [];
      const flushCode = () => {
        if (!codeBuf.length) return;
        reader.append(node('pre', codeBuf.join('\n'), 'mem-md-code'));
        codeBuf = [];
      };
      for (const rawLine of lines) {
        if (rawLine.trim().startsWith('```')) {
          if (inCode) { flushCode(); inCode = false; } else inCode = true;
          continue;
        }
        if (inCode) { codeBuf.push(rawLine); continue; }
        if (rawLine.startsWith('### ')) { const h = node('h4', null, 'mem-md-h3'); appendWithCoords(h, rawLine.slice(4), { highlight: state.memoryQuery, markdown: true }); reader.append(h); }
        else if (rawLine.startsWith('## ')) { const h = node('h3', null, 'mem-md-h2'); appendWithCoords(h, rawLine.slice(3), { highlight: state.memoryQuery, markdown: true }); reader.append(h); }
        else if (rawLine.startsWith('# ')) { const h = node('h2', null, 'mem-md-h1'); appendWithCoords(h, rawLine.slice(2), { highlight: state.memoryQuery, markdown: true }); reader.append(h); }
        else if (/^\s*[-*]\s+/.test(rawLine)) { const li = node('div', null, 'mem-md-li'); appendWithCoords(li, rawLine.replace(/^\s*[-*]\s+/, ''), { highlight: state.memoryQuery, markdown: true }); reader.append(li); }
        else { const p = node('div', null, 'mem-md-line'); appendWithCoords(p, rawLine || ' ', { highlight: state.memoryQuery, markdown: true }); reader.append(p); }
      }
      flushCode();
    }
    if (restoreScroll > 0) reader.scrollTop = restoreScroll;
  }

  // ---- Page 6: Evidence & Evaluation --------------------------------------
  function evaluationTitle(evaluation) {
    if (!evaluation) return '尚无已记录评估';
    if (evaluation.diagnostic_only || evaluation.status === 'diagnostic_pass') return '诊断结果';
    if (evaluation.capability_success === true) return '任务成功已核验';
    return label(evaluation.status || 'unknown');
  }
  function runIsActive() {
    return state.overview.status === 'running' || state.status.supervisor_active === true || state.overview.completeness?.report_stale === true;
  }
  async function loadReport({refreshLive = false} = {}) {
    if (state.reportState === 'loading') return;
    if (!refreshLive && ['loaded', 'too_large'].includes(state.reportState)) return;
    state.reportState = 'loading'; const generation = state.generation;
    const preferLive = runIsActive();
    try {
      if (preferLive) {
        state.liveReportAt = Date.now();
        const live = await api('/api/live-report', { run: state.run });
        if (generation !== state.generation) return;
        if (live && live.available && live.report) {
          state.report = obj(live.report); state.reportState = 'loaded'; state.reportSource = 'live';
          renderEvaluation(); renderActors(); renderResources(); return;
        }
      }
      let offset = 0, text = '', result;
      do {
        result = await api('/api/report', {format: 'json', offset, limit: 64000});
        if (generation !== state.generation) return;
        if (result.available === false) {
          state.liveReportAt = Date.now();
          const live = await api('/api/live-report', { run: state.run });
          if (generation !== state.generation) return;
          if (live && live.available && live.report) {
            state.report = obj(live.report); state.reportState = 'loaded'; state.reportSource = 'live';
            renderEvaluation(); renderActors(); renderResources(); return;
          }
          state.reportState = 'unavailable'; state.reportSource = 'none'; renderEvaluation(); return;
        }
        text += result.content || '';
        if (text.length > 512000) { state.reportState = 'too_large'; renderEvaluation(); return; }
        offset = result.next_offset;
      } while (offset !== null && offset !== undefined);
      state.report = obj(JSON.parse(text)); state.reportState = 'loaded'; state.reportSource = 'saved';
      renderEvaluation(); renderActors(); renderResources();
    } catch (error) {
      if (generation === state.generation) {
        if (state.reportState === 'loading') state.reportState = state.report ? 'loaded' : 'unavailable';
        renderEvaluation(); reportError(error);
      }
    }
  }
  function measurement() { return state.report?.paper_metrics?.[state.measurementWindow] || null; }

  function renderEvaluation() {
    const evaluation = state.overview.evaluation || state.report?.evaluation || state.status.evaluation;
    const summary = $('evaluation-summary'); summary.replaceChildren();
    const verified = evaluation?.capability_success === true && !runInfo().diagnostic_only && !evaluation.diagnostic_only;
    const icon = node('div', verified ? '✓' : evaluation?.status === 'diagnostic_pass' || runInfo().diagnostic_only ? '◇' : '—', 'evaluation-icon');
    const copy = node('div'); copy.append(node('h2', evaluationTitle(evaluation)));
    const description = verified ? '已由确定性评估器基于服务端证据核验。首次成功时间为首次已核验快照的观测时间，是达到目标时间的上界。'
      : runInfo().diagnostic_only ? '本次使用合成运行时或诊断模型。诊断通过用于验证框架行为，不证明真实 Minecraft 任务能力。'
      : '任务结果只读取已持久化评估。Agent 或 Observer 的成功声明不能单独建立成功。';
    copy.append(node('p', description));
    summary.append(icon, copy, badge(verified ? '已核验' : '保留未知', verified ? 'good' : 'neutral'));

    const criteria = $('evaluation-criteria'); criteria.replaceChildren();
    for (const criterion of arr(evaluation?.criteria)) {
      const row = node('div', null, 'criterion-row'), text = node('div');
      text.append(node('strong', criterion.name || '未命名标准'), node('p', '观测增量 ' + number(criterion.observed_delta) + ' / 要求增量 ' + number(criterion.required_delta) + ' · 方法 ' + (criterion.method || '未知')));
      row.append(text, badge(criterion.passed === true ? '已满足' : criterion.passed === false ? '尚未满足' : '未知', criterion.passed === true ? 'good' : 'neutral'));
      criteria.append(row);
    }
    if (evaluation?.reason) criteria.append(node('p', evaluation.reason, 'criteria-note'));
    for (const warning of arr(evaluation?.warnings).slice(0, 10)) criteria.append(node('p', typeof warning === 'string' ? warning : jsonText(warning), 'criteria-note'));
    if (arr(evaluation?.evidence_refs).length) { const refs = node('div', null, 'criterion-references'); arr(evaluation.evidence_refs).slice(0, 20).forEach(ref => refs.append(referenceButton(ref))); criteria.append(refs); }
    if (!criteria.children.length) empty(criteria, '尚无可显示的规则或证据', '诊断任务与未完成评估不会生成虚构的游戏进度。');

    // Disable pre_first_success button if no verified first success yet
    const hasPre = Boolean(state.report?.paper_metrics?.pre_first_success);
    const preBtn = document.querySelector('[data-window="pre_first_success"]');
    if (preBtn) {
      preBtn.disabled = !hasPre;
      preBtn.title = hasPre ? '切换至首次成功前统计窗口' : '尚未达成已核验的首次成功，暂不可用';
      if (!hasPre && state.measurementWindow === 'pre_first_success') {
        state.measurementWindow = 'full_session';
        document.querySelectorAll('[data-window]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.window === 'full_session')));
      }
    }

    const win = measurement(), full = state.report?.paper_metrics?.full_session;
    $('window-note').textContent = state.reportState === 'loaded' ? (state.reportSource === 'live' ? '统计来自当前运行账本的实时只读快照（未修改原始记录）。' : '统计来自已保存报告，非每次页面刷新重新评估。') : state.reportState === 'loading' ? '正在读取统计报告…' : state.reportState === 'too_large' ? '报告超过页面解析上限，可打开原始报告分页查看。' : '尚无可用的已保存报告；不会自动生成或补齐统计。';

    const metrics = $('evidence-metrics'); metrics.replaceChildren();
    let stages = arr(state.report?.paper_metrics?.stage_timeline);
    if (state.measurementWindow === 'pre_first_success') stages = win ? stages.filter(stage => num(stage.source_time) === null || win.end_time != null && stage.source_time <= win.end_time) : [];
    const stageOmitted = state.report?.paper_metrics?.stage_timeline_omitted;
    const serverComplete = win?.server_evidence_complete ?? win?.complete;
    const observedDeaths = num(win?.authoritative_server_counts?.death);
    metric(metrics, '统计窗口时长', duration(win?.duration_s), '', '从首个可信程序开始计时');
    metric(metrics, '服务端死亡记录', serverComplete === true && win?.authoritative_server_counts ? number(win.authoritative_server_counts.death ?? 0) : (observedDeaths !== null ? number(observedDeaths) : '未知'), serverComplete === true ? '次' : (observedDeaths !== null ? '次*' : ''), serverComplete === true ? '证据缺失时不按零计算' : (observedDeaths !== null ? '* 已从服务端日志观测到；因存在日志缺口不宣称完整' : '证据缺失时不按零计算'));
    const reached13 = arr(fig.data?.stages).filter(s => s.t != null).length;
    metric(metrics, '十三步里程碑', fig.data ? reached13 + ' / 13' : (state.report && win ? number(stages.length) : '未知'), '', stageOmitted ? '全量阶段另有 ' + number(stageOmitted) + ' 项省略' : '仅展示有直接服务端证据的步骤');

    // 3-tab stage timeline: milestones (13-step) / advancements / all
    const timeline = $('stage-timeline'); timeline.replaceChildren();
    if (state.stageTab === 'milestones' && fig.data?.stages?.length) {
      for (const st of arr(fig.data.stages)) {
        const item = node('div', null, 'stage-item');
        item.tabIndex = 0; item.setAttribute('role', 'button');
        const reached = st.t != null;
        item.append(node('strong', st.label + (reached ? '' : '（未到达）')), node('p', reached ? (st.agent || '未知') + ' · ' + figPlusTime(st.t) + ' · ' + (FIG_PRECISION[st.precision] || st.source || '') : '等待服务端证据'));
        if (st.evidence?.event_seq != null) clickable(item, () => showEventById(st.evidence.event_seq));
        else item.style.opacity = '.55';
        timeline.append(item);
      }
    } else if (state.stageTab === 'advancements' && fig.data?.advancements?.length) {
      for (const adv of [...arr(fig.data.advancements)].reverse()) {
        const item = node('div', null, 'stage-item');
        item.tabIndex = 0; item.setAttribute('role', 'button');
        item.append(node('strong', adv.title || '成就'), node('p', (adv.agent || '未知') + ' · ' + figPlusTime(adv.t) + (adv.evidence?.event_seq ? ' · 事件 #' + adv.evidence.event_seq : '')));
        if (adv.evidence?.event_seq != null) clickable(item, () => showEventById(adv.evidence.event_seq));
        timeline.append(item);
      }
    } else {
      const visibleStages = Math.min(stages.length, Math.max(20, state.stageLimit));
      for (const stage of stages.slice(0, visibleStages)) {
        const item = node('div', null, 'stage-item'); item.tabIndex = 0; item.setAttribute('role', 'button');
        item.append(node('strong', stage.stage || '未知阶段'), node('p', (stage.actor_id || '未知参与者') + ' · ' + time(stage.source_time, true) + ' · 事件 #' + stage.event_seq));
        clickable(item, () => showEventById(stage.event_seq)); timeline.append(item);
      }
      if (stages.length > visibleStages) {
        const more = node('button', '展开更多阶段（剩余 ' + number(stages.length - visibleStages) + ' 项）', 'button button-secondary');
        more.type = 'button';
        more.addEventListener('click', () => { state.stageLimit = Math.min(stages.length, visibleStages + 40); renderEvaluation(); });
        timeline.append(more);
      }
    }
    if (!timeline.children.length) empty(timeline, '暂无可核验阶段', '没有直接证据的阶段保持未知，不使用模型叙述补齐。');

    const integrity = $('evidence-integrity'); integrity.replaceChildren();
    integrityRow(integrity, '服务端日志覆盖', serverComplete === true ? '完整' : serverComplete === false ? '存在缺口' : '未知', '按已登记原始字节核验，不以事件名替代完整性。', serverComplete === true ? 'good' : 'warning');
    integrityRow(integrity, '统计窗口', state.measurementWindow === 'full_session' ? '完整会话' : '首次成功前', state.measurementWindow === 'pre_first_success' && !win ? '尚无已核验首次成功，窗口保持未知。' : '首次成功后继续运行时，两个窗口分别统计。', win ? 'neutral' : 'warning');
    if (state.memoryIndex?.sentinels) {
      const ms = state.memoryIndex.sentinels;
      const ok = ms.symlinks_ok === ms.symlinks_total && !arr(ms.split_brain).length;
      integrityRow(integrity, '记忆文件系统链接', ms.symlinks_ok + '/' + ms.symlinks_total + (arr(ms.split_brain).length ? ' · 脑裂!' : ' · 零脑裂'), '工作区与容器家目录全部指向共享团队记忆。', ok ? 'good' : 'bad');
    }
    const incomplete = obj(win?.incomplete || full?.incomplete || state.overview.evidence?.gaps);
    for (const [name, count] of Object.entries(incomplete).slice(0, 10)) integrityRow(integrity, short(name, 90), number(count), '原始记录中的完整性标记', 'warning');
    if (!win && !Object.keys(incomplete).length) integrityRow(integrity, '报告状态', state.reportState === 'loaded' ? '窗口未知' : '报告未就绪', '页面不触发评估或修改记录。', 'neutral');

    const table = $('evidence-players'); table.replaceChildren();
    const byActorHealth = Object.fromEntries(arr(state.llmHealth?.by_actor).map(a => [a.actor_id, a]));
    for (const player of arr(win?.players)) {
      const row = node('tr'), actor = node('td'); actor.append(actorCell(player.actor_id));
      const deathText = player.death_count_complete ? number(player.death_count) : (num(player.death_count) !== null ? number(player.death_count) + '*' : '未知');
      const ah = byActorHealth[player.actor_id];
      const resetText = ah ? number(ah.runtime_reset) + ' / ' + number(ah.runtime_soft_reset) + ' 软' : '—';
      row.append(
        actor,
        node('td', duration(player.program_duration_s?.p50) + ' / ' + duration(player.program_duration_s?.p95)),
        node('td', percent(player.active_fraction) + ' / ' + percent(player.combined_active_fraction)),
        node('td', number(player.error_count) + ' / ' + number(player.timeout_count)),
        node('td', resetText),
        node('td', deathText)
      );
      table.append(row);
    }
    if (!table.children.length) empty(table, '当前统计窗口暂无报告数据', '打开原始报告可查看完整口径与限制。', 6);
  }
  function integrityRow(container, title, value, description, style) {
    const row = node('div', null, 'integrity-item'), text = node('div');
    text.append(node('strong', title), node('p', description)); row.append(text, badge(value, style)); container.append(row);
  }

  // ---- Page 7: Observer Review --------------------------------------------
  function renderObserverSummary() {
    const summary = $('observer-summary'), observer = obj(state.overview.observer), outcome = obj(observer.outcome || state.status.observer_outcome);
    summary.replaceChildren();
    const mark = node('div', '◎', 'observer-mark'), text = node('div');
    text.append(node('h2', observer.degraded ? 'Observer 已降级' : '独立、只读的实验审阅'), node('p', observer.degraded ? '观察循环出现异常。框架状态与审阅结果分别保留。' : '无游戏操作、玩家笔记写入或预算提升权限；基础设施请求由 Supervisor 受限处理。'));
    summary.append(mark, text, badge(outcome.status ? label(outcome.status) : number(state.overview.counts?.observer_reports) + ' 次审阅', observer.degraded ? 'warning' : 'good'));

    const kpis = $('observer-kpis');
    if (kpis) {
      kpis.replaceChildren();
      const oSum = obj(state.pages.observer.summary);
      const headSeq = state.overview.scope?.ledger_through_event_seq;
      const through = oSum.through_cursor;
      const lag = (num(headSeq) !== null && num(through) !== null) ? Math.max(0, headSeq - through) : null;
      metric(kpis, '已审阅截至游标', through != null ? '#' + through : '—', '', lag != null ? '距最新账本滞后 ' + number(lag) + ' 条事件' : '等待审阅数据');
      metric(kpis, '降级 / 会话重置', number(oSum.degraded_count ?? (observer.degraded ? 1 : 0)) + ' / ' + number(oSum.session_reset_count ?? 0), '', 'degraded 应为 0 · 会话重置用于保持上下文清爽');
      metric(kpis, '本页矛盾结论', number(oSum.contradicted_in_page ?? 0), '条', '玩家声明与服务端证据冲突时标红置顶');
      metric(kpis, '基础设施发现', number(oSum.infra_in_page ?? 0), '条', '由 Supervisor 审计，不直接干预世界');
    }
  }

  function renderObserverReportBody(target, event) {
    const body = inner(event);
    const progress = event.progress_summary ?? body.progress_summary;
    const verified = arr(event.verified_events ?? body.verified_events);
    const infrastructure = arr(event.infrastructure_findings ?? body.infrastructure_findings);
    const findings = arr(event.findings || body.findings);
    const contradicted = findings.filter(f => f.status === 'contradicted');
    const otherFindings = findings.filter(f => f.status !== 'contradicted');

    // Severity-first ordering: Contradicted -> Infrastructure -> Progress -> Verified -> Other findings
    if (contradicted.length) {
      const blk = node('div', null, 'observer-sev-block contradicted');
      blk.append(node('strong', '⚠ 相互矛盾结论（' + contradicted.length + '）'));
      for (const f of contradicted) {
        const row = node('div', null, 'finding');
        row.append(badge(label(f.status), 'bad'), node('p', f.claim || '未提供结论文本'));
        const refs = node('div'); arr(f.evidence_refs).slice(0, 20).forEach(ref => refs.append(referenceButton(ref))); row.append(refs);
        blk.append(row);
      }
      target.append(blk);
    }
    if (infrastructure.length) {
      const blk = node('div', null, 'observer-sev-block infra');
      blk.append(node('strong', '⚙ 基础设施发现（' + infrastructure.length + '）'));
      for (const item of infrastructure) blk.append(node('p', String(item)));
      target.append(blk);
    }
    if (progress) {
      const blk = node('div', null, 'observer-progress');
      blk.append(node('strong', '进展摘要'));
      const p = node('p'); appendWithCoords(p, progress); blk.append(p);
      target.append(blk);
    }
    if (verified.length) {
      const blk = node('div', null, 'observer-sev-block verified');
      blk.append(node('strong', '✓ 已核实事件（' + verified.length + '）'));
      for (const item of verified.slice(0, 30)) {
        const row = node('div', null, 'finding');
        const p = node('p'); appendWithCoords(p, item.claim || '未提供事件文本'); row.append(p);
        const refs = node('div'); arr(item.evidence_refs).slice(0, 20).forEach(ref => refs.append(referenceButton(ref))); row.append(refs);
        blk.append(row);
      }
      target.append(blk);
    }
    for (const finding of otherFindings) {
      const row = node('div', null, 'finding');
      row.append(badge(label(finding.status), tone(finding.status)));
      const p = node('p'); appendWithCoords(p, finding.claim || '未提供结论文本'); row.append(p);
      const refs = node('div'); arr(finding.evidence_refs).slice(0, 20).forEach(ref => refs.append(referenceButton(ref))); row.append(refs);
      target.append(row);
    }
    if (event.findings_preview || findings.some(f => f.preview === true)) target.append(node('p', '当前为有界结构化预览；完整结论与全部引用请打开原始事件分页读取。', 'data-hint'));
    if (!findings.length && !progress && !verified.length) target.append(node('p', '本次审阅没有可显示的结构化结论；可打开原始事件核对。', 'data-hint'));
  }

  function renderObserver() {
    renderObserverSummary();
    const page = state.pages.observer, feed = $('observer-feed'); feed.replaceChildren();
    $('observer-scope').textContent = scopeLabel(page);
    const items = state.observerFilter === 'issues'
      ? page.items.filter(ev => (ev.contradicted_count || 0) > 0 || (ev.infra_count || 0) > 0)
      : page.items;
    items.forEach((event, index) => {
      const headText = time(event.received_at, true) + ' · 世界 epoch ' + (event.world_epoch ?? '未知') + (event.through_cursor != null ? ' · 审阅至 #' + event.through_cursor : '');
      if (index === 0) {
        const report = node('article', null, 'observer-report card'), heading = node('div', null, 'observer-report-head');
        const left = node('span');
        left.append(badge('最新审阅', 'good'), document.createTextNode(' ' + headText));
        const details = node('button', '查看事件 #' + event.event_seq + ' ↗', 'text-button'); details.type = 'button';
        details.addEventListener('click', () => showEvent(event));
        heading.append(left, details); report.append(heading);
        renderObserverReportBody(report, event);
        feed.append(report);
      } else {
        const det = node('details', null, 'observer-history-item card');
        const sum = node('summary');
        const left = node('span', '#' + event.event_seq + ' · ' + headText);
        const right = node('span');
        if (event.contradicted_count > 0) right.append(badge(event.contradicted_count + ' 矛盾', 'bad'), document.createTextNode(' '));
        if (event.infra_count > 0) right.append(badge(event.infra_count + ' 基建', 'warning'), document.createTextNode(' '));
        right.append(badge(arr(event.findings).length + ' 条结论', 'neutral'));
        sum.append(left, right);
        const bodyWrap = node('div', null, 'observer-history-body');
        const openBtn = node('button', '打开原始事件 #' + event.event_seq + ' ↗', 'text-button'); openBtn.type = 'button';
        openBtn.addEventListener('click', () => showEvent(event));
        bodyWrap.append(openBtn);
        renderObserverReportBody(bodyWrap, event);
        det.append(sum, bodyWrap);
        feed.append(det);
      }
    });
    if (!feed.children.length) empty(feed, state.observerFilter === 'issues' ? '当前页暂无矛盾或基础设施告警' : '暂无独立 Observer 审阅', '可切换「全部审阅」查看所有记录。');
  }

  async function openObserverNotesDrawer() {
    const gen = openDrawer('Observer 滚动记忆笔记', 'OBSERVER ROLLING MEMORY · READ ONLY');
    drawerSection().append(node('p', '正在读取 workspaces/observer/memory/private/notes.md…', 'data-hint'));
    try {
      const data = await api('/api/observer/notes');
      if (gen !== state.drawerGeneration) return;
      $('drawer-body').replaceChildren();
      if (!data.available) { drawerSection().append(node('p', 'Observer 尚未创建滚动笔记文件。', 'detail-summary')); return; }
      const meta = drawerSection('文件状态');
      const dl = node('dl', null, 'detail-facts');
      facts(dl, [['路径', data.display_path], ['大小', bytes(data.bytes) + ' (' + Math.round((data.pi_ratio || 0) * 100) + '% of 50KB)'], ['行数', number(data.lines)], ['更新时间', time(data.mtime_ms, true)]], 'detail-facts');
      meta.append(dl);
      const sec = drawerSection('笔记正文');
      sec.append(node('pre', data.content || '', 'artifact-content wrap'));
    } catch (error) {
      if (gen === state.drawerGeneration) $('drawer-body').replaceChildren(node('p', errorMessage(error), 'data-hint'));
    }
  }

  // ---- Page 8: Resources & LLM Health (Parchment Charts) ------------------
  async function loadResources(append = false, resetLatest = false) {
    if (state.resourceHistory && !append && !resetLatest) return;
    const generation = state.generation; if (state.resourcesBusy === generation) return; state.resourcesBusy = generation;
    updateResourcePager();
    try {
      const result = await api('/api/resources', {limit: 100, cursor: append ? state.resourceCursor : undefined});
      if (generation !== state.generation) return;
      const records = new Map();
      for (const item of [...arr(result.items), ...(resetLatest ? [] : state.resourceItems)]) records.set(String(item.event_seq ?? item.sampled_at), item);
      state.resourceItems = [...records.values()].sort((a, b) => new Date(a.sampled_at) - new Date(b.sampled_at));
      if (state.resourceItems.length > 600) state.resourceItems = append ? state.resourceItems.slice(0, 600) : state.resourceItems.slice(-600);
      if (append) state.resourceHistory = true;
      if (resetLatest) state.resourceHistory = false;
      if (append || resetLatest || !state.resourceLoaded) { state.resourceCursor = result.next_cursor ?? null; state.resourceMore = result.has_more === true; }
      state.resourceLoaded = true; state.resourceScope = obj(result.scope); state.resourceCompleteness = obj(result.completeness);
      if (!state.overview.resources && result.latest) state.overview.resources = result.latest;
      renderResources(); drawResourceCharts();
    } catch (error) { if (generation === state.generation) reportError(error); }
    finally { if (state.resourcesBusy === generation) state.resourcesBusy = null; updateResourcePager(); }
  }
  function updateResourcePager() {
    $('resources-more').disabled = state.resourcesBusy === state.generation || !state.resourceMore;
    $('resources-latest').disabled = state.resourcesBusy === state.generation || !state.resourceHistory;
    $('resource-paging-scope').textContent = (state.resourceHistory ? '历史窗口' : '最近采样') + ' · ' + state.resourceItems.length + ' 个持久采样 · 最多 600 点';
  }

  function renderSawtoothSvg() {
    const wrap = $('sawtooth-wrap'), actorBar = $('sawtooth-actors');
    if (!wrap) return;
    const lh = state.llmHealth;
    if (!lh || !arr(lh.sawtooth).length) {
      wrap.replaceChildren(node('div', '暂无模型调用 prompt_tokens 轨迹', 'chart-empty'));
      return;
    }
    const allPts = arr(lh.sawtooth);
    const actors = [...new Set(allPts.map(p => p.actor_id).filter(Boolean))].sort();
    if (actorBar) {
      actorBar.replaceChildren();
      for (const act of ['all', ...actors]) {
        const pill = node('button', null, 'sawtooth-pill' + (state.sawtoothActor === act ? ' active' : ''));
        pill.type = 'button';
        if (act !== 'all') {
          const dot = node('i', null, 'sawtooth-dot');
          dot.style.background = actorColor(act, false);
          pill.append(dot);
        }
        pill.append(document.createTextNode(act === 'all' ? '全部' : act));
        pill.addEventListener('click', () => { state.sawtoothActor = act; renderSawtoothSvg(); });
        actorBar.append(pill);
      }
    }
    const pts = state.sawtoothActor === 'all' ? allPts : allPts.filter(p => p.actor_id === state.sawtoothActor);
    const comps = arr(lh.compactions).filter(c => state.sawtoothActor === 'all' || c.actor_id === state.sawtoothActor);
    const baselines = obj(lh.baselines);
    const triggerTokens = num(baselines.compaction_trigger_tokens);
    const triggerLabel = triggerTokens != null ? (Math.round(triggerTokens / 1000) + 'K') : null;
    const baselineAvgTokens = num(baselines.avg_prompt_tokens);
    const W = 720, H = 248, padL = 52, padR = 16, padT = 18, padB = 30;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const maxTok = Math.max(triggerTokens ? triggerTokens + 20000 : 120000, ...pts.map(p => p.prompt_tokens || 0));
    const maxY = Math.ceil(maxTok / 20000) * 20000;
    const minT = Math.min(...pts.map(p => p.elapsed_s || 0));
    const maxT = Math.max(minT + 1, ...pts.map(p => p.elapsed_s || 0), ...comps.map(c => c.elapsed_s || 0));
    const sx = t => padL + ((t - minT) / (maxT - minT)) * plotW;
    const sy = tok => padT + (1 - Math.max(0, Math.min(maxY, tok)) / maxY) * plotH;

    const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': 'LLM 上下文窗口锯齿图与压缩节点' });
    // Horizontal gridlines
    for (let k = 0; k <= 4; k++) {
      const tok = maxY * (k / 4), y = sy(tok);
      svg.append(svgEl('line', { x1: padL, y1: y, x2: W - padR, y2: y, stroke: '#e2d2b0', 'stroke-width': 1 }));
      svg.append(svgEl('text', { x: padL - 7, y: y + 4, fill: '#7a5a35', 'font-size': 10, 'text-anchor': 'end' }, Math.round(tok / 1000) + 'K'));
    }
    // Dynamic compaction trigger line & optional Pi paper baseline line (labels rendered above polylines below)
    const yTrigger = triggerTokens != null ? sy(triggerTokens) : null;
    if (yTrigger != null) {
      svg.append(svgEl('line', { x1: padL, y1: yTrigger, x2: W - padR, y2: yTrigger, stroke: '#b64036', 'stroke-width': 1.5, 'stroke-dasharray': '5,4' }));
    }
    const yBase = baselineAvgTokens != null ? sy(40000) : null;
    if (yBase != null) {
      svg.append(svgEl('line', { x1: padL, y1: yBase, x2: W - padR, y2: yBase, stroke: '#4f8a3d', 'stroke-width': 1.2, 'stroke-dasharray': '3,4' }));
    }

    // Per-actor polylines
    const byAct = new Map();
    for (const p of pts) {
      if (!byAct.has(p.actor_id)) byAct.set(p.actor_id, []);
      byAct.get(p.actor_id).push(p);
    }
    for (const [act, list] of byAct.entries()) {
      const col = actorColor(act, false);
      const d = list.map((p, i) => (i ? 'L' : 'M') + sx(p.elapsed_s).toFixed(1) + ',' + sy(p.prompt_tokens).toFixed(1)).join(' ');
      svg.append(svgEl('path', { d, fill: 'none', stroke: col, 'stroke-width': state.sawtoothActor === 'all' ? 1.5 : 2.1, opacity: state.sawtoothActor === 'all' ? 0.82 : 0.95 }));
    }

    // Clickable Compaction Diamond markers
    for (const c of comps) {
      const cx = sx(c.elapsed_s || 0);
      const beforeTok = num(c.before_prompt_tokens);
      const cy = sy(beforeTok != null ? beforeTok : (triggerTokens != null ? triggerTokens : maxY * 0.85));
      const g = svgEl('g', { style: 'cursor:pointer' });
      g.append(svgEl('line', { x1: cx, y1: padT, x2: cx, y2: padT + plotH, stroke: '#8a4fff', 'stroke-width': 1, 'stroke-dasharray': '2,3', opacity: 0.45 }));
      const dm = svgEl('polygon', { points: `${cx},${cy - 6} ${cx + 6},${cy} ${cx},${cy + 6} ${cx - 6},${cy}`, fill: '#8a4fff', stroke: '#2f1d0b', 'stroke-width': 1.2 });
      const ttl = svgEl('title', {}, `压缩 #${c.event_seq} · ${c.actor_id} · ${beforeTok != null ? compactTokens(beforeTok) : '未知'} -> ${compactTokens(c.after_prompt_tokens)} · 点击查看摘要`);
      g.append(dm, ttl);
      g.addEventListener('click', () => showCompactionDetail(c));
      svg.append(g);
    }

    // Threshold labels on top with parchment backdrop so polylines never slice through text
    if (yTrigger != null && triggerLabel) {
      svg.append(svgEl('rect', { x: W - padR - 102, y: yTrigger - 14, width: 100, height: 13, fill: '#fffaf0', opacity: 0.9, rx: 1 }));
      svg.append(svgEl('text', { x: W - padR - 4, y: yTrigger - 4, fill: '#b64036', 'font-size': 9.5, 'text-anchor': 'end' }, triggerLabel + ' 压缩触发阈值'));
    }
    if (yBase != null) {
      svg.append(svgEl('rect', { x: W - padR - 92, y: yBase - 14, width: 90, height: 13, fill: '#fffaf0', opacity: 0.9, rx: 1 }));
      svg.append(svgEl('text', { x: W - padR - 4, y: yBase - 4, fill: '#3f6f2f', 'font-size': 9.5, 'text-anchor': 'end' }, '40K 论文均值参考'));
    }
    if ($('sawtooth-eyebrow')) {
      $('sawtooth-eyebrow').textContent = triggerLabel ? ('LLM CONTEXT · ' + triggerLabel + ' SAWTOOTH') : 'LLM CONTEXT · SAWTOOTH';
    }
    if ($('sawtooth-footer')) {
      $('sawtooth-footer').textContent = baselineAvgTokens != null
        ? ('论文基线参考：均值 ~40K · ' + (triggerLabel || '动态') + ' 触发压缩 · 每次压缩应显式回落至安全水位。')
        : ((triggerLabel ? ('压缩触发阈值：' + triggerLabel + ' · ') : '') + '每次压缩应显式回落至安全水位（当前运行时无 Pi/DeepSeek 论文基线）。');
    }

    // X-axis ticks
    for (let k = 0; k <= 4; k++) {
      const t = minT + (maxT - minT) * (k / 4);
      const x = sx(t);
      svg.append(svgEl('text', { x, y: H - 8, fill: '#7a5a35', 'font-size': 10, 'text-anchor': k === 0 ? 'start' : k === 4 ? 'end' : 'middle' }, figTime(t)));
    }
    wrap.replaceChildren(svg);
    if ($('sawtooth-subtitle')) {
      if (state.sawtoothActor === 'all') {
        const ps = obj(lh.prompt_stats);
        $('sawtooth-subtitle').textContent = '共 ' + number(arr(lh.compactions).length) + ' 次压缩 · 上下文 中位 ' + compactTokens(ps.p50) + ' / 均值 ' + compactTokens(ps.mean) + ' / 峰值 ' + compactTokens(ps.max) + '（点击紫色菱形阅读压缩摘要）';
      } else {
        const sortedToks = pts.map(p => num(p.prompt_tokens)).filter(v => v !== null).sort((a, b) => a - b);
        const fP50 = sortedToks.length ? sortedToks[Math.floor((sortedToks.length - 1) * 0.5)] : null;
        const fMean = sortedToks.length ? sortedToks.reduce((s, v) => s + v, 0) / sortedToks.length : null;
        const fMax = sortedToks.length ? sortedToks[sortedToks.length - 1] : null;
        $('sawtooth-subtitle').textContent = state.sawtoothActor + ' · 共 ' + number(comps.length) + ' 次压缩 · 上下文 中位 ' + compactTokens(fP50) + ' / 均值 ' + compactTokens(fMean) + ' / 峰值 ' + compactTokens(fMax) + '（点击紫色菱形阅读压缩摘要）';
      }
    }
  }

  function showCompactionDetail(c) {
    const gen = openDrawer('上下文压缩 #' + c.event_seq + ' · ' + c.actor_id, 'CONTEXT COMPACTION');
    const sec = drawerSection('压缩前后水位');
    const dl = node('dl', null, 'detail-facts');
    facts(dl, [
      ['事件编号', '#' + c.event_seq], ['参与者', c.actor_id],
      ['时间', time(c.received_at, true)], ['原因', c.reason || 'compaction'],
      ['压缩前 prompt', compactTokens(c.before_prompt_tokens)],
      ['压缩后 prompt', compactTokens(c.after_prompt_tokens)],
      ['摘要长度', c.summary_chars != null ? number(c.summary_chars) + ' 字符' : '未知']
    ], 'detail-facts');
    sec.append(dl);
    const refBtn = referenceButton({ event_seq: c.event_seq });
    sec.append(refBtn);
    const hash = c.result_ref?.sha256 || c.result_ref?.hash;
    if (hash && /^[a-f0-9]{64}$/.test(hash)) {
      drawerSection('压缩交接产物').append(artifactCard(hash, '压缩摘要与元数据', gen, true));
    }
  }

  function renderReasoningPanel() {
    const histEl = $('reasoning-hist'), sentEl = $('llm-sentinels-box');
    if (!histEl || !sentEl) return;
    const lh = state.llmHealth;
    if (!lh) { histEl.replaceChildren(node('div', '正在读取思考链与哨兵…', 'chart-empty')); return; }
    const rs = obj(lh.reasoning_stats), ls = obj(lh.latency_stats), st = obj(lh.sentinels);
    const bins = arr(rs.histogram);
    if (bins.length) {
      const W = 440, H = 160, padL = 36, padR = 12, padT = 18, padB = 34;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const maxC = Math.max(1, ...bins.map(b => b.count || 0));
      const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': 'reasoning_tokens 分桶直方图' });
      const bw = plotW / bins.length;
      bins.forEach((b, i) => {
        const bh = Math.max(2, (b.count / maxC) * plotH);
        const x = padL + i * bw + 8, y = padT + plotH - bh, w = Math.max(12, bw - 16);
        const fillCol = i >= 4 ? '#c95c3a' : i >= 3 ? '#d6a426' : '#5f933f';
        svg.append(svgEl('rect', { x, y, width: w, height: bh, fill: fillCol, stroke: '#3b2a1a', 'stroke-width': 1.2 }));
        svg.append(svgEl('text', { x: x + w / 2, y: y - 4, fill: '#3b2a1a', 'font-size': 10, 'text-anchor': 'middle' }, number(b.count)));
        svg.append(svgEl('text', { x: x + w / 2, y: H - 10, fill: '#6b5238', 'font-size': 9.5, 'text-anchor': 'middle' }, b.label));
      });
      svg.append(svgEl('line', { x1: padL, y1: padT + plotH, x2: W - padR, y2: padT + plotH, stroke: '#8a5a2b', 'stroke-width': 1.5 }));
      histEl.replaceChildren(svg);
    } else histEl.replaceChildren(node('div', '暂无思考链采样', 'chart-empty'));

    if ($('reasoning-subtitle')) {
      const latTxt = ls.p50_ms != null ? ('延迟 p50 ' + duration(ls.p50_ms / 1000) + ' / p90 ' + duration(ls.p90_ms / 1000)) : '无延迟数据';
      $('reasoning-subtitle').textContent = '非零率 ' + percent(rs.nonzero_rate) + ' · 中位 ' + number(rs.p50) + ' / 均值 ' + number(rs.mean, 0) + ' / 峰值 ' + number(rs.max) + ' · ' + latTxt;
    }

    sentEl.replaceChildren();
    const tiles = [
      ['未知 Usage', st.unknown_usage_calls ?? 0],
      ['1-Token 循环', st.loop_1tok_calls ?? 0],
      ['Model Error', st.model_error_calls ?? 0],
      ['Runtime Error', st.runtime_error_calls ?? 0]
    ];
    for (const [k, v] of tiles) {
      const tile = node('div', null, 'sentinel-tile ' + (v > 0 ? 'bad' : 'ok'));
      tile.append(node('span', k), node('strong', number(v)));
      sentEl.append(tile);
    }
  }

  function computeModeCost(inTok, hitTok, outTok) {
    const mode = PRICE_MODES[state.priceMode];
    if (!mode || num(inTok) === null || num(outTok) === null) return null;
    const hit = num(hitTok) ?? 0;
    const miss = Math.max(0, inTok - hit);
    return (miss * mode.input + hit * mode.cached_input + outTok * mode.output) / 1e6;
  }

  function renderResources() {
    const o = state.overview, budget = obj(o.budget || state.status.budget), resources = obj(o.resources || state.status.resources), costs = obj(o.costs), storage = obj(o.storage || state.status.storage);
    const lh = state.llmHealth;
    const metrics = $('resource-metrics'); metrics.replaceChildren();

    const hitRate = lh?.cache_stats?.hit_rate;
    metric(metrics, '缓存命中率', hitRate != null ? number(hitRate * 100, 1) + '%' : '—', '', lh ? compactTokens(lh.cache_stats.total_cached_tokens) + ' / ' + compactTokens(lh.cache_stats.total_input_tokens) + ' 输入 tok' : '等待 LLM 健康数据', hitRate != null && hitRate >= 0.8);

    const displayTotalCost = state.priceMode !== 'ledger' && lh
      ? computeModeCost(lh.cache_stats?.total_input_tokens, lh.cache_stats?.total_cached_tokens, lh.cache_stats?.total_output_tokens)
      : costs.cost_usd;
    const resCostText = num(displayTotalCost) !== null ? money(displayTotalCost) : (state.priceMode === 'ledger' && num(costs.known_cost_usd) !== null ? money(costs.known_cost_usd) + '*' : costDisplay(displayTotalCost));
    const burnRate = lh?.burn_rate_usd_per_hour;
    metric(metrics, state.priceMode !== 'ledger' ? '参考估算费用' : (displayPricesActive() ? '估算费用（参考价）' : '已结算费用'), resCostText, '', (burnRate != null ? '燃烧率 ' + money(burnRate) + '/h · ' : '') + number(budget.calls) + ' 次调用' + (state.priceMode === 'ledger' && costs.unknown_cost_calls ? ' · ' + number(costs.unknown_cost_calls) + ' 次未知' : ''));

    const trigTok = num(lh?.baselines?.compaction_trigger_tokens);
    const trigLabel = trigTok != null ? (' / ' + Math.round(trigTok / 1000) + 'K 阈值') : '';
    metric(metrics, '上下文均值 / 压缩', lh?.prompt_stats?.mean != null ? compactTokens(lh.prompt_stats.mean) : bytes(resources.python_rss_bytes), lh ? number(arr(lh.compactions).length) + ' 次压缩' : '', lh ? '中位 ' + compactTokens(lh.prompt_stats.p50) + ' · 峰值 ' + compactTokens(lh.prompt_stats.max) + trigLabel : '尚无上下文轨迹');

    const sentTotal = lh ? ((lh.sentinels?.unknown_usage_calls || 0) + (lh.sentinels?.loop_1tok_calls || 0) + (lh.sentinels?.model_error_calls || 0) + (lh.sentinels?.runtime_error_calls || 0)) : null;
    metric(metrics, '思考链 & 异常哨兵', lh?.reasoning_stats?.mean != null ? number(lh.reasoning_stats.mean, 0) : '—', lh ? 'tok 均' : '', sentTotal !== null ? ('哨兵异常 ' + number(sentTotal) + ' · Python RSS ' + bytes(resources.python_rss_bytes)) : ('Python RSS ' + bytes(resources.python_rss_bytes)));

    renderSawtoothSvg();
    renderReasoningPanel();

    if ($('burn-rate-badge')) $('burn-rate-badge').textContent = burnRate != null ? money(burnRate) + ' / h' : 'USD';

    const bars = $('budget-bars'); bars.replaceChildren();
    const limits = obj(o.budget_limits || budget.limits || state.status.budget_limits);
    budgetBar(bars, '模型调用', budget.calls, limits.total_model_calls, '次', undefined, Object.prototype.hasOwnProperty.call(limits, 'total_model_calls') && limits.total_model_calls === null);
    budgetBar(bars, displayPricesActive() ? '估算费用（参考价）' : '已知费用', pricingMissing() ? null : costs.known_cost_usd, limits.max_cost_usd, 'USD', displayPricesActive() ? '按参考价估算（非账本结算）；未知费用不视为零。' : pricingMissing() ? '未配置价格表；仅统计 token 用量。' : '未知费用不视为零；预留与已结算分开。', Object.prototype.hasOwnProperty.call(limits, 'max_cost_usd') && limits.max_cost_usd === null);
    budgetBar(bars, '有效运行时长', o.active_wall_seconds, num(limits.wall_time_minutes) === null ? null : limits.wall_time_minutes * 60, '秒', undefined, Object.prototype.hasOwnProperty.call(limits, 'wall_time_minutes') && limits.wall_time_minutes === null);
    const pending = budget.pending && typeof budget.pending === 'object' ? Object.values(budget.pending) : [];
    bars.append(node('p', '用量未知调用：' + number(num(budget.unknown_usage_calls)) + ' 次 · 当前并发预留：' + number(pending.length) + ' 次。', 'data-hint'));

    const table = $('cost-table'); table.replaceChildren();
    const groups = arr(costs.groups).length ? costs.groups : arr(state.report?.paper_metrics?.full_session?.costs?.groups);
    const byActorHealth = Object.fromEntries(arr(lh?.by_actor).map(a => [a.actor_id, a]));
    for (const group of groups) {
      const row = node('tr'), actor = node('td');
      const acWrap = node('div', null, 'actor-cell');
      const copy = node('div'); copy.append(node('strong', group.actor_id || '未知参与者', 'actor-label'), node('small', label(group.role) + ' · ' + label(group.purpose), 'event-subtitle'));
      acWrap.append(actorAvatar(group.actor_id), copy);
      actor.append(acWrap);
      const inNum = num(group.input_tokens) ?? num(group.input_tokens_sum);
      const hitNum = num(group.cached_input_tokens) ?? num(group.cached_input_tokens_sum);
      const outNum = num(group.output_tokens) ?? num(group.output_tokens_sum);
      const hitPctStr = (inNum && hitNum != null) ? ' (' + number(hitNum / inNum * 100, 1) + '%)' : '';
      const inText = partialNumber(group.input_tokens, group.input_tokens_sum, group.input_tokens_unknown);
      const cacheText = partialNumber(group.cached_input_tokens, group.cached_input_tokens_sum, group.cached_input_tokens_unknown);
      const outText = partialNumber(group.output_tokens, group.output_tokens_sum, group.output_tokens_unknown);
      const reasonText = partialNumber(group.reasoning_tokens, group.reasoning_tokens_sum, group.reasoning_tokens_unknown);
      const ah = byActorHealth[group.actor_id];
      const compText = ah && group.purpose !== 'context_compaction' ? number(ah.compactions) + ' 次' : '—';
      const costVal = state.priceMode !== 'ledger' ? computeModeCost(inNum, hitNum, outNum) : (group.cost_usd ?? group.estimated_cost_usd);
      const grpCostText = num(costVal) !== null ? money(costVal) : (state.priceMode === 'ledger' && num(group.known_cost_usd) !== null ? money(group.known_cost_usd) + '*' : costDisplay(costVal));
      const costCell = node('td', grpCostText);
      if (group.unknown_cost_calls && !pricingMissing() && state.priceMode === 'ledger') costCell.append(node('small', number(group.unknown_cost_calls) + ' 次未知', 'event-subtitle'));
      row.append(actor, node('td', number(group.calls)), node('td', inText + ' / ' + cacheText + hitPctStr), node('td', outText + ' / ' + reasonText), node('td', compText), costCell);
      table.append(row);
    }
    if (!table.children.length) empty(table, '暂无已结算用量', '模型调用完成结算后，按角色和用途显示。未知费用不会显示为免费。', 6);
    if ($('cost-table-footnote')) {
      $('cost-table-footnote').textContent = state.priceMode !== 'ledger'
        ? ('当前按「' + PRICE_MODES[state.priceMode].label + '」实时换算展示（纯只读换算，未改动账本）。')
        : '缓存输入是输入 token 的子集；推理 token 是否包含在输出中由供应商适配器声明，不重复加总。';
    }

    const wsBytes = storage.workspace_bytes ?? resources.workspace_bytes;
    const sw = obj(lh?.storage_workspace);
    const jsSummary = Object.entries(obj(sw.player_js_counts)).filter(([k]) => /^player/i.test(k)).map(([k, v]) => k + ':' + v).join(' · ');
    facts($('storage-metadata'), [
      ['运行目录', state.status.run_dir || state.run],
      ['运行目录已测量', bytes(storage.measured_run_bytes ?? storage.total_bytes ?? storage.bytes ?? resources.run_bytes)],
      ['原始产物', bytes(storage.artifact_bytes)],
      ['工作区 / 记忆体', (wsBytes != null ? bytes(wsBytes) : '未单独统计') + (sw.memory_files != null ? ' · 记忆 ' + sw.memory_files + ' 文件 (' + bytes(sw.memory_bytes) + ')' : '')],
      ['磁盘可用', bytes(storage.free_disk_bytes ?? storage.disk_free_bytes ?? resources.disk_free_bytes)],
      ['工作区脚本数', jsSummary || '等待统计'],
      ['累计输入 / 输出 tok', compactTokens(budget.input_tokens) + ' / ' + compactTokens(budget.output_tokens)],
      ['资源历史采样', state.resourceItems.length ? number(state.resourceItems.length) + ' 个持久采样' : '暂无持久时间序列']
    ]);
    drawResourceCharts();
    updateResourcePager();
  }

  function budgetBar(container, title, value, maximum, unit, foot, unlimited = false) {
    const group = node('div', null, 'budget-item'), heading = node('div', null, 'budget-label');
    const display = unit === 'USD' ? costDisplay(value) : number(value);
    const limitText = num(maximum) !== null ? (unit === 'USD' ? money(maximum) : number(maximum)) : (unlimited ? '无上限' : '未知上限');
    heading.append(node('span', title), node('span', display + ' / ' + limitText));
    group.append(heading);
    if (num(value) !== null && num(maximum) !== null && maximum > 0) {
      const track = node('div', null, 'progress-track'), fraction = value / maximum, fill = node('div', null, 'progress-fill' + (fraction >= 1 ? ' bad' : fraction > .8 ? ' warning' : ''));
      fill.style.width = Math.min(100, Math.max(0, fraction * 100)) + '%'; track.append(fill); group.append(track);
    }
    if (foot) group.append(node('p', foot, 'budget-detail')); container.append(group);
  }
  function resourceSeries() {
    const records = [...state.resourceItems];
    const latest = state.overview.resources;
    if (!state.resourceHistory && latest?.sampled_at && !records.some(record => record.sampled_at === latest.sampled_at)) records.push(latest);
    return records.filter(record => num(record.python_rss_bytes) !== null && Number.isFinite(new Date(record.sampled_at).getTime())).sort((a, b) => new Date(a.sampled_at) - new Date(b.sampled_at)).slice(-600);
  }
  function drawResourceCharts() {
    const records = resourceSeries();
    drawChart($('overview-chart'), records); drawChart($('resource-chart'), records);
    $('overview-chart-empty').hidden = records.length > 0; $('resource-chart-empty').hidden = records.length > 0;
    const current = records.at(-1);
    $('activity-current').replaceChildren(node('span', current ? number(current.python_rss_bytes / 1048576, 1) : '—'), node('small', ' MiB'));
    $('activity-label').textContent = records.length ? (state.resourceHistory ? '历史窗口 · ' : '') + number(records.length) + ' 个采样' : '等待采样';
    const range = records.length ? time(records[0].sampled_at) + ' — ' + time(current.sampled_at) : '暂无采样';
    $('chart-range').textContent = range; $('resource-range').textContent = records.length ? time(records[0].sampled_at, true) + ' — ' + time(current.sampled_at, true) : '暂无采样';
    $('resource-chart-note').textContent = state.resourceCompleteness.history_available === false ? '仅存在最近状态，尚无持久化资源时间序列。单点不表示连续观测。' : state.resourceHistory ? '历史窗口不会混入新采样。继续向前加载时保留最早 600 点；返回最新可恢复实时图表。' : '当前显示 ' + records.length + ' 个已读取采样，最多保留 600 个点；采样之间不代表连续观测。';
  }
  function drawChart(canvas, records) {
    if (!canvas) return;
    const bounds = canvas.getBoundingClientRect(); if (!bounds.width || !bounds.height) return;
    const ratio = Math.min(window.devicePixelRatio || 1, 2); canvas.width = Math.round(bounds.width * ratio); canvas.height = Math.round(bounds.height * ratio);
    const context = canvas.getContext('2d'); if (!context) return; context.scale(ratio, ratio);
    const width = bounds.width, height = bounds.height, left = 46, right = width - 16, top = 16, bottom = height - 26;
    context.fillStyle = '#fffaf0'; context.fillRect(0, 0, width, height);
    const values = records.map(record => record.python_rss_bytes / 1048576);
    let low = values.length ? Math.min(...values) : 0, high = values.length ? Math.max(...values) : 100;
    const margin = Math.max(1, (high - low) * .25); low = Math.max(0, low - margin); high += margin;
    context.font = '10px "Minecraft Pixel", "Segoe UI", monospace';
    context.textBaseline = 'middle';
    for (let index = 0; index < 4; index++) {
      const y = top + (bottom - top) * index / 3;
      context.strokeStyle = '#e2d2b0'; context.lineWidth = 1; context.setLineDash([3, 4]); context.beginPath(); context.moveTo(left, y); context.lineTo(right, y); context.stroke();
      context.fillStyle = '#7a5a35'; context.textAlign = 'right'; context.fillText(number(high - (high - low) * index / 3, 1), left - 8, y);
    }
    context.setLineDash([]); if (!records.length) return;
    const start = new Date(records[0].sampled_at).getTime(), end = new Date(records.at(-1).sampled_at).getTime();
    const points = records.map((record, index) => ({x: records.length === 1 ? (left + right) / 2 : left + (right - left) * ((new Date(record.sampled_at).getTime() - start) / Math.max(1, end - start)), y: top + (bottom - top) * (high - values[index]) / (high - low)}));
    if (points.length > 1) {
      const gradient = context.createLinearGradient(0, top, 0, bottom); gradient.addColorStop(0, 'rgba(79,138,61,0.22)'); gradient.addColorStop(1, 'rgba(79,138,61,0.02)');
      context.beginPath(); context.moveTo(points[0].x, bottom); points.forEach(point => context.lineTo(point.x, point.y)); context.lineTo(points.at(-1).x, bottom); context.closePath(); context.fillStyle = gradient; context.fill();
      context.beginPath(); points.forEach((point, index) => index ? context.lineTo(point.x, point.y) : context.moveTo(point.x, point.y)); context.lineWidth = 2; context.strokeStyle = '#3f6f2f'; context.stroke();
    }
    const last = points.at(-1); context.fillStyle = '#3f6f2f'; context.fillRect(last.x - 3, last.y - 3, 6, 6);
    context.fillStyle = '#7a5a35'; context.textAlign = 'left'; context.fillText(time(records[0].sampled_at), left, height - 9); context.textAlign = 'right'; context.fillText(time(records.at(-1).sampled_at), right, height - 9);
  }

  // ---- Detail Drawer (with ↑/↓ event stepping) ----------------------------
  function updateDrawerStepper() {
    const prevBtn = $('drawer-prev'), nextBtn = $('drawer-next');
    if (!prevBtn || !nextBtn) return;
    const list = state.pages.events.items;
    const idx = state.drawerEventSeq != null ? list.findIndex(e => e.event_seq === state.drawerEventSeq) : -1;
    if (idx === -1 || state.view !== 'events') { prevBtn.hidden = true; nextBtn.hidden = true; return; }
    prevBtn.hidden = false; nextBtn.hidden = false;
    prevBtn.disabled = idx <= 0;
    nextBtn.disabled = idx >= list.length - 1;
  }
  function stepDrawerEvent(delta) {
    const list = state.pages.events.items;
    const idx = list.findIndex(e => e.event_seq === state.drawerEventSeq);
    if (idx === -1) return;
    const target = list[idx + delta];
    if (target) showEvent(target);
  }
  function openDrawer(title, eyebrow = 'EVIDENCE DETAIL', eventSeq = null) {
    state.drawerGeneration++; state.drawerFocus = document.activeElement; state.drawerEventSeq = eventSeq;
    $('drawer-title').textContent = title; $('drawer-eyebrow').textContent = eyebrow;
    $('drawer-body').replaceChildren(); $('detail-drawer').hidden = false; $('drawer-backdrop').hidden = false;
    document.body.style.overflow = 'hidden'; $('drawer-close').focus();
    updateDrawerStepper();
    return state.drawerGeneration;
  }
  function closeDrawer() {
    state.drawerGeneration++; state.drawerEventSeq = null;
    $('detail-drawer').hidden = true; $('drawer-backdrop').hidden = true;
    document.body.style.overflow = ''; state.drawerFocus?.focus?.();
  }
  function drawerSection(title) {
    const section = node('section', null, 'drawer-section'); if (title) section.append(node('h3', title)); $('drawer-body').append(section); return section;
  }
  function rawDetails(value, title = '原始结构化记录') {
    const details = node('details', null, 'raw-details'); details.append(node('summary', title), node('pre', jsonText(value))); return details;
  }
  function collectHashes(value) {
    const hashes = new Set(), pending = [value]; let count = 0;
    while (pending.length && count++ < 1000 && hashes.size < 16) {
      const item = pending.pop(); if (!item || typeof item !== 'object') continue;
      for (const [key, child] of Object.entries(item)) {
        if (['sha256', 'hash', 'artifact_sha256', 'source_hash', 'raw_sha256'].includes(key) && typeof child === 'string' && /^[a-f0-9]{64}$/.test(child)) hashes.add(child);
        else if (child && typeof child === 'object') pending.push(child);
      }
    }
    return [...hashes];
  }
  async function showEventById(sequence) {
    if (!/^\d+$/.test(String(sequence))) { toast('此引用没有可读取的事件编号。'); return; }
    const generation = openDrawer('事件 #' + sequence, 'EVIDENCE DETAIL', Number(sequence));
    drawerSection().append(node('p', '正在读取原始事件…', 'data-hint'));
    try { const detail = await api('/api/event/' + sequence); if (generation === state.drawerGeneration) renderEventDetail(detail.event, detail, generation); }
    catch (error) { if (generation === state.drawerGeneration) $('drawer-body').replaceChildren(node('p', errorMessage(error), 'data-hint')); }
  }
  async function showEvent(event) {
    const generation = openDrawer(eventName(event), 'EVIDENCE DETAIL', event.event_seq ?? null);
    renderEventDetail(event, null, generation);
    if (event.event_seq == null) return;
    try { const detail = await api('/api/event/' + event.event_seq); if (generation === state.drawerGeneration) renderEventDetail(detail.event || event, detail, generation); }
    catch (error) { if (generation === state.drawerGeneration) drawerSection().append(node('p', '原始分页暂不可用：' + errorMessage(error), 'data-hint')); }
  }
  function renderEventDetail(event, detail, generation) {
    $('drawer-body').replaceChildren(); $('drawer-title').textContent = eventName(event);
    const section = drawerSection('事件来源'), list = node('dl', null, 'detail-facts');
    facts(list, [['事件编号', '#' + event.event_seq], ['事件类型', event.kind], ['参与者', event.actor_id || '系统'], ['来源', label(event.source)], ['接收时间', time(event.received_at, true)], ['执行 ID', event.execution_id], ['世界 epoch', event.world_epoch], ['运行时 epoch', event.runtime_epoch]], 'detail-facts'); section.append(list);
    const sumP = node('p', null, 'detail-summary'); appendWithCoords(sumP, eventSummary(event));
    drawerSection('内容摘要').append(sumP);
    const hashes = [...new Set([...arr(detail?.artifact_refs), ...collectHashes(event.payload)])];
    if (hashes.length) {
      const artifacts = drawerSection('关联源码与产物');
      const autoOpenFirst = event.kind === 'context_compacted' || hashes.length === 1;
      hashes.slice(0, 16).forEach((hash, index) => artifacts.append(artifactCard(hash, '产物 ' + (index + 1), generation, autoOpenFirst && index === 0)));
    }
    const raw = drawerSection('原始内容');
    if (detail?.payload_page) raw.append(payloadPager(event.event_seq, detail.payload_page, generation));
    else raw.append(rawDetails(event.payload, event.payload_truncated ? '原始内容预览（已截断）' : '原始结构化内容'));
  }
  function payloadPager(sequence, firstPage, generation) {
    const details = node('details', null, 'raw-details'), title = node('summary', '原始 payload · 分页读取'); details.append(title);
    const content = node('pre', firstPage.content || ''), controls = node('div', null, 'artifact-tools'), status = node('span');
    const back = node('button', '上一页', 'button button-secondary'), next = node('button', '下一页', 'button button-secondary');
    back.type = 'button'; next.type = 'button';
    let page = firstPage, offsets = [];
    const render = () => { content.textContent = page.content || ''; status.textContent = '字符偏移 ' + page.offset + ' / ' + (page.total_characters ?? '未知'); back.disabled = !offsets.length; next.disabled = page.next_offset == null; };
    async function read(offset, direction) {
      back.disabled = next.disabled = true;
      try { const result = await api('/api/event/' + sequence, {offset, limit: 32000}); if (generation !== state.drawerGeneration) return; if (direction === 'next') offsets.push(page.offset); page = result.payload_page; render(); }
      catch (error) { status.textContent = errorMessage(error); back.disabled = !offsets.length; next.disabled = page.next_offset == null; }
    }
    back.addEventListener('click', () => read(offsets.pop(), 'back')); next.addEventListener('click', () => read(page.next_offset, 'next'));
    const buttons = node('div'); buttons.append(back, next); controls.append(status, buttons); details.append(content, controls); render(); return details;
  }
  function artifactCard(hash, title, generation, autoOpen = false) {
    const card = node('section', null, 'artifact-card'); card.append(node('h4', title), node('p', hash, 'artifact-hash'));
    const open = node('button', '读取内容', 'button button-secondary'), content = node('pre', '', 'artifact-content'); content.hidden = true; open.type = 'button';
    const status = node('p', '按原始产物分页读取；页面不执行源码。', 'artifact-status'), tools = node('div', null, 'artifact-tools'); tools.hidden = true;
    const back = node('button', '上一页', 'button button-secondary'), next = node('button', '下一页', 'button button-secondary'), wrap = node('button', '自动换行', 'button button-quiet'), position = node('span');
    back.type = 'button'; next.type = 'button'; wrap.type = 'button';
    let page = null, history = [];
    async function read(offset, direction) {
      open.disabled = back.disabled = next.disabled = true; status.textContent = '正在校验并读取产物…';
      try {
        const result = await api('/api/artifact/' + encodeURIComponent(hash), {offset, limit: 16000}); if (generation !== state.drawerGeneration) return;
        if (direction === 'next' && page) history.push(page.offset);
        page = result; content.textContent = result.content || ''; content.hidden = false; tools.hidden = false; open.hidden = true;
        position.textContent = '字节偏移 ' + number(result.offset); back.disabled = !history.length; next.disabled = result.next_offset == null;
        status.textContent = result.next_offset == null ? '当前页已到达文件末尾。' : '还有后续内容，点击下一页读取。';
      } catch (error) { status.textContent = errorMessage(error); open.disabled = false; back.disabled = !history.length; next.disabled = !page || page.next_offset == null; }
    }
    open.addEventListener('click', () => read(0)); back.addEventListener('click', () => read(history.pop(), 'back')); next.addEventListener('click', () => read(page.next_offset, 'next'));
    wrap.addEventListener('click', () => { content.classList.toggle('wrap'); wrap.setAttribute('aria-pressed', String(content.classList.contains('wrap'))); });
    const buttons = node('div'); buttons.append(back, next, wrap); tools.append(position, buttons); card.append(open, content, tools, status);
    if (autoOpen) read(0); return card;
  }
  async function showProgram(item) {
    const generation = openDrawer('程序 ' + short(item.execution_id || item.request_id, 26), 'PROGRAM & RECEIPT');
    drawerSection().append(node('p', '正在读取程序与回执…', 'data-hint'));
    try {
      const result = await api('/api/programs/' + encodeURIComponent(item.execution_id || 'request:' + item.request_id), {actor: item.actor_id});
      if (generation !== state.drawerGeneration) return;
      $('drawer-body').replaceChildren(); const program = result.program || item;
      const heading = drawerSection('执行记录'), list = node('dl', null, 'detail-facts');
      facts(list, [['执行 ID', program.execution_id], ['请求 ID', program.request_id], ['参与者', program.actor_id], ['状态', label(program.status)], ['提交时间', time(program.submitted_at || program.accepted_at, true)], ['执行耗时', duration(num(program.duration_ms) === null ? null : program.duration_ms / 1000)], ['世界 epoch', program.world_epoch], ['运行时 epoch', program.runtime_epoch]], 'detail-facts'); heading.append(list);
      if (program.execution_id) {
        const jumpBtn = node('button', '在事件时间线检索该执行 ID ↗', 'button button-secondary');
        jumpBtn.type = 'button'; jumpBtn.style.marginTop = '10px';
        jumpBtn.addEventListener('click', () => {
          closeDrawer();
          state.eventPreset = 'all';
          syncEventPresetButtons();
          const qInput = document.querySelector('#events-filter input[name="q"]');
          if (qInput) qInput.value = program.execution_id;
          state.pages.events.filters = formFilters('events');
          location.hash = 'events';
          loadPage('events', {reset: true});
        });
        heading.append(jumpBtn);
      }
      const receipts = drawerSection('程序回执');
      const receipt = obj(result.receipt), error = receipt.error || program.error;
      if (error) receipts.append(node('p', typeof error === 'string' ? error : error.message || jsonText(error), 'detail-summary'));
      else receipts.append(node('p', '回执状态：' + label(program.status) + '。执行完成不代表任务目标已经达成。', 'detail-summary'));
      const hashes = [...new Set([...collectHashes(result.source_refs), ...collectHashes(program.source_ref)])];
      if (hashes.length) { const sources = drawerSection('保存的源码'); hashes.forEach((hash, index) => sources.append(artifactCard(hash, '源码 ' + (index + 1), generation, index === 0))); }
      receipts.append(rawDetails(receipt, '原始回执、执行前后观察与清理结果'));
      const events = drawerSection('关联事件'), feed = node('div', null, 'detail-events');
      for (const event of arr(result.events)) { const row = node('div', null, 'detail-event'); row.tabIndex = 0; row.setAttribute('role', 'button'); row.append(node('strong', eventName(event)), node('span', '#' + event.event_seq + ' · ' + time(event.received_at))); clickable(row, () => showEvent(event)); feed.append(row); }
      events.append(feed); if (!feed.children.length) events.append(node('p', '暂无关联事件。', 'data-hint'));
      if (result.has_more_events) events.append(node('p', '关联事件超过本页上限，可按执行 ID 在事件时间线检索。', 'data-hint'));
    } catch (error) { if (generation === state.drawerGeneration) $('drawer-body').replaceChildren(node('p', errorMessage(error), 'data-hint')); }
  }
  function showJob(job) {
    openDrawer('后台任务 ' + short(job.job_id, 24), 'SUPERVISED BACKGROUND JOB');
    const section = drawerSection('最近已记录状态'), list = node('dl', null, 'detail-facts');
    facts(list, [['任务 ID', job.job_id], ['创建程序', job.execution_id], ['参与者', job.actor_id], ['记录状态', label(job.status)], ['开始时间', time(job.started_at, true)], ['结束时间', time(job.finished_at, true)], ['存活期限', duration(num(job.ttl_ms) === null ? null : job.ttl_ms / 1000)], ['取消原因', job.cancel_reason]], 'detail-facts'); section.append(list);
    drawerSection().append(node('p', '此视图反映最近的持久任务事件。「运行中」不等于实时存活保证，恢复后不自动重放任务。', 'detail-summary'));
    if (job.last_event_seq != null) drawerSection('关联证据').append(referenceButton({event_seq: job.last_event_seq}));
    drawerSection().append(rawDetails(job));
  }
  function referenceButton(ref) {
    const sequence = typeof ref === 'number' ? ref : obj(ref).event_seq;
    const hash = typeof ref === 'string' && /^[a-f0-9]{64}$/.test(ref) ? ref : obj(ref).sha256 || obj(ref).hash || obj(ref).artifact_sha256;
    const button = node('button', sequence != null ? '事件 #' + sequence + ' ↗' : hash ? '产物 ' + short(hash, 12) + ' ↗' : '证据引用', 'reference-button');
    button.type = 'button';
    button.addEventListener('click', () => {
      if (sequence != null) showEventById(sequence);
      else if (hash && /^[a-f0-9]{64}$/.test(hash)) { const generation = openDrawer('证据产物', 'IMMUTABLE ARTIFACT'); drawerSection().append(artifactCard(hash, '原始证据', generation, true)); }
      else toast('此引用没有可读取的事件号或 SHA256。');
    }); return button;
  }
  async function showReport() {
    const generation = openDrawer('已保存实验报告', 'REPORT · READ ONLY');
    const section = drawerSection(); section.append(node('p', '此处读取已保存的报告，不重新运行评估。字符偏移分页，未知值与报告限制保留原样。', 'data-hint'));
    const content = node('pre', '', 'artifact-content wrap'), controls = node('div', null, 'artifact-tools'), position = node('span');
    const back = node('button', '上一页', 'button button-secondary'), next = node('button', '下一页', 'button button-secondary'), buttons = node('div');
    back.type = 'button'; next.type = 'button';
    buttons.append(back, next); controls.append(position, buttons); section.append(content, controls);
    let page = null, history = [];
    async function read(offset, direction) {
      back.disabled = next.disabled = true; position.textContent = '正在读取…';
      try {
        const result = await api('/api/report', {format: 'markdown', offset, limit: 16000}); if (generation !== state.drawerGeneration) return;
        if (result.available === false) { content.textContent = '尚无已保存报告。'; position.textContent = '报告未就绪'; return; }
        if (direction === 'next' && page) history.push(page.offset);
        page = result; content.textContent = result.content; position.textContent = '字符偏移 ' + result.offset + ' · 文件 ' + bytes(result.size_bytes); back.disabled = !history.length; next.disabled = result.next_offset == null;
      } catch (error) { position.textContent = errorMessage(error); }
    }
    back.addEventListener('click', () => read(history.pop(), 'back')); next.addEventListener('click', () => read(page.next_offset, 'next')); read(0);
  }

  // ---- Page 10: Live Broadcast Deck (Zero-Rebuild Same-Origin Proxy) ------
  function postToViewer(agent, payload) {
    const frame = state.liveFrames.get(agent);
    if (!frame || !frame.contentWindow) return;
    try { frame.contentWindow.postMessage({ type: 'mc-viewer-ctrl', ...payload }, location.origin); } catch {}
  }
  function unmountLiveFrame(agent) {
    const frame = state.liveFrames.get(agent);
    if (!frame) return;
    try { frame.src = 'about:blank'; } catch {}
    frame.remove();
    state.liveFrames.delete(agent);
  }
  function syncSingleLiveFrame(agent) {
    if (!state.liveFrames.has(agent)) return;
    const isLiveView = state.view === 'live';
    const isFocus = agent === state.liveFocus;
    const payload = {
      paused: !isLiveView || (state.liveLayout === 'single' && !isFocus),
      isThumb: isLiveView && state.liveLayout === 'focus13' && !isFocus,
      cameraMode: state.liveCameraMode,
      quality: state.liveQuality,
      showHud: state.liveShowHud
    };
    if (isLiveView && state.livePendingInv.delete(agent)) payload.invOpen = true;
    postToViewer(agent, payload);
  }
  function mountLiveFrame(agent, isThumb) {
    if (state.liveFrames.has(agent)) return state.liveFrames.get(agent);
    const entry = state.liveCards.get(agent);
    if (!entry) return null;
    const q = new URLSearchParams();
    if (state.run) q.set('run', state.run);
    q.set('quality', state.liveQuality);
    q.set('mode', state.liveCameraMode);
    if (isThumb) q.set('thumb', '1');
    if (!state.liveShowHud) q.set('hud', '0');
    const frame = document.createElement('iframe');
    frame.className = 'live-frame';
    frame.referrerPolicy = 'no-referrer';
    frame.setAttribute('sandbox', 'allow-scripts allow-same-origin');
    frame.title = agent + ' 实时三维视角与原版 HUD';
    frame.addEventListener('load', () => syncSingleLiveFrame(agent));
    frame.src = '/viewer-proxy/' + encodeURIComponent(agent) + '/?' + q.toString();
    state.liveFrames.set(agent, frame);
    entry.card.append(frame);
    return frame;
  }
  function clearLiveDeck() {
    if (state.liveLeaveTimer) { clearTimeout(state.liveLeaveTimer); state.liveLeaveTimer = null; }
    for (const agent of [...state.liveFrames.keys()]) unmountLiveFrame(agent);
    state.liveCards.clear();
    state.liveCardMeta.clear();
    state.livePendingInv.clear();
    state.liveMountedSig = '';
  }
  function syncLiveLayoutAndFrames() {
    const stage = $('live-grid');
    if (!stage) return;
    const isLiveView = state.view === 'live';
    stage.dataset.layout = state.liveLayout;
    document.querySelectorAll('[data-live-layout]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(btn.dataset.liveLayout === state.liveLayout));
    });
    document.querySelectorAll('.live-agent-pill').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.agent === state.liveFocus);
    });
    if (isLiveView) {
      if (state.liveLeaveTimer) { clearTimeout(state.liveLeaveTimer); state.liveLeaveTimer = null; }
      for (const [agent, entry] of state.liveCards.entries()) {
        const isFocus = agent === state.liveFocus;
        entry.card.classList.toggle('is-focus', isFocus);
        const shouldMount = state.liveLayout !== 'single' || isFocus;
        const isThumb = state.liveLayout === 'focus13' && !isFocus;
        if (shouldMount) {
          mountLiveFrame(agent, isThumb);
          postToViewer(agent, {
            paused: false,
            isThumb,
            cameraMode: state.liveCameraMode,
            quality: state.liveQuality,
            showHud: state.liveShowHud
          });
        } else {
          unmountLiveFrame(agent);
        }
      }
    } else {
      for (const [agent, entry] of state.liveCards.entries()) {
        entry.card.classList.toggle('is-focus', agent === state.liveFocus);
        postToViewer(agent, { paused: true });
      }
      if (state.liveFrames.size && !state.liveLeaveTimer) {
        state.liveLeaveTimer = setTimeout(() => {
          state.liveLeaveTimer = null;
          if (state.view !== 'live') {
            for (const agent of [...state.liveFrames.keys()]) unmountLiveFrame(agent);
          }
        }, 15000);
      }
    }
  }
  function updateLiveHudPills() {
    const players = obj(state.liveHud?.players);
    for (const [agent, el] of state.liveCardMeta.entries()) {
      const h = players[agent];
      if (!h || !h.available) { el.textContent = '等待快照'; continue; }
      const parts = [];
      if (num(h.health) !== null) parts.push('❤' + Math.round(h.health));
      if (num(h.food) !== null) parts.push('🍖' + Math.round(h.food));
      if (h.position && num(h.position.x) !== null) parts.push(Math.round(h.position.x) + ',' + Math.round(h.position.y) + ',' + Math.round(h.position.z));
      el.textContent = parts.join(' · ') || '在线';
    }
    document.querySelectorAll('.live-agent-pill').forEach(btn => {
      const h = players[btn.dataset.agent];
      const sm = btn.querySelector('small');
      if (sm && h && h.available && num(h.health) !== null) sm.textContent = '❤' + Math.round(h.health);
    });
  }

  function renderLive() {
    const grid = $('live-grid'), note = $('live-note'), tunnelBody = $('live-tunnel-body'), pills = $('live-agent-pills');
    if (!grid) return;
    const ports = Object.entries(obj(state.status.viewers));
    const validPorts = ports.filter(([, port]) => {
      const parsed = Number(port);
      return Number.isInteger(parsed) && parsed >= 1024 && parsed <= 65535;
    });
    const toolbar = $('live-toolbar');
    if (!validPorts.length) {
      if (toolbar) toolbar.hidden = true;
      clearLiveDeck();
      grid.replaceChildren();
      if (note) note.textContent = '当前 run 未开启实时视角端口（推荐使用服务端只读 3D 世界地形图）。';
      const jumpCard = node('div', null, 'live-card');
      jumpCard.style.padding = '18px';
      const jumpBtn = node('button', '前往 3D 世界地图（服务端只读渲染） →', 'button button-primary');
      jumpBtn.type = 'button';
      jumpBtn.addEventListener('click', () => { fig.tab = 'world'; location.hash = 'figures'; });
      jumpCard.append(jumpBtn);
      grid.append(jumpCard);
      return;
    }
    if (toolbar) toolbar.hidden = false;
    const myPort = location.port || '34100';
    if (note) note.textContent = '同源低延迟代理已启用：远程仅需转发工作台单端口 (-L ' + myPort + ':127.0.0.1:' + myPort + ') 即可观看全部视角（点击展开详情）';
    if (tunnelBody) {
      const directTunnels = validPorts.map(([a, p]) => a + ':' + Number(p)).join('  ');
      tunnelBody.textContent = '单端口 SSH 隧道示例：ssh -N -L ' + myPort + ':127.0.0.1:' + myPort + ' <user>@<server>\n底层本地容器端口（由工作台同源代理自动桥接 WS+HTTP）：' + directTunnels;
    }
    const agents = validPorts.map(([agent]) => agent);
    if (!agents.includes(state.liveFocus)) state.liveFocus = agents[0];

    const mountSig = state.run + '|' + JSON.stringify(validPorts);
    if (state.liveMountedSig === mountSig && state.liveCards.size === validPorts.length) {
      syncLiveLayoutAndFrames();
      updateLiveHudPills();
      return;
    }
    clearLiveDeck();
    state.liveMountedSig = mountSig;
    grid.replaceChildren();
    if (pills) {
      pills.replaceChildren();
      for (const [agent] of validPorts) {
        const btn = node('button', null, 'live-agent-pill' + (agent === state.liveFocus ? ' active' : ''));
        btn.type = 'button'; btn.dataset.agent = agent;
        const img = document.createElement('img'); img.src = '/figure-assets/avatar_' + playerIndex(agent) + '.png'; img.alt = '';
        btn.append(img, node('span', agent), node('small', ''));
        btn.addEventListener('click', () => {
          state.liveFocus = agent;
          if (state.liveLayout === 'grid22') state.liveLayout = 'focus13';
          syncLiveLayoutAndFrames();
        });
        pills.append(btn);
      }
    }

    for (const [agent] of validPorts) {
      const q = new URLSearchParams();
      if (state.run) q.set('run', state.run);
      q.set('quality', state.liveQuality);
      q.set('mode', state.liveCameraMode);
      const proxySrc = '/viewer-proxy/' + encodeURIComponent(agent) + '/?' + q.toString();

      const card = node('div', null, 'live-card' + (agent === state.liveFocus ? ' is-focus' : ''));
      const head = node('div', null, 'live-head');
      const meta = node('div', null, 'live-card-meta');
      const hudPill = node('span', '加载中', 'live-hud-pill');
      meta.append(actorAvatar(agent), node('strong', agent), hudPill);
      state.liveCardMeta.set(agent, hudPill);

      const actions = node('div', null, 'live-head-actions');
      const focusBtn = node('button', '放大', 'live-mini-btn'); focusBtn.type = 'button';
      focusBtn.addEventListener('click', () => {
        state.liveFocus = agent;
        state.liveLayout = state.liveLayout === 'single' ? 'grid22' : 'single';
        syncLiveLayoutAndFrames();
      });
      const invBtn = node('button', '背包', 'live-mini-btn'); invBtn.type = 'button';
      invBtn.addEventListener('click', () => {
        if (!state.liveFrames.has(agent)) {
          state.livePendingInv.add(agent);
          state.liveFocus = agent;
          syncLiveLayoutAndFrames();
          return;
        }
        postToViewer(agent, { invOpen: true });
      });
      const openLink = node('a', '新标签 ↗', 'live-link');
      openLink.href = proxySrc; openLink.target = '_blank'; openLink.rel = 'noopener noreferrer';
      actions.append(focusBtn, invBtn, openLink);
      head.append(meta, actions);

      card.append(head);
      state.liveCards.set(agent, { card, proxySrc });
      grid.append(card);
    }
    syncLiveLayoutAndFrames();
    updateLiveHudPills();
  }

  // ---- Page 9: Paper-figure gallery + Reusable 3D World Map ---------------
  const FIG_COLORS = ['#4f74b8', '#d97a26', '#2f8f63', '#a83f9b'];
  const FIG_DIMENSIONS = [['overworld', 'Overworld'], ['nether', 'Nether'], ['stronghold', 'Stronghold'], ['end', 'The End']];
  const FIG_MILESTONES = [
    ['nether_portal', 'Nether portal', 'nether_portal'],
    ['nether_fortress', 'Fortress', 'nether_fortress'],
    ['stronghold', 'Stronghold located', 'stronghold'],
    ['the_end', 'Into the End', 'the_end'],
    ['ten_crystals', 'Last crystal', 'ten_crystals'],
    ['ender_dragon', 'Dragon defeated', 'ender_dragon']
  ];
  const FIG_BEHAVIORS = [['warnings', '提醒队友'], ['rescues', '物品救援'], ['shared_chests', '共享箱子'], ['lessons', '经验与提示'], ['coordinates', '精确坐标']];
  const FIG_PRECISION = {source_time: '日志时间', advancement_criteria: '成就时间', snapshot_observation_upper_bound: '快照上界', baseline: '起始前已达成', player_program_observation: '玩家程序观测'};
  const FIG_ASSETS = {
    stone_tools: 'stone_pickaxe.png', iron_tools: 'iron_pickaxe.png', bucket: 'bucket.png',
    flint_and_steel: 'flint_and_steel.png', nether_portal: 'obsidian.png', nether_fortress: 'nether_bricks.png',
    blaze_rods: 'blaze_rod.png', ender_pearls: 'ender_pearl.png', eyes_of_ender: 'ender_eye.png',
    stronghold: 'stone_bricks.png', the_end: 'end_stone.png', ten_crystals: 'end_crystal.png',
    ender_dragon: 'dragon_egg.png'
  };
  const fig = {data: null, loading: false, run: null, tab: 'timeline', playing: false, speed: 1, t: 0, generation: 0, timer: null, follow: true, chatAgent: 'all', playheadEl: null};
  const figTime = value => {
    const seconds = num(value);
    if (seconds === null) return '—';
    const total = Math.max(0, Math.floor(seconds));
    if (total >= 3600) return Math.floor(total / 3600) + 'h ' + String(Math.floor(total % 3600 / 60)).padStart(2, '0') + 'm';
    if (total >= 60) return Math.floor(total / 60) + 'm ' + String(total % 60).padStart(2, '0') + 's';
    return total + 's';
  };
  const figPlusTime = value => {
    const seconds = Math.max(0, Math.floor(num(value) || 0));
    return '+' + Math.floor(seconds / 3600) + 'h ' + String(Math.floor(seconds % 3600 / 60)).padStart(2, '0') + 'm ' + String(seconds % 60).padStart(2, '0') + 's';
  };
  const figDuration = () => Math.max(0, num(fig.data?.run?.duration_s) || 0);
  // Fixed smart time axis: NEVER produces duplicate "0 h, 1 h, 1 h" labels!
  const figAxis = value => {
    const seconds = Math.max(0, Math.round(num(value) || 0));
    const total = figDuration();
    if (total >= 3600 * 12) return (seconds / 3600).toFixed(0) + 'h';
    if (total >= 3600) {
      const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60);
      return h ? (m ? h + 'h' + String(m).padStart(2, '0') + 'm' : h + 'h') : (m + 'm');
    }
    if (total >= 300) return Math.round(seconds / 60) + 'm';
    return seconds + 's';
  };
  const figPct = value => Math.max(0, Math.min(100, (num(value) || 0) / Math.max(1, figDuration()) * 100));
  const figColor = agent => {
    const agents = arr(fig.data?.agents);
    const index = agents.findIndex(item => item.id === agent);
    return FIG_COLORS[(index < 0 ? playerIndex(agent) : index) % FIG_COLORS.length];
  };
  function figItem(key, size = 30, alt = null) {
    const file = FIG_ASSETS[key];
    if (!file) {
      const hand = node('span', '✋', 'fig-item-fallback');
      hand.style.width = size + 'px'; hand.style.height = size + 'px'; hand.style.fontSize = Math.round(size * 0.62) + 'px';
      return hand;
    }
    const image = document.createElement('img');
    image.className = 'fig-item'; image.src = '/figure-assets/' + file;
    image.width = size; image.height = size; image.alt = alt || key; image.decoding = 'async';
    return image;
  }
  function figAvatar(agent, size = 30) {
    const agents = arr(fig.data?.agents);
    const index = agents.findIndex(item => item.id === agent);
    const idx = index >= 0 ? index % 4 : playerIndex(agent);
    const ring = node('span', null, 'fig-avatar-ring');
    ring.style.borderColor = figColor(agent);
    ring.style.width = (size + 8) + 'px'; ring.style.height = (size + 8) + 'px';
    const image = document.createElement('img');
    image.className = 'fig-avatar-img'; image.src = '/figure-assets/avatar_' + idx + '.png';
    image.width = size; image.height = size; image.alt = agent + ' avatar';
    ring.append(image); return ring;
  }
  function figHead(kicker, title, caption) {
    const header = node('div', null, 'fig-head');
    header.append(node('div', kicker, 'fig-kicker'), node('h3', title, 'fig-title'), node('p', caption, 'fig-caption'));
    return header;
  }
  function figCaption(text) { return node('p', text, 'fig-footnote'); }
  function figEmpty(title, description) {
    const wrap = node('div', null, 'fig-empty');
    wrap.append(node('strong', title), node('p', description)); return wrap;
  }
  function figLegend(items) {
    const legend = $('fig-legend');
    if (!legend) return;
    legend.replaceChildren();
    for (const item of items) {
      if (!item) continue;
      const span = node('span');
      const swatch = node('i');
      const shape = item[2] || 'dot';
      if (shape === 'diamond') {
        swatch.style.background = '#fffaf0'; swatch.style.border = '2px solid ' + item[1];
        swatch.style.borderRadius = '0'; swatch.style.transform = 'rotate(45deg)';
      } else if (shape === 'tick') {
        swatch.style.width = '3px'; swatch.style.height = '12px'; swatch.style.borderRadius = '0'; swatch.style.background = item[1];
      } else if (shape === 'dash') {
        swatch.style.width = '0'; swatch.style.height = '12px'; swatch.style.borderLeft = '2px dashed ' + item[1]; swatch.style.background = 'transparent';
      } else {
        swatch.style.background = item[1];
      }
      span.append(swatch, node('span', item[0]));
      legend.append(span);
    }
  }
  function figPlayersLegend(agents) {
    const legend = $('fig-legend');
    if (!legend) return;
    legend.replaceChildren();
    legend.append(node('span', '首次到达的玩家', 'fig-legend-title'));
    for (const agent of agents) {
      const item = node('span', null, 'fig-legend-player');
      item.append(figAvatar(agent.id, 20), node('span', agent.id));
      item.style.color = agent.color || figColor(agent.id);
      legend.append(item);
    }
  }
  function figDetail(title, rows, evidenceSeq) {
    const detail = $('fig-detail');
    if (!detail) return;
    detail.hidden = false; detail.replaceChildren();
    const card = node('div', null, 'fig-detail-card');
    card.append(node('strong', title));
    for (const row of rows) if (row) card.append(node('p', row));
    const actions = node('div', null, 'fig-detail-actions');
    if (evidenceSeq != null) {
      const open = node('button', '打开证据事件 #' + evidenceSeq, 'button button-secondary');
      open.type = 'button'; open.addEventListener('click', () => showEventById(evidenceSeq)); actions.append(open);
    }
    const close = node('button', '关闭', 'button button-secondary');
    close.type = 'button'; close.addEventListener('click', () => { detail.hidden = true; }); actions.append(close);
    card.append(actions); detail.append(card);
  }
  function figBandGradient() {
    const bands = arr(fig.data?.dimension_bands);
    const colors = {overworld: '#f1f7ec', nether: '#fbefe6', stronghold: '#eef2f8', end: '#f5eefa'};
    if (!bands.length) return '#f8f5ee';
    const stops = [];
    for (const band of bands) {
      const color = colors[band.key] || '#f8f5ee';
      stops.push(color + ' ' + figPct(band.start) + '%', color + ' ' + figPct(band.end) + '%');
    }
    return 'linear-gradient(to right, ' + stops.join(', ') + ')';
  }
  function figUpdate() {
    if (!fig.data) return;
    const duration = figDuration();
    const clock = $('fig-clock'), seek = $('fig-seek');
    if (clock) clock.textContent = figTime(fig.t) + ' / ' + figTime(duration);
    if (seek) { seek.max = String(Math.max(0.01, duration)); seek.value = String(Math.max(0, Math.min(duration, fig.t))); }
    document.querySelectorAll('[data-fig-t]').forEach(element => {
      const moment = Number(element.dataset.figT);
      element.classList.toggle('future', Number.isFinite(moment) && moment > fig.t + 1e-6);
    });
    document.querySelectorAll('[data-chat-t]').forEach(element => {
      const moment = Number(element.dataset.chatT);
      element.classList.toggle('future', Number.isFinite(moment) && moment > fig.t + 1e-6);
    });
    document.querySelectorAll('[data-stage-key]').forEach(card => {
      const moment = Number(card.dataset.stageT);
      card.classList.toggle('reached', card.dataset.stageState === 'reached' && (!Number.isFinite(moment) || moment <= fig.t + 1e-6));
    });
    if (fig.playheadEl) fig.playheadEl.style.left = figPct(fig.t) + '%';
    document.querySelectorAll('[data-guide-t]').forEach(guide => {
      guide.classList.toggle('future', Number(guide.dataset.guideT) > fig.t);
    });
  }
  function figStop() {
    fig.playing = false;
    if (fig.timer) clearInterval(fig.timer);
    fig.timer = null;
    const button = $('fig-play'); if (button) button.textContent = '▶';
  }
  function figStart() {
    if (!fig.data) return;
    const duration = figDuration();
    if (duration <= 0) return;
    if (fig.t >= duration - 0.001) fig.t = 0;
    fig.playing = true; fig.follow = false;
    const follow = $('fig-follow'); if (follow) follow.checked = false;
    const started = performance.now(), begin = fig.t, rate = Math.max(0.5, duration / 30) * (fig.speed || 1);
    if (fig.timer) clearInterval(fig.timer);
    fig.timer = setInterval(() => {
      fig.t = Math.min(duration, begin + (performance.now() - started) / 1000 * rate);
      figUpdate();
      if (fig.t >= duration) figStop();
    }, 80);
    const button = $('fig-play'); if (button) button.textContent = '⏸';
  }
  function figJumpNextMilestone() {
    if (!fig.data) return;
    const times = arr(fig.data.stages).filter(s => s.t != null).map(s => Number(s.t)).sort((a, b) => a - b);
    if (!times.length) { toast('尚无已达成的里程碑'); return; }
    const next = times.find(t => t > fig.t + 1) ?? times[0];
    figStop(); fig.follow = false; if ($('fig-follow')) $('fig-follow').checked = false;
    fig.t = next; figUpdate();
  }
  async function loadFigures() {
    if (fig.loading) return;
    const generation = ++fig.generation;
    const run = state.run;
    fig.loading = true;
    try {
      const data = await api('/api/figures');
      if (generation !== fig.generation || run !== state.run) return;
      const sameRun = fig.run === run;
      fig.data = data; fig.run = run;
      if (!sameRun || fig.follow) fig.t = figDuration();
      fig.t = Math.max(0, Math.min(fig.t, figDuration()));
      if (state.view === 'figures') renderFigures();
      if (state.view === 'overview') renderOverviewStages();
      if (state.view === 'evidence') renderEvaluation();
      if (state.view === 'live' && state.liveMapOpen) renderLiveMapDock();
    } catch (error) {
      if (generation === fig.generation) { fig.data = null; if (state.view === 'figures') renderFigures(error); }
    } finally {
      if (generation === fig.generation) fig.loading = false;
    }
  }
  function renderFigures(error) {
    document.querySelectorAll('[data-fig-tab]').forEach(button => {
      button.classList.toggle('active', button.dataset.figTab === fig.tab);
      button.setAttribute('aria-selected', String(button.dataset.figTab === fig.tab));
    });
    const body = $('fig-body'), meta = $('fig-meta'), status = $('fig-status'), notes = $('fig-notes');
    const controls = document.querySelector('.fig-controls');
    if (controls) controls.hidden = !fig.data || fig.tab === 'world';
    if (notes) notes.textContent = '';
    fig.playheadEl = null;
    if (error || !fig.data) {
      if (status) status.textContent = '无数据';
      if (meta) meta.textContent = error ? ('读取失败：' + errorMessage(error)) : '正在读取图表数据…';
      if (body) body.replaceChildren(figEmpty('暂无可绘制的图表数据', error ? errorMessage(error) : '当前 run 没有可用的账本或服务端证据。'));
      if (notes) notes.textContent = '图表只读取本机 run 目录，不连接外部服务。';
      return;
    }
    const data = fig.data, run = obj(data.run), agents = arr(data.agents);
    if (status) status.textContent = label(run.status);
    if (meta) meta.textContent = [run.name || run.id, label(run.task), label(run.profile), figTime(figDuration()), number(run.event_count) + ' 事件', agents.length + ' 玩家'].filter(Boolean).join('  ·  ');
    const seek = $('fig-seek'), follow = $('fig-follow');
    if (seek) seek.max = String(Math.max(0.01, figDuration()));
    if (follow) follow.checked = fig.follow;
    if (body) body.replaceChildren();
    if (fig.tab === 'timeline') renderFigTimeline();
    else if (fig.tab === 'progress') renderFigProgress();
    else if (fig.tab === 'chat') renderFigChat();
    else if (fig.tab === 'dragon') renderFigDragon();
    else if (fig.tab === 'world') renderFigWorld();
    else renderFigBehavior();
    const omitted = obj(data.omitted);
    const omittedText = Object.entries(omitted).filter(([, value]) => (num(value) || 0) > 0).map(([key, value]) => key + ' 省略 ' + number(value)).join('，');
    if (notes) notes.textContent = omittedText ? ('数据边界：' + omittedText) : '';
    figUpdate();
  }

  function renderFigTimeline() {
    const body = $('fig-body'), data = fig.data;
    if (!body) return;
    const agents = arr(data.agents), duration = figDuration();
    const gradient = figBandGradient();
    const timeline = node('div', null, 'fig-timeline');
    timeline.append(figHead('FIG. 3 · THE WHOLE RUN', '整个运行：每一位玩家的活动', '圆点 = 游戏聊天 · 菱形 = 成就 · 红色刻度 = 死亡 · 浅蓝柱 = 每时段程序数 · 橙色虚线 = 服务器重启 · 点击标记查看证据'));

    // Staggered anti-overlap layout for milestone chips
    const stages = Object.fromEntries(arr(data.stages).map(stage => [stage.key, stage]));
    const milestones = FIG_MILESTONES.map(([key, text, iconKey]) => ({key, text, iconKey, stage: stages[key]})).filter(item => item.stage && item.stage.t != null);
    const chosen = (milestones.length ? milestones : arr(data.stages).filter(stage => stage.t != null).slice(0, 6).map(stage => ({key: stage.key, text: stage.label, iconKey: stage.key, stage})))
      .sort((a, b) => (a.stage.t || 0) - (b.stage.t || 0));
    const laneEnds = [];
    const placed = chosen.map(item => {
      const pct = figPct(item.stage.t);
      let row = laneEnds.findIndex(endPct => pct - endPct >= 22);
      if (row === -1) { row = laneEnds.length; laneEnds.push(pct); }
      else laneEnds[row] = pct;
      return { ...item, pct, row };
    });
    const maxRow = placed.reduce((m, p) => Math.max(m, p.row), 0);
    const annoH = Math.max(96, 36 + (maxRow + 1) * 30);

    const grid = node('div', null, 'fig-web-grid');
    grid.style.gridTemplateRows = annoH + 'px repeat(' + Math.max(1, agents.length) + ', 64px) 84px 36px';
    const annoGutter = node('div', null, 'fig-web-gutter fig-web-anno-gutter'); annoGutter.style.height = annoH + 'px';
    grid.append(annoGutter);
    const annotation = node('div', null, 'fig-web-anno'); annotation.style.height = annoH + 'px'; annotation.style.background = gradient;
    for (const band of arr(data.dimension_bands)) {
      const bandLabel = node('span', (band.label || band.key).toUpperCase(), 'fig-band-label ' + (band.key || ''));
      bandLabel.style.left = figPct(band.start) + '%';
      annotation.append(bandLabel);
    }
    for (const item of placed) {
      const chip = node('div', null, 'fig-milestone');
      chip.style.left = item.pct + '%';
      chip.style.top = (28 + item.row * 30) + 'px';
      if (item.pct > 72) chip.classList.add('right');
      else if (item.pct < 24) chip.classList.add('left');
      chip.append(figItem(item.iconKey, 18), node('span', item.text), node('span', figPlusTime(item.stage.t), 'fig-milestone-time'));
      if (item.stage.evidence?.event_seq != null) {
        chip.style.cursor = 'pointer';
        chip.addEventListener('click', () => figDetail('阶段 · ' + item.text, [figPlusTime(item.stage.t) + ' · ' + (item.stage.agent || '未知玩家'), '来源：' + (item.stage.source || ''), '精度：' + (FIG_PRECISION[item.stage.precision] || item.stage.precision || '未知')], item.stage.evidence.event_seq));
      }
      annotation.append(chip);
    }
    grid.append(annotation);

    for (const agent of agents) {
      const color = agent.color || figColor(agent.id);
      const laneLabel = node('div', null, 'fig-web-lane-label');
      laneLabel.append(figAvatar(agent.id, 30));
      const text = node('div', null, 'fig-web-lane-text');
      const name = node('strong', agent.id); name.style.color = color;
      text.append(name, node('small', number(agent.programs) + ' programs · ' + number(agent.messages) + ' messages · ' + number(agent.deaths) + ' deaths'));
      laneLabel.append(text);
      const track = node('div', null, 'fig-web-lane-track'); track.style.background = gradient;
      for (const item of arr(data.chats).filter(entry => entry.agent === agent.id)) {
        const dot = node('button', null, 'fig-web-msg'); dot.type = 'button';
        dot.style.left = figPct(item.t) + '%'; dot.style.background = color;
        dot.title = 'message · ' + figPlusTime(item.t) + ' · ' + (item.text || '').slice(0, 160);
        dot.dataset.figT = String(item.t ?? '');
        dot.addEventListener('click', () => figDetail('聊天 · ' + agent.id, [figPlusTime(item.t) + ' · ' + agent.id, item.text || '', (item.labels || []).join(', ')], item.evidence?.event_seq));
        track.append(dot);
      }
      for (const item of arr(data.advancements).filter(entry => entry.agent === agent.id)) {
        const diamond = node('span', null, 'fig-web-adv');
        diamond.style.left = figPct(item.t) + '%'; diamond.style.borderColor = color;
        diamond.title = 'advancement · ' + (item.title || '') + ' · ' + figPlusTime(item.t);
        diamond.dataset.figT = String(item.t ?? '');
        diamond.addEventListener('click', () => figDetail('成就 · ' + agent.id, [figPlusTime(item.t) + ' · ' + (item.title || '')], item.evidence?.event_seq));
        track.append(diamond);
      }
      for (const item of arr(data.deaths).filter(entry => entry.agent === agent.id)) {
        const tick = node('span', null, 'fig-web-death');
        tick.style.left = figPct(item.t) + '%';
        tick.title = 'death · ' + figPlusTime(item.t) + ' · ' + (item.cause || '');
        tick.dataset.figT = String(item.t ?? '');
        tick.addEventListener('click', () => figDetail('死亡 · ' + agent.id, [figPlusTime(item.t) + ' · ' + agent.id, item.text || '', '原因：' + (item.cause || '未知')], item.evidence?.event_seq));
        track.append(tick);
      }
      grid.append(laneLabel, track);
    }

    grid.append(node('div', 'Programs', 'fig-web-gutter fig-web-hist-label'));
    const hist = node('div', null, 'fig-web-hist'); hist.style.background = gradient;
    const bars = node('div', null, 'fig-web-bars');
    const halfHourBins = duration >= 7200;
    const bins = halfHourBins ? Math.min(240, Math.max(4, Math.ceil(duration / 1800))) : Math.min(32, Math.max(6, Math.ceil(duration / 120)));
    const binSize = halfHourBins ? (Math.ceil(duration / 1800) <= 240 ? 1800 : duration / bins) : (Math.max(1, duration) / bins);
    const counts = Array.from({length: bins}, () => 0);
    for (const program of arr(data.programs)) counts[Math.min(bins - 1, Math.max(0, Math.floor((num(program.start) || 0) / Math.max(1, binSize))))] += 1;
    const maximum = Math.max(1, ...counts);
    for (const count of counts) {
      const bar = node('span', null, 'fig-web-bar');
      bar.style.height = Math.max(2, count / maximum * 100) + '%';
      bar.title = count + ' programs'; bars.append(bar);
    }
    hist.append(bars); grid.append(hist);

    grid.append(node('div', null, 'fig-web-gutter'));
    const axis = node('div', null, 'fig-web-axis');
    for (let index = 0; index <= 6; index += 1) axis.append(node('span', figAxis(duration * index / 6), 'fig-web-axis-label'));
    grid.append(axis);

    const overlay = node('div', null, 'fig-web-overlay');
    for (const item of placed) {
      const guide = node('div', null, 'fig-web-ms-guide'); guide.style.left = item.pct + '%'; overlay.append(guide);
    }
    for (const marker of arr(data.restarts)) {
      if (marker.kind === 'runtime_reset') continue;
      const guide = node('div', null, 'fig-web-guide'); guide.style.left = figPct(marker.t) + '%';
      guide.dataset.guideT = String(marker.t ?? ''); guide.title = marker.kind + ' @ ' + figTime(marker.t);
      overlay.append(guide);
    }
    const overlayLlm = $('fig-overlay-llm')?.checked;
    if (overlayLlm && state.llmHealth) {
      for (const comp of arr(state.llmHealth.compactions)) {
        const line = node('div', null, 'fig-web-compaction');
        line.style.left = figPct(comp.elapsed_s) + '%';
        line.title = '压缩 #' + comp.event_seq + ' (' + comp.actor_id + ') @ ' + figTime(comp.elapsed_s);
        overlay.append(line);
      }
    }
    const playhead = node('div', null, 'fig-web-playhead'); playhead.style.left = figPct(fig.t) + '%';
    overlay.append(playhead); grid.append(overlay); fig.playheadEl = playhead;
    timeline.append(grid, figCaption('图 3 | 每位玩家一条泳道；时间为相对首个程序；数据只来自服务端日志与世界快照。'));
    body.append(timeline);
    const leg = [['消息', '#4f74b8', 'dot'], ['成就', '#5f7680', 'diamond'], ['死亡', '#d05b5b', 'tick'], ['服务器重启', '#d9a441', 'dash']];
    if (overlayLlm) leg.push(['上下文压缩', '#8a4fff', 'dash']);
    figLegend(leg);
    figUpdate();
  }

  function renderFigProgress() {
    const body = $('fig-body'), data = fig.data; if (!body) return;
    const agents = arr(data.agents), wrap = node('div', null, 'fig-progress-layout'), left = node('div', null, 'fig-progress-agents');
    for (const agent of agents) {
      const card = node('div', null, 'fig-agent'), title = node('div', null, 'fig-agent-name');
      title.append(node('span', agent.id)); title.style.color = agent.color || figColor(agent.id);
      card.append(figAvatar(agent.id, 34), title, node('small', number(agent.programs) + ' programs · ' + number(agent.messages) + ' messages', ''));
      left.append(card);
    }
    const flow = node('div', null, 'fig-progress-flow');
    for (const [key, labelText] of FIG_DIMENSIONS) {
      const group = node('div', null, 'fig-dim-group ' + key), title = node('div', null, 'fig-dim-title');
      title.append(node('span', labelText.toUpperCase()), node('span', '→', 'fig-dim-arrow')); group.append(title);
      if (key === 'overworld') {
        const start = node('div', null, 'fig-start-node');
        start.append(node('span', '+0h 00m 00s', 'fig-start-time'), node('strong', 'Bare hands'), node('span', 'start', 'fig-start-caption'));
        group.append(start);
      }
      const row = node('div', null, 'fig-stage-row');
      for (const stage of arr(data.stages).filter(item => item.dimension === key)) {
        const card = node('div', null, 'fig-stage-card ' + stage.state);
        card.dataset.stageKey = stage.key; card.dataset.stageState = stage.state; card.dataset.stageT = stage.t == null ? '' : String(stage.t);
        card.append(figItem(stage.key, 30, stage.label));
        const text = node('div', null, 'fig-stage-text'); text.append(node('div', stage.label, 'fig-stage-name'));
        const meta = node('div', null, 'fig-stage-meta');
        if (stage.t != null) { const dot = node('span', null, 'fig-dot'); dot.style.background = stage.agent ? figColor(stage.agent) : '#b8b2a8'; meta.append(dot, node('span', figPlusTime(stage.t))); }
        else meta.append(node('span', stage.state === 'unavailable' ? '不可得' : (obj(data.run).running ? '待观测' : '未到达')));
        text.append(meta); card.append(text);
        if (stage.evidence?.event_seq != null) card.addEventListener('click', () => figDetail('阶段 · ' + stage.label, [stage.t == null ? '未观测' : (figPlusTime(stage.t) + ' · ' + (stage.agent || '未知玩家')), '来源：' + (stage.source || ''), '精度：' + (FIG_PRECISION[stage.precision] || stage.precision || '未知')], stage.evidence.event_seq));
        row.append(card);
      }
      group.append(row); flow.append(group);
    }
    wrap.append(left, flow);
    body.append(figHead('FIG. 1 / 4 · THE RUN, STEP BY STEP', '十三个依赖步骤', '按 Overworld → Nether → Stronghold → The End 分栏，自上而下为步骤顺序；点击步骤查看证据、时间与精度。'), wrap);
    if (arr(data.deaths).length) {
      const strip = node('div', null, 'fig-web-death-strip');
      strip.append(node('span', number(arr(data.deaths).length) + ' deaths', 'fig-death-label'));
      const track = node('div', null, 'fig-death-track');
      for (const death of arr(data.deaths)) { const tick = node('span', null, 'fig-web-death'); tick.style.left = figPct(death.t) + '%'; tick.title = 'death · ' + figPlusTime(death.t) + ' · ' + (death.cause || ''); track.append(tick); }
      strip.append(track);
      const axis = node('div', null, 'fig-death-axis');
      for (let index = 0; index <= 6; index += 1) axis.append(node('span', figAxis(figDuration() * index / 6)));
      strip.append(axis); body.append(strip);
    }
    figPlayersLegend(agents);
    body.append(figCaption('图 1/4 | 时间为到达该阶段的服务端证据时间；快照派生值为观测上界；十水晶结合服务端 DIM1 实体存档与玩家程序观测判定。'));
    figUpdate();
  }

  function renderFigChat() {
    const body = $('fig-body'), data = fig.data; if (!body) return;
    body.replaceChildren();
    const all = arr(data.chats).filter(item => fig.chatAgent === 'all' || item.agent === fig.chatAgent);
    const head = figHead('FIG. 5 / 6 / 8 / 14 · CHAT', '协作聊天回放', '论文用聊天片段展示分工、经验与救援；这里是本 run 的服务端聊天记录，可按玩家过滤并回放。');
    if (!all.length) { body.append(head, figEmpty('本 run 暂无可回放的服务器聊天', '论文图 5/6/8/14 依赖服务端聊天记录。')); figLegend([]); return; }
    const filters = node('div', null, 'fig-chat-filters');
    const addFilter = (id, text) => {
      const button = node('button', text, 'fig-chat-filter' + (fig.chatAgent === id ? ' active' : ''));
      button.type = 'button'; if (id !== 'all') button.style.color = figColor(id);
      button.addEventListener('click', () => { fig.chatAgent = id; renderFigChat(); }); filters.append(button);
    };
    addFilter('all', 'ALL'); for (const agent of arr(data.agents)) addFilter(agent.id, agent.id);
    const list = node('div', null, 'fig-chat-list');
    for (const item of all.slice().sort((a, b) => (a.t || 0) - (b.t || 0)).slice(-240)) {
      const row = node('div', null, 'fig-chat-row'); row.dataset.chatT = String(item.t ?? '');
      if (num(item.t) !== null && item.t > fig.t + 1e-6) row.classList.add('future');
      row.append(figAvatar(item.agent, 32));
      const main = node('div', null, 'fig-chat-main'), meta = node('div', null, 'fig-chat-meta');
      const name = node('strong', item.agent || 'unknown'); name.style.color = figColor(item.agent);
      meta.append(name, node('span', figPlusTime(item.t), 'fig-chat-time')); main.append(meta);
      const rawText = item.text || '', bubbleText = rawText.replace(/^[A-Za-z0-9_]{1,16}:\s*/, '') || rawText;
      const bubble = node('div', null, 'fig-chat-bubble'); appendWithCoords(bubble, bubbleText); main.append(bubble);
      if (arr(item.labels).length) { const chips = node('div', null, 'fig-chips'); for (const tag of item.labels) chips.append(node('span', tag, 'fig-chip')); main.append(chips); }
      if (item.evidence?.event_seq != null) { const open = node('button', '证据 #' + item.evidence.event_seq, 'fig-evidence-link'); open.type = 'button'; open.addEventListener('click', () => showEventById(item.evidence.event_seq)); main.append(open); }
      row.append(main); list.append(row);
    }
    body.append(head, filters, list);
    figLegend(arr(data.agents).map(agent => [agent.id, agent.color || figColor(agent.id)]));
    body.append(figCaption('图 5/6/8/14 | 消息文本与时间来自服务端日志；播放时超前的消息会淡化。'));
    figUpdate();
  }

  function figBars(container, title, entries, colors) {
    const card = node('div', null, 'fig-behavior-card'); card.append(node('h3', title));
    if (!entries.length) card.append(node('p', '暂无可统计的数据。', 'fig-footnote'));
    const maximum = Math.max(1, ...entries.map(entry => num(entry.total) || 0));
    for (const entry of entries) {
      const row = node('div', null, 'fig-bar-row'); row.append(node('span', entry.label, 'fig-bar-label'));
      const bar = node('div', null, 'fig-bar');
      for (const [name, count] of Object.entries(entry.parts || {})) {
        if (!count) continue;
        const segment = node('i'); segment.style.width = (count / maximum * 100) + '%'; segment.style.background = colors[name] || '#9aa0a8'; segment.title = name + ': ' + count; bar.append(segment);
      }
      row.append(bar, node('span', number(entry.total), 'fig-bar-num')); card.append(row);
    }
    container.append(card);
  }
  function renderFigBehavior() {
    const body = $('fig-body'), data = fig.data; if (!body) return;
    const agents = arr(data.agents), behavior = obj(data.behavior), death = obj(data.death_causes);
    const colors = Object.fromEntries(agents.map(agent => [agent.id, agent.color || figColor(agent.id)]));
    const grid = node('div', null, 'fig-two-col');
    const behaviorEntries = FIG_BEHAVIORS.map(([key, labelText]) => {
      const parts = {}; for (const agent of agents) parts[agent.id] = num(behavior.by_agent?.[agent.id]?.[key]) || 0;
      return {label: labelText, total: num(behavior.paper?.[key]) || 0, parts};
    });
    figBars(grid, '聊天行为 · messages matching patterns', behaviorEntries, colors);
    const causes = Object.entries(obj(death.causes)).sort((a, b) => (num(b[1]) || 0) - (num(a[1]) || 0)).slice(0, 10);
    const causeEntries = causes.map(([labelText, total]) => {
      const parts = {}; for (const agent of agents) parts[agent.id] = num(death.by_agent?.[agent.id]?.[labelText]) || 0;
      return {label: labelText, total, parts};
    });
    figBars(grid, '死亡原因 · from the server log', causeEntries, colors);
    body.append(figHead('FIG. 13 · TEAM BEHAVIOR', '行为与死因', '左：论文五类聊天行为的确定性近似规则（可多标签）；右：服务端日志中的死亡原因。规则是近似，不等同于意图判断。'), grid);
    const project = obj(behavior.project_labels);
    if (Object.keys(project).length) {
      const chips = node('div', null, 'fig-chips');
      for (const [name, count] of Object.entries(project)) chips.append(node('span', label(name) + ' × ' + number(count), 'fig-chip'));
      body.append(chips);
    }
    figLegend(agents.map(agent => [agent.id, agent.color || figColor(agent.id)]));
    body.append(figCaption('图 13 | 行为模式由本项目重新定义；死因来自规范化英文 Vanilla 死亡消息，原始日志保留。'));
    figUpdate();
  }

  function renderFigDragon() {
    const body = $('fig-body'), data = fig.data; if (!body) return;
    const dragon = obj(data.dragon);
    const head = figHead('FIG. 12 · THE END FIGHT', '末地战斗', '论文左图是十块水晶被谁、何时摧毁；右图是玩家程序读到的龙血变化。');
    if (!dragon.available) {
      const missing = node('div', null, 'fig-dragon-empty');
      const left = node('div', null, 'fig-dragon-panel'); left.append(node('h3', 'Ten crystals, destroyed from pillars of dirt'));
      const wheel = node('div', null, 'fig-crystal-wheel');
      const center = node('span', null, 'fig-crystal-center'); center.append(figItem('ender_dragon', 46)); wheel.append(center);
      for (let index = 0; index < 10; index += 1) {
        const angle = (index / 10) * Math.PI * 2 - Math.PI / 2;
        const slot = node('span', null, 'fig-crystal-slot');
        slot.style.left = (50 + Math.cos(angle) * 38) + '%'; slot.style.top = (50 + Math.sin(angle) * 38) + '%';
        slot.title = 'End crystal ' + (index + 1) + ' · awaiting observation'; slot.append(figItem('ten_crystals', 22)); wheel.append(slot);
      }
      left.append(wheel, node('p', '等待进入末地（DIM1）并观测水晶实体', 'fig-empty-note'));
      const right = node('div', null, 'fig-dragon-panel'); right.append(node('h3', "The dragon's health, as the players' programs read it"));
      const plot = node('div', null, 'fig-health-empty');
      const yAxis = node('div', null, 'fig-health-y'); for (const hp of [200, 150, 100, 50, 0]) yAxis.append(node('span', hp));
      const area = node('div', null, 'fig-health-area'); area.append(node('span', '等待末地龙血观测数据', 'fig-health-watermark'));
      plot.append(yAxis, area); right.append(plot, node('p', '需要玩家进入末地后的程序观测记录', 'fig-empty-note'));
      missing.append(left, right);
      body.append(head, missing, figCaption('图 12 | 服务端快照尚未出现末地水晶实体；龙血来自玩家程序观测，页面只显示现有证据，不伪造数据。'));
      figLegend([]); return;
    }
    const health = arr(dragon.health), crystals = arr(dragon.crystals), serverCrystals = arr(dragon.server_crystals);
    const wrap = node('div', null, 'fig-dragon-live');
    const left = node('div', null, 'fig-dragon-panel'); left.append(node('h3', 'Ten crystals, destroyed from pillars of dirt'));
    const wheel = node('div', null, 'fig-crystal-wheel');
    const center = node('span', null, 'fig-crystal-center'); center.append(figItem('ender_dragon', 46)); wheel.append(center);
    const latestCrystal = crystals.length ? crystals[crystals.length - 1] : null;
    const latestServer = serverCrystals.length ? serverCrystals[serverCrystals.length - 1] : null;
    const remaining = latestServer && Number.isFinite(Number(latestServer.count)) ? Math.max(0, Math.min(10, Number(latestServer.count)))
      : (latestCrystal && Number.isFinite(Number(latestCrystal.count)) ? Math.max(0, Math.min(10, Number(latestCrystal.count))) : null);
    for (let index = 0; index < 10; index += 1) {
      const angle = (index / 10) * Math.PI * 2 - Math.PI / 2;
      const slot = node('span', null, 'fig-crystal-slot');
      slot.style.left = (50 + Math.cos(angle) * 38) + '%'; slot.style.top = (50 + Math.sin(angle) * 38) + '%';
      if (remaining != null && index >= remaining) slot.classList.add('destroyed');
      slot.append(figItem('ten_crystals', 22)); wheel.append(slot);
    }
    left.append(wheel);
    left.append(node('p', latestServer ? 'Server save: ' + latestServer.count + '/10 End Crystals at ' + figPlusTime(latestServer.t) : (latestCrystal ? 'Player-observed: ' + latestCrystal.count + '/10' : 'No crystal count yet.'), 'fig-empty-note'));
    const right = node('div', null, 'fig-dragon-panel'); right.append(node('h3', "The dragon's health, as the players' programs read it"));
    const plot = node('div', null, 'fig-health-empty');
    const yAxis = node('div', null, 'fig-health-y'); for (const hp of [200, 150, 100, 50, 0]) yAxis.append(node('span', hp));
    const area = node('div', null, 'fig-health-area');
    const latestHealth = health.length ? health[health.length - 1] : null;
    if (!health.length) area.append(node('span', '等待末地龙血观测数据', 'fig-health-watermark'));
    for (const point of health) {
      const dot = node('span', null, 'fig-health-dot');
      const hp = Math.max(0, Math.min(200, Number(point.hp) || 0));
      dot.style.left = Math.max(0, Math.min(100, ((Number(point.t) || 0) / Math.max(1, Number(data.run?.duration_s) || 1)) * 100)) + '%';
      dot.style.bottom = (hp / 2) + '%';
      dot.title = (point.agent || 'unknown') + ' · ' + hp + ' HP · ' + figPlusTime(point.t);
      area.append(dot);
    }
    plot.append(yAxis, area);
    right.append(plot, node('p', latestHealth ? 'Latest observation: ' + latestHealth.hp + ' HP at ' + figPlusTime(latestHealth.t) : '等待玩家程序观测龙血记录。', 'fig-empty-note'));
    wrap.append(left, right);
    body.append(head, wrap, figCaption('图 12 | 左图数量由服务端存档的 End Crystal 实体确认；右图龙血是玩家程序读取值。'), figLegend([]));
  }

  // Reusable 3D World Map widget (used in #figures world tab AND #live right dock!)
  function mountWorld3D(container, world, { compact = false, initialView = null } = {}) {
    container.replaceChildren();
    if (!world || !world.available || !world.url) {
      container.append(figEmpty('没有可读取的服务端存档', '当前 run 没有 world_dir，或存档文件不可读。'));
      return;
    }
    const WORLD_DIMS = [['overworld', 'Overworld'], ['nether', 'Nether'], ['end', 'The End']];
    const dimLabel = key => (WORLD_DIMS.find(([id]) => id === key)?.[1] || key);
    const availableDims = new Set(arr(world.dimensions).length ? arr(world.dimensions) : ['overworld']);
    const card = node('div', null, 'fig-world-card');
    const dimBar = node('div', null, 'segmented fig-world-dims'); dimBar.setAttribute('role', 'tablist');
    const stage = node('div', null, 'fig-world-stage');
    const image = node('img', null, 'fig-world-image');
    const overlay = node('div', null, 'fig-world-avatars');
    const caption = node('p', world.caption || '只读存档地形图', 'fig-caption');
    const controls = node('div', null, 'fig-world-controls');
    const focusNote = node('p', '头像来自最新持久化位置快照；重叠玩家自动扇形展开防遮挡。', 'fig-world-hint');

    let showLandmarks = !compact;
    let view = initialView ? {
      dimension: initialView.dim || world.default_dimension || 'overworld',
      cx: initialView.x ?? null, cz: initialView.z ?? null,
      w: initialView.x != null ? 96 : null, d: initialView.z != null ? 96 : null,
      focus: null, full_world: false
    } : { dimension: world.default_dimension || 'overworld', cx: null, cz: null, w: null, d: null, focus: null, full_world: false };

    const withQuery = (url, extra) => String(url) + (String(url).includes('?') ? '&' : '?') + extra;
    function viewParams() {
      const params = { run: state.run, style: 'mesh', dimension: view.dimension };
      if (view.full_world) params.full_world = 1;
      else {
        if (view.cx != null) { params.cx = view.cx; params.cz = view.cz; }
        if (view.w != null) { params.w = view.w; params.d = view.d; }
      }
      if (view.focus) params.focus = view.focus;
      return params;
    }
    function imageUrl() {
      const parts = ['dimension=' + encodeURIComponent(view.dimension)];
      if (view.full_world) parts.push('full_world=1');
      else {
        if (view.cx != null && view.cz != null) parts.push('cx=' + view.cx, 'cz=' + view.cz);
        if (view.w != null || view.d != null) parts.push('w=' + (view.w || 160), 'd=' + (view.d || 160));
      }
      if (view.focus) parts.push('focus=' + encodeURIComponent(view.focus));
      return withQuery(world.url, parts.join('&'));
    }
    function syncDimButtons() {
      dimBar.querySelectorAll('[data-world-dim]').forEach(btn => {
        const active = btn.dataset.worldDim === view.dimension;
        btn.classList.toggle('active', active); btn.setAttribute('aria-pressed', String(active)); btn.setAttribute('aria-selected', String(active));
      });
    }
    function drawOverlays(metadata, players, landmarks, focus) {
      overlay.replaceChildren();
      const projection = metadata?.projection, c = projection?.camera;
      if (!projection || !c) return;
      const outW = Number(projection.output_size?.[0]) || 1024;
      const outH = Number(projection.output_size?.[1]) || 640;
      const eye = Number(projection.eye_height) || 1.62;
      const project = (x, y, z) => {
        const rel = [x - c.position[0], y - c.position[1], z - c.position[2]];
        const depth = rel[0] * c.forward[0] + rel[1] * c.forward[1] + rel[2] * c.forward[2];
        if (depth <= 0.05) return null;
        const xc = rel[0] * c.right[0] + rel[1] * c.right[1] + rel[2] * c.right[2];
        const yc = rel[0] * c.up[0] + rel[1] * c.up[1] + rel[2] * c.up[2];
        return { x: (c.center_x + c.focal * xc / depth) * (outW / projection.internal_size[0]), y: (c.center_y - c.focal * yc / depth) * (outH / projection.internal_size[1]), depth };
      };

      // Team landmarks overlay (from memory/team/*.md!)
      if (showLandmarks && view.dimension === 'overworld') {
        const placedLm = [];
        for (const lm of arr(landmarks).slice(0, 12)) {
          const pt = project(Number(lm.x), Number(lm.y ?? 66), Number(lm.z));
          if (!pt || pt.x < 10 || pt.x > outW - 10 || pt.y < 10 || pt.y > outH - 10) continue;
          if (placedLm.some(o => Math.hypot(o.x - pt.x, o.y - pt.y) < 62)) continue;
          placedLm.push(pt);
          const pin = node('button', lm.label, 'world-landmark-pin ' + (lm.kind || ''));
          pin.type = 'button';
          pin.style.left = (pt.x / outW * 100) + '%'; pin.style.top = (pt.y / outH * 100) + '%';
          pin.title = (lm.source_file || 'memory/team') + ': ' + (lm.snippet || '');
          pin.addEventListener('click', () => showView({ dimension: 'overworld', cx: Math.round(lm.x), cz: Math.round(lm.z), w: 96, d: 96, focus: null, full_world: false }, '地标局部视角：' + lm.label, '来源：memory/team/' + (lm.source_file || '')));
          overlay.append(pin);
        }
      }

      // Projected player avatars with anti-overlap radial fan-spread
      const visible = [];
      for (const player of arr(players)) {
        if (focus && player.agent_id !== focus) continue;
        const playerDim = player.dimension || 'overworld';
        if (playerDim !== view.dimension) continue;
        const pt = project(Number(player.x), Number(player.y) + eye, Number(player.z));
        if (!pt || pt.x < -20 || pt.x > outW + 20 || pt.y < -20 || pt.y > outH + 20) continue;
        visible.push({ player, playerDim, pt, dx: 0, dy: 0 });
      }
      // Spread closely stacked players radially (using visited set so clusters aren't mutated twice)
      const visited = new Set();
      for (let i = 0; i < visible.length; i++) {
        if (visited.has(i)) continue;
        const cluster = [i]; visited.add(i);
        for (let j = i + 1; j < visible.length; j++) {
          if (!visited.has(j) && Math.hypot(visible[i].pt.x - visible[j].pt.x, visible[i].pt.y - visible[j].pt.y) < 44) {
            cluster.push(j); visited.add(j);
          }
        }
        if (cluster.length > 1) {
          cluster.forEach((idx, k) => {
            const ang = (k / cluster.length) * Math.PI * 2 - Math.PI / 2;
            visible[idx].dx = Math.cos(ang) * 30; visible[idx].dy = Math.sin(ang) * 22;
          });
        }
      }
      for (const { player, playerDim, pt, dx, dy } of visible) {
        const idx = playerIndex(player.agent_id);
        const avatar = node('button', null, 'world-avatar'); avatar.type = 'button';
        avatar.style.left = ((pt.x + dx) / outW * 100) + '%'; avatar.style.top = ((pt.y + dy) / outH * 100) + '%';
        avatar.title = player.agent_id + ' · ' + dimLabel(playerDim) + ' · X=' + Math.round(player.x) + ' Y=' + Math.round(player.y) + ' Z=' + Math.round(player.z);
        const img = document.createElement('img');
        img.src = '/figure-assets/avatar_' + idx + '.png'; img.alt = player.agent_id;
        img.style.borderColor = PAPER_COLORS[idx];
        avatar.append(img, node('span', player.agent_id, 'world-avatar-label'));
        avatar.addEventListener('click', () => {
          showView({ dimension: playerDim, cx: Math.round(player.x), cz: Math.round(player.z), w: 96, d: 96, focus: player.agent_id, full_world: false },
            '以 ' + player.agent_id + ' (' + dimLabel(playerDim) + ') 位置 X=' + Math.round(player.x) + ' Z=' + Math.round(player.z) + ' 为中心的 96×96 3D 局部视图。',
            '位置来源：' + player.source + ' 事件 #' + player.event_seq);
        });
        overlay.append(avatar);
      }
    }

    const renderGen = state.generation;
    let cachedPlayers = null, lastMeta = null;
    const errorBox = node('div', null, 'fig-world-error'); errorBox.hidden = true;
    async function loadMarkers() {
      if (renderGen !== state.generation) return;
      errorBox.hidden = true; image.hidden = false;
      try {
        const [meta, players] = await Promise.all([
          api('/api/world-meta', viewParams()),
          cachedPlayers ? Promise.resolve(cachedPlayers) : api('/api/players', { run: state.run })
        ]);
        if (renderGen !== state.generation) return;
        cachedPlayers = players; lastMeta = meta;
        if (meta.metadata?.caption) caption.textContent = meta.metadata.caption;
        drawOverlays(meta.metadata || {}, players.players || [], meta.landmarks || [], view.focus);
      } catch { overlay.replaceChildren(); }
    }
    function showView(next, text, note) {
      view = { dimension: view.dimension, ...next };
      syncDimButtons(); errorBox.hidden = true; image.hidden = false; overlay.replaceChildren();
      image.src = imageUrl();
      if (text) caption.textContent = text;
      if (note) focusNote.textContent = note;
    }
    for (const [dimKey, dimText] of WORLD_DIMS) {
      const btn = node('button', dimText + (availableDims.has(dimKey) ? '' : ' (未生成)'), 'button button-secondary');
      btn.type = 'button'; btn.dataset.worldDim = dimKey; btn.setAttribute('role', 'tab');
      btn.addEventListener('click', () => showView({ dimension: dimKey, cx: null, cz: null, w: null, d: null, focus: null, full_world: false }, dimText + ' · 160×160 只读 3D 存档视图', '当前维度：' + dimText + ' · 全景 160×160'));
      dimBar.append(btn);
    }
    syncDimButtons();
    image.addEventListener('load', loadMarkers);
    image.addEventListener('error', () => {
      if (renderGen !== state.generation) return;
      image.hidden = true; overlay.replaceChildren();
      errorBox.replaceChildren(figEmpty(dimLabel(view.dimension) + ' 地形图暂不可用', '该维度尚未在服务器存档中生成。'));
      errorBox.hidden = false;
    });
    image.alt = 'Minecraft 存档多维度 3D 地形与玩家位置'; image.loading = 'lazy'; image.src = imageUrl();
    stage.append(image, overlay, errorBox);

    const allBtn = node('button', '全景 160×160', 'button button-secondary'); allBtn.type = 'button';
    allBtn.addEventListener('click', () => showView({ dimension: view.dimension, cx: null, cz: null, w: null, d: null, focus: null, full_world: false }, dimLabel(view.dimension) + ' · 全景 160×160', '全景 160×160'));
    const fullBtn = node('button', '全局视野', 'button button-secondary'); fullBtn.type = 'button';
    fullBtn.addEventListener('click', () => showView({ dimension: view.dimension, cx: null, cz: null, w: null, d: null, focus: null, full_world: true }, dimLabel(view.dimension) + ' · 全局探索视野', '全局存档包络视野'));
    const lmBtn = node('button', showLandmarks ? '地标: 开' : '地标: 关', 'button button-secondary'); lmBtn.type = 'button';
    lmBtn.addEventListener('click', () => {
      showLandmarks = !showLandmarks;
      lmBtn.textContent = showLandmarks ? '地标: 开' : '地标: 关';
      if (lastMeta && cachedPlayers) drawOverlays(lastMeta.metadata || {}, cachedPlayers.players || [], lastMeta.landmarks || [], view.focus);
    });
    controls.append(allBtn, fullBtn, lmBtn);

    api('/api/players', { run: state.run }).then(result => {
      if (renderGen !== state.generation) return;
      cachedPlayers = result;
      for (const player of arr(result.players)) {
        const playerDim = player.dimension || 'overworld';
        const button = node('button', player.agent_id + ' · ' + Math.round(player.x) + ',' + Math.round(player.z), 'button button-secondary');
        button.type = 'button';
        button.addEventListener('click', () => showView({ dimension: playerDim, cx: Math.round(player.x), cz: Math.round(player.z), w: 96, d: 96, focus: player.agent_id, full_world: false },
          '以 ' + player.agent_id + ' (' + dimLabel(playerDim) + ') 位置为中心的 96×96 3D 局部视图。',
          '位置来源：' + player.source + ' 事件 #' + player.event_seq));
        controls.append(button);
      }
    }).catch(() => {});

    card.append(dimBar, stage, controls, focusNote);
    if (!compact) card.append(caption);
    container.append(card);
  }

  function renderFigWorld() {
    const body = $('fig-body'), data = fig.data; if (!body) return;
    const head = figHead('SAVED WORLD · 3D MESH', '存档世界：多维度 3D 地形、玩家与团队地标', '支持 Overworld / Nether / The End 只读 3D 网格；自动提取团队记忆地标，重叠玩家扇形防遮挡。');
    const holder = node('div');
    const dl = state.worldDeepLink; state.worldDeepLink = null;
    mountWorld3D(holder, obj(data.world), { compact: false, initialView: dl });
    body.append(head, holder, figCaption('数据来源：服务端存档 region/、DIM-1/region、DIM1/region 与 memory/team 坐标；只读不修改世界。'));
    figLegend([]);
  }

  function renderLiveMapDock() {
    const dock = $('live-map-dock');
    if (!dock) return;
    if (!state.liveMapOpen) { dock.hidden = true; $('live-workspace')?.classList.remove('has-map'); return; }
    dock.hidden = false;
    $('live-workspace')?.classList.add('has-map');
    if (fig.data?.world) mountWorld3D(dock, obj(fig.data.world), { compact: true });
    else { dock.replaceChildren(node('p', '正在加载 3D 存档小地图…', 'data-hint')); loadFigures(); }
  }

  // ---- Navigation, Run Switching & Polling --------------------------------
  function syncEventPresetButtons() {
    document.querySelectorAll('[data-event-preset]').forEach(btn => {
      btn.setAttribute('aria-selected', String(btn.dataset.eventPreset === state.eventPreset));
    });
  }
  function navigate(rawHash) {
    const [rawView] = String(rawHash || 'overview').split('?');
    let view = rawView in VIEWS ? rawView : 'overview';
    const prevView = state.view;
    state.view = view;
    document.querySelectorAll('[data-panel]').forEach(panel => { panel.hidden = panel.dataset.panel !== view; });
    document.querySelectorAll('.nav-item').forEach(link => {
      const active = link.dataset.view === view;
      link.classList.toggle('active', active);
      if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    });
    $('page-title').textContent = VIEWS[view][0]; $('page-description').textContent = VIEWS[view][1];
    closeNavigation();
    if (view !== 'figures' && document.body.classList.contains('fig-focus')) setFigFocus(false);
    const pageIcon = $('page-icon');
    if (pageIcon) {
      pageIcon.style.backgroundImage = 'url(/ui-assets/' + (PAGE_ICONS[view] || 'map.png') + ')';
      pageIcon.classList.toggle('is-clock', view === 'events');
    }
    const info = runInfo();
    document.title = VIEWS[view][0] + ' · ' + (info.name || '实验') + ' · 实验观测台';

    // Pause hidden WebGL viewers when navigating away from #live!
    if (prevView === 'live' && view !== 'live') syncLiveLayoutAndFrames();

    if (view === 'overview') {
      if (!state.resourceLoaded) loadResources();
      if (!state.llmHealth) loadLlmHealth();
      if (!state.memoryIndex) loadMemory({ silent: true });
      if (!state.liveHud) loadLiveHud();
      if (!fig.data || fig.run !== state.run) loadFigures();
      requestAnimationFrame(drawResourceCharts);
    }
    if (view === 'events' && !state.pages.events.loaded) { state.pages.events.filters = formFilters('events'); loadPage('events', {reset: true}); }
    if (view === 'programs') { renderPrograms(); if (!state.pages[state.programTab].loaded) { state.pages[state.programTab].filters = formFilters(state.programTab); loadPage(state.programTab, {reset: true}); } }
    if (view === 'chat' && !state.pages.chat.loaded) { state.pages.chat.filters = formFilters('chat'); loadPage('chat', {reset: true}); }
    if (view === 'memory') { loadMemory(); }
    if (view === 'observer' && !state.pages.observer.loaded) loadPage('observer', {reset: true});
    if (view === 'evidence') { renderEvaluation(); loadReport(); if (!fig.data || fig.run !== state.run) loadFigures(); if (!state.memoryIndex) loadMemory({ silent: true }); if (!state.llmHealth) loadLlmHealth(); }
    if (view === 'resources') { if (!state.resourceLoaded) loadResources(); loadLlmHealth(); requestAnimationFrame(drawResourceCharts); }
    if (view === 'figures') { if (!fig.data || fig.run !== state.run) { state.figuresAt = Date.now(); loadFigures(); } else renderFigures(); }
    else figStop();
    if (view === 'live') { renderLive(); loadLiveHud(); if (state.liveMapOpen) renderLiveMapDock(); }
  }

  function closeNavigation() { $('sidebar').classList.remove('open'); $('nav-backdrop').hidden = true; $('nav-toggle').setAttribute('aria-expanded', 'false'); }

  async function changeRun(value) {
    state.generation++; state.run = value;
    state.overview = {}; state.status = {}; state.report = null; state.reportState = 'not_loaded'; state.reportSource = 'none';
    state.liveReportAt = 0; state.pendingControl = null;
    state.llmHealth = null; state.llmHealthAt = 0; state.liveHud = null; state.liveHudAt = 0;
    state.memoryIndex = null; state.memorySelected = null; state.memoryFile = null; state.memoryDiffMode = false;
    state.memoryPrevMeta = Object.create(null); state.memoryPrevContent = Object.create(null);
    state.pendingEvents = []; updatePendingEventsBtn();
    clearLiveDeck();
    const url = new URL(location.href); url.searchParams.set('run', value); history.replaceState(null, '', url);
    state.pages = Object.fromEntries(['events', 'programs', 'jobs', 'chat', 'observer'].map(key => [key, pageState()]));
    state.resourceItems = []; state.resourceCursor = null; state.resourceMore = false; state.resourceLoaded = false; state.resourceHistory = false;
    figStop(); fig.data = null; fig.run = null; state.stageLimit = 40;
    closeDrawer(); $('control-dialog').close(); $('error-banner').hidden = true;
    for (const form of document.querySelectorAll('.filter-bar')) form.reset();
    state.chatLabel = ''; state.memoryQuery = '';
    renderOverview(); renderEvents(); renderPrograms(); renderChat(); renderObserver(); renderResources(); renderEvaluation();
    await loadCore(); navigate(state.view); toast('已切换查看：' + (runInfo().name || value));
  }

  // Fixed refresh() loop (no dead-code else-if shadowing!)
  async function refresh() {
    await loadCore();
    const now = Date.now();
    if (state.view === 'events' && $('events-follow').checked) await loadPage('events', {refresh: true});
    else if (state.view === 'programs') await loadPage(state.programTab, {refresh: true});
    else if (state.view === 'chat' || state.view === 'observer') await loadPage(state.view, {refresh: true});
    else if (state.view === 'memory') await loadMemory({ silent: true });
    else if (state.view === 'live') await loadLiveHud();
    else if (state.view === 'overview' || state.view === 'resources') {
      await loadResources();
      if (now - state.llmHealthAt > 12000) await loadLlmHealth();
      if (state.view === 'overview' && now - state.liveHudAt > 10000) await loadLiveHud();
      if (runIsActive() && now - state.liveReportAt > 30000) await loadReport({refreshLive: true});
    } else if (state.view === 'evidence') {
      if (state.reportState === 'unavailable' || (runIsActive() && now - state.liveReportAt > 30000)) await loadReport({refreshLive: true});
    } else if (state.view === 'figures' && !fig.playing && now - state.figuresAt > 15000) {
      state.figuresAt = now; figStop(); await loadFigures();
    }
  }

  // ---- Operator Control Dialog (with safe stop confirmation guard) --------
  const COMMANDS = {
    pause: ['暂停推理', '提交暂停请求。页面刷新暂停与这个实验控制操作相互独立。'],
    freeze: ['冻结世界', '通过 Supervisor 的既有流程暂停实验并冻结服务器。'],
    resume: ['恢复运行', '请求恢复实验；不会由页面重新提交或重放程序。'],
    checkpoint: ['保存检查点', '请求保存检查点和世界存档。'],
    stop: ['停止实验', '请求有序停止整个实验。再次运行需要遵循显式恢复流程。']
  };
  function openControl() {
    const available = token && token !== '__TOKEN__' && state.status.supervisor_active === true;
    state.controlCommand = null; $('control-options').hidden = false; $('control-confirmation').hidden = true;
    $('control-target').textContent = (runInfo().name || state.run || '当前实验') + ' · ' + label(state.overview.status || state.status.status);
    for (const button of document.querySelectorAll('[data-command]')) button.disabled = !available;
    $('control-feedback').textContent = !token || token === '__TOKEN__' ? '当前页面没有有效操作者令牌，控制操作不可用。' : state.status.supervisor_active !== true ? 'Supervisor 当前不在线，无法执行控制。此页面仍可用于读取历史记录。' : '';
    updateControlFeedback(); $('control-dialog').showModal();
  }
  function chooseControl(command) {
    if (!COMMANDS[command]) return;
    state.controlCommand = command;
    $('control-options').hidden = true; $('control-confirmation').hidden = false;
    $('control-warning').textContent = '即将对「' + (runInfo().name || state.run) + '」执行「' + COMMANDS[command][0] + '」。' + COMMANDS[command][1];
    const isStop = command === 'stop';
    const guard = $('control-stop-guard'), check = $('control-stop-check');
    guard.hidden = !isStop; check.checked = false;
    $('control-confirm').textContent = '确认' + COMMANDS[command][0];
    $('control-confirm').disabled = isStop;
    // Focus safe Cancel action for destructive commands (accessibility guideline)
    (isStop ? $('control-cancel') : $('control-confirm')).focus();
  }
  async function submitControl() {
    const command = state.controlCommand; if (!command || !COMMANDS[command]) return;
    if (command === 'stop' && !$('control-stop-check').checked) return;
    const generation = state.generation; $('control-confirm').disabled = true;
    try {
      const result = await api('/api/control', {}, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Control-Token': token}, body: JSON.stringify({command, run: state.run || undefined})});
      if (generation !== state.generation) return;
      state.pendingControl = {id: result.control_id, command}; state.controlCommand = null;
      $('control-options').hidden = false; $('control-confirmation').hidden = true;
      $('control-feedback').textContent = '已入持久队列：' + COMMANDS[command][0] + '\n请求 ID：' + result.control_id + '\n已接收不等于已执行，等待 Supervisor 回执。';
      toast('请求已入队，等待 Supervisor 执行。'); await loadCore();
    } catch (error) { if (generation === state.generation) { $('control-feedback').textContent = '提交未被确认：' + errorMessage(error) + '\n请核对队列后再决定是否重试。'; $('control-confirm').disabled = false; } }
  }
  function updateControlFeedback() {
    if (!state.pendingControl) return;
    const control = arr(state.status.controls).find(value => value.control_id === state.pendingControl.id || value.id === state.pendingControl.id);
    if (!control) return;
    $('control-feedback').textContent = COMMANDS[state.pendingControl.command][0] + ' · ' + label(control.state || control.status) + '\n请求 ID：' + state.pendingControl.id + (control.result ? '\n执行回执：' + short(typeof control.result === 'string' ? control.result : jsonText(control.result), 500) : '\n等待 Supervisor 执行回执。');
  }

  function setFigFocus(focused) {
    document.body.classList.toggle('fig-focus', focused);
    const sp = $('fig-focus')?.querySelector('span');
    if (sp) sp.textContent = focused ? '退出专注' : '专注';
  }

  function setup() {
    document.querySelectorAll('[data-go]').forEach(button => button.addEventListener('click', () => { location.hash = button.dataset.go; }));
    window.addEventListener('hashchange', () => navigate(location.hash.slice(1)));
    $('run-select').addEventListener('change', event => changeRun(event.target.value));
    const narrow = () => window.matchMedia('(max-width: 980px)').matches;
    const setSidebarCollapsed = collapsed => {
      document.body.classList.toggle('sidebar-collapsed', collapsed);
      try { localStorage.setItem('mc-sidebar-collapsed', collapsed ? '1' : '0'); } catch {}
      $('nav-toggle').setAttribute('aria-expanded', String(!collapsed));
    };
    const closeNavDrawer = () => { $('sidebar').classList.remove('open'); $('nav-backdrop').hidden = true; $('nav-toggle').setAttribute('aria-expanded', 'false'); };
    $('nav-toggle').addEventListener('click', () => {
      if (narrow()) {
        const open = $('sidebar').classList.toggle('open');
        $('nav-backdrop').hidden = !open; $('nav-toggle').setAttribute('aria-expanded', String(open));
      } else setSidebarCollapsed(!document.body.classList.contains('sidebar-collapsed'));
    });
    if (!narrow()) {
      let saved = '0'; try { saved = localStorage.getItem('mc-sidebar-collapsed') || '0'; } catch {}
      setSidebarCollapsed(saved === '1');
    }
    window.addEventListener('resize', () => { if (!narrow()) closeNavDrawer(); });
    $('nav-backdrop').addEventListener('click', closeNavigation);
    $('poll-toggle').addEventListener('click', () => {
      state.poll = !state.poll; $('poll-toggle').setAttribute('aria-pressed', String(!state.poll));
      $('poll-toggle').querySelector('span').textContent = state.poll ? '暂停刷新' : '继续刷新';
      setConnection(state.poll ? 'online' : 'paused', state.poll ? '实时同步' : '刷新已暂停');
      if (state.poll) refresh();
    });
    $('refresh').addEventListener('click', refresh);
    $('error-dismiss').addEventListener('click', () => { $('error-banner').hidden = true; });
    $('hud-control').addEventListener('click', () => $('control-open').click());

    // Events presets & pending buffer
    document.querySelectorAll('[data-event-preset]').forEach(btn => btn.addEventListener('click', () => {
      state.eventPreset = btn.dataset.eventPreset;
      syncEventPresetButtons();
      state.pages.events.filters = formFilters('events');
      loadPage('events', {reset: true});
    }));
    $('events-pending-btn')?.addEventListener('click', flushPendingEvents);

    // Programs quick status filters
    const syncProgramQuickButtons = () => {
      const sel = document.querySelector('#programs-filter select[name="status"]');
      const val = sel ? sel.value : '';
      document.querySelectorAll('[data-program-quick]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.programQuick === val)));
    };
    document.querySelectorAll('[data-program-quick]').forEach(btn => btn.addEventListener('click', () => {
      const val = btn.dataset.programQuick;
      const sel = document.querySelector('#programs-filter select[name="status"]');
      if (sel) sel.value = val;
      syncProgramQuickButtons();
      state.pages[state.programTab].filters = formFilters(state.programTab);
      loadPage(state.programTab, {reset: true});
    }));

    // Chat order & label clear
    document.querySelectorAll('[data-chat-order]').forEach(btn => btn.addEventListener('click', () => {
      state.chatOrder = btn.dataset.chatOrder;
      document.querySelectorAll('[data-chat-order]').forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
      renderChat();
    }));
    $('chat-clear-label')?.addEventListener('click', () => {
      state.chatLabel = '';
      state.pages.chat.filters = formFilters('chat');
      loadPage('chat', {reset: true});
    });

    // Memory Explorer search, diff & copy
    $('memory-filter')?.addEventListener('submit', ev => {
      ev.preventDefault();
      state.memoryQuery = ($('mem-search')?.value || '').trim();
      loadMemory();
      if (state.memoryFile) renderMemoryReader(0);
    });
    $('mem-search-clear')?.addEventListener('click', () => {
      if ($('mem-search')) $('mem-search').value = '';
      state.memoryQuery = '';
      loadMemory();
      if (state.memoryFile) renderMemoryReader(0);
    });
    $('mem-diff-btn')?.addEventListener('click', () => {
      state.memoryDiffMode = !state.memoryDiffMode;
      renderMemoryReader(0);
    });
    $('mem-copy-btn')?.addEventListener('click', () => {
      if (!state.memoryFile) return;
      const p = state.memoryFile.display_path || state.memoryFile.path;
      if (navigator.clipboard?.writeText) navigator.clipboard.writeText(p).then(() => toast('已复制路径：' + p)).catch(() => toast(p));
      else toast(p);
    });

    // Evidence stage tabs
    document.querySelectorAll('[data-stage-tab]').forEach(btn => btn.addEventListener('click', () => {
      state.stageTab = btn.dataset.stageTab;
      document.querySelectorAll('[data-stage-tab]').forEach(b => b.setAttribute('aria-selected', String(b === btn)));
      renderEvaluation();
    }));

    // Observer filter & rolling notes
    document.querySelectorAll('[data-observer-filter]').forEach(btn => btn.addEventListener('click', () => {
      state.observerFilter = btn.dataset.observerFilter;
      document.querySelectorAll('[data-observer-filter]').forEach(b => b.setAttribute('aria-selected', String(b === btn)));
      renderObserver();
    }));
    $('observer-notes-btn')?.addEventListener('click', openObserverNotesDrawer);

    // Resources price mode toggle
    document.querySelectorAll('[data-price-mode]').forEach(btn => btn.addEventListener('click', () => {
      state.priceMode = btn.dataset.priceMode;
      document.querySelectorAll('[data-price-mode]').forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
      renderResources();
    }));

    // Figures controls
    $('fig-focus').addEventListener('click', () => setFigFocus(!document.body.classList.contains('fig-focus')));
    document.querySelectorAll('[data-fig-tab]').forEach(button => button.addEventListener('click', () => { fig.tab = button.dataset.figTab; renderFigures(); }));
    $('fig-play').addEventListener('click', () => { if (fig.playing) figStop(); else figStart(); });
    $('fig-speed')?.addEventListener('click', () => {
      const speeds = [1, 4, 16];
      fig.speed = speeds[(speeds.indexOf(fig.speed) + 1) % speeds.length];
      $('fig-speed').textContent = fig.speed + '×';
      if (fig.playing) figStart();
    });
    $('fig-next-ms')?.addEventListener('click', figJumpNextMilestone);
    $('fig-overlay-llm')?.addEventListener('change', () => {
      if ($('fig-overlay-llm').checked && !state.llmHealth) loadLlmHealth();
      if (fig.tab === 'timeline') renderFigTimeline();
    });
    $('fig-follow').addEventListener('change', event => { fig.follow = event.target.checked; if (fig.follow) { figStop(); fig.t = figDuration(); figUpdate(); } });
    $('fig-seek').addEventListener('input', event => { figStop(); fig.follow = false; $('fig-follow').checked = false; fig.t = Math.max(0, Math.min(figDuration(), Number(event.target.value) || 0)); figUpdate(); });

    // Live broadcast deck toolbar
    document.querySelectorAll('[data-live-layout]').forEach(btn => btn.addEventListener('click', () => {
      state.liveLayout = btn.dataset.liveLayout;
      syncLiveLayoutAndFrames();
    }));
    $('live-cam-all')?.addEventListener('click', () => {
      state.liveCameraMode = state.liveCameraMode === 'first' ? 'third' : 'first';
      const isThird = state.liveCameraMode === 'third';
      $('live-cam-all').textContent = isThird ? 'F5: 第三视角(锁定)' : 'F5: 第一视角';
      $('live-cam-all').classList.toggle('active', isThird);
      syncLiveLayoutAndFrames();
    });
    $('live-quality')?.addEventListener('change', ev => {
      state.liveQuality = ev.target.value;
      syncLiveLayoutAndFrames();
    });
    $('live-inv-btn')?.addEventListener('click', () => {
      postToViewer(state.liveFocus, { toggleInv: true });
    });
    window.addEventListener('message', ev => {
      if (ev.origin !== location.origin || !ev.data || ev.data.type !== 'mc-viewer-state') return;
      if (ev.data.agent === state.liveFocus) {
        if (typeof ev.data.invOpen === 'boolean') {
          state.liveInvOpen = ev.data.invOpen;
          $('live-inv-btn')?.classList.toggle('active', state.liveInvOpen);
        }
        if (ev.data.cameraMode === 'first' || ev.data.cameraMode === 'third') {
          state.liveCameraMode = ev.data.cameraMode;
          const isThird = state.liveCameraMode === 'third';
          const camBtn = $('live-cam-all');
          if (camBtn) {
            camBtn.textContent = isThird ? 'F5: 第三视角(锁定)' : 'F5: 第一视角';
            camBtn.classList.toggle('active', isThird);
          }
        }
      }
    });
    $('live-hud-btn')?.addEventListener('click', () => {
      state.liveShowHud = !state.liveShowHud;
      $('live-hud-btn').classList.toggle('active', state.liveShowHud);
      $('live-hud-btn').setAttribute('aria-pressed', String(state.liveShowHud));
      syncLiveLayoutAndFrames();
    });
    $('live-map-toggle')?.addEventListener('click', () => {
      state.liveMapOpen = !state.liveMapOpen;
      $('live-map-toggle').classList.toggle('active', state.liveMapOpen);
      $('live-map-toggle').setAttribute('aria-pressed', String(state.liveMapOpen));
      renderLiveMapDock();
    });

    for (const name of ['events', 'programs', 'chat']) {
      const form = $(name + '-filter');
      const apply = () => {
        const pageName = name === 'programs' ? state.programTab : name;
        state.pages[pageName].filters = formFilters(pageName);
        loadPage(pageName, {reset: true});
      };
      form.addEventListener('submit', event => {
        event.preventDefault();
        if (name === 'programs') syncProgramQuickButtons();
        apply();
      });
      form.addEventListener('reset', () => {
        if (name === 'chat') state.chatLabel = '';
        setTimeout(() => {
          if (name === 'programs') syncProgramQuickButtons();
          apply();
        }, 0);
      });
    }
    for (const name of ['events', 'programs', 'chat', 'observer']) $(name + '-more').addEventListener('click', () => loadPage(name === 'programs' ? state.programTab : name));
    document.querySelectorAll('[data-program-tab]').forEach(button => button.addEventListener('click', () => {
      state.programTab = button.dataset.programTab;
      document.querySelectorAll('[data-program-tab]').forEach(tab => tab.setAttribute('aria-selected', String(tab === button)));
      state.pages[state.programTab].filters = formFilters(state.programTab); renderPrograms();
      loadPage(state.programTab, {reset: true});
    }));
    document.querySelectorAll('[data-window]').forEach(button => button.addEventListener('click', () => {
      if (button.disabled) return;
      state.measurementWindow = button.dataset.window;
      document.querySelectorAll('[data-window]').forEach(other => other.setAttribute('aria-pressed', String(other === button)));
      renderEvaluation();
    }));
    $('report-open').addEventListener('click', showReport);
    $('resources-more').addEventListener('click', () => loadResources(true));
    $('resources-latest').addEventListener('click', () => loadResources(false, true));
    $('drawer-close').addEventListener('click', closeDrawer);
    $('drawer-backdrop').addEventListener('click', closeDrawer);
    $('drawer-prev')?.addEventListener('click', () => stepDrawerEvent(-1));
    $('drawer-next')?.addEventListener('click', () => stepDrawerEvent(1));
    $('detail-drawer').addEventListener('keydown', event => {
      if (event.key !== 'Tab') return;
      const focusable = [...$('detail-drawer').querySelectorAll('button:not(:disabled),a[href],summary,[tabindex="0"]')].filter(element => element.getClientRects().length);
      const first = focusable[0], last = focusable.at(-1);
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    });
    $('control-open').addEventListener('click', openControl);
    document.querySelectorAll('[data-command]').forEach(button => button.addEventListener('click', () => chooseControl(button.dataset.command)));
    $('control-stop-check')?.addEventListener('change', ev => {
      if (state.controlCommand === 'stop') $('control-confirm').disabled = !ev.target.checked;
    });
    $('control-cancel').addEventListener('click', () => { state.controlCommand = null; $('control-options').hidden = false; $('control-confirmation').hidden = true; });
    $('control-confirm').addEventListener('click', submitControl);
    // Light-dismiss fallback for browsers without native <dialog closedby="any">
    if (!('closedBy' in HTMLDialogElement.prototype)) {
      const dialog = $('control-dialog');
      const outside = e => { const r = dialog.getBoundingClientRect(); return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom; };
      let downOut = false;
      dialog.addEventListener('pointerdown', e => { downOut = outside(e); });
      dialog.addEventListener('pointerup', e => { if (downOut && outside(e) && !state.controlCommand) dialog.close(); });
    }

    window.addEventListener('keydown', event => {
      if (event.key === 'Escape') {
        if (document.body.classList.contains('fig-focus')) setFigFocus(false);
        if (!$('detail-drawer').hidden) closeDrawer();
        closeNavigation();
      }
      if (!$('detail-drawer').hidden && state.view === 'events' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) {
        if (event.key === 'ArrowUp') { event.preventDefault(); stepDrawerEvent(-1); }
        else if (event.key === 'ArrowDown') { event.preventDefault(); stepDrawerEvent(1); }
      }
      // Alt+1..9,0 (avoids browser Cmd/Ctrl+tab conflict!)
      if (event.altKey && !event.ctrlKey && !event.metaKey && /^[0-9]$/.test(event.key) && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) {
        const idx = event.key === '0' ? 9 : Number(event.key) - 1;
        const keys = Object.keys(VIEWS);
        if (keys[idx]) { event.preventDefault(); location.hash = keys[idx]; }
      }
    });
    if ('ResizeObserver' in window) { const resize = new ResizeObserver(() => requestAnimationFrame(drawResourceCharts)); resize.observe($('main')); }
    else window.addEventListener('resize', drawResourceCharts);
  }

  async function start() {
    setup();
    try { await loadRuns(); } catch (error) { reportError(error); }
    await loadCore();
    navigate(location.hash.slice(1) || 'overview');
    if (!state.llmHealth) loadLlmHealth();
    if (!state.memoryIndex) loadMemory({ silent: true });
    setInterval(() => { if (state.poll && !document.hidden) refresh(); }, 5000);
    loadReport();
  }
  start();
})();
