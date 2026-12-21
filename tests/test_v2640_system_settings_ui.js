/**
 * v2.6.40 系统配置中心前端全链路验收测试
 * 覆盖：0 任务可进、4 分区键盘无障碍切换、未保存草稿提醒与内存防落盘、顶栏详情跳转配置、
 *       外部服务草稿测试/保存复测/一键回滚、补缺站点快捷入口位置与返回不触发自动搜索、
 *       开放 API Key 一次性展示与销毁、接口状态 30 秒定时器停启机制。
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 全量内联脚本编译校验
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

// 2. HTML 结构与无障碍规范门禁
assert.match(html, /id="systemSettingsView"/);
assert.match(html, /id="sysCfgTablist"[^>]*role="tablist"/);
assert.match(html, /role="tab"\s+id="sysCfgTabServices"/);
assert.match(html, /role="tab"\s+id="sysCfgTabGapFill"/);
assert.match(html, /role="tab"\s+id="sysCfgTabOpenKeys"/);
assert.match(html, /role="tab"\s+id="sysCfgTabApiStatus"/);
assert(!html.includes('id="directoryLedgerDialog"'), '实盘账本弹窗应已移除');
assert(!html.includes('id="gapFillSitesModal"'), '旧补缺站点独立弹窗应已移除');
assert(!html.includes('id="taskDirectoryReconcileBar"'), '旧任务对账条应已移除');

function makeEl(id = '') {
  const attrs = {};
  const classSet = new Set();
  if (id === 'systemSettingsView' || id === 'sysCfgServiceEditor' || id.startsWith('mp') && id.endsWith('View')) {
    classSet.add('hidden');
  }
  return {
    id,
    innerHTML: '',
    textContent: '',
    className: '',
    value: '',
    checked: false,
    disabled: false,
    open: false,
    tabIndex: 0,
    attrs,
    classList: {
      add(...cs) { cs.forEach(c => classSet.add(c)); },
      remove(...cs) { cs.forEach(c => classSet.delete(c)); },
      contains(c) { return classSet.has(c); },
      toggle(c, f) { if (f === undefined) { if (classSet.has(c)) classSet.delete(c); else classSet.add(c); } else if (f) classSet.add(c); else classSet.delete(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    getAttribute(k) { return attrs[k] ?? null; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    showModal() { this.open = true; },
    close() { this.open = false; },
    focus() { focusedId = id; },
    reset() {},
    addEventListener() {},
    querySelectorAll() { return []; },
  };
}

const els = new Map();
const getEl = (id) => { if (!els.has(id)) els.set(id, makeEl(id)); return els.get(id); };
let focusedId = '';
let confirmAnswer = true;
const confirmPrompts = [];
const localStore = new Map();
const sessionStore = new Map();
const intervals = new Map();
let nextIntervalId = 1;
const docListeners = new Map();
const winListeners = new Map();
const apiCalls = [];
let scrollRestoredTo = null;
let gapFillCatalogLoads = 0;

let mockServicesPayload = {
  ok: true,
  override_version: 2,
  override_file_error: null,
  running_tasks: { active: false, count: 0, task_ids: [] },
  services: {
    cd2: {
      id: 'cd2', name: 'CD2', display_name: 'CloudDrive2',
      config: { cd2_url: 'http://127.0.0.1:19798', has_cd2_token: true, paired_ready: true, roots: [{ key: 'source_root', label: '源库', path: '/src' }, { key: 'archive_root', label: '归档', path: '/dst' }, { key: 'library_root', label: '媒体库', path: '/lib' }] },
      source_summary: 'env', saved_version: 2, has_previous: true, health: { status: 'online', latency_ms: 15, checked_at: '2026-12-20T06:00:00Z' },
    },
    moviepilot: {
      id: 'moviepilot', name: 'MoviePilot', display_name: 'MoviePilot',
      config: { mp_url: 'http://127.0.0.1:3000', has_mp_token: true, paired_ready: true },
      source_summary: 'local_override', saved_version: 2, has_previous: true, health: { status: 'error', reason: 'timeout', latency_ms: 5000 },
    },
    tmdb: {
      id: 'tmdb', name: 'TMDB', display_name: 'TMDB',
      config: { has_tmdb_api_key: false, mode: 'mp_proxy', explicitly_cleared: true },
      source_summary: 'local_override', saved_version: 2, has_previous: false, health: { status: 'online' },
    },
    douban: {
      id: 'douban', name: '豆瓣', display_name: '豆瓣主备通道',
      config: { douban_proxy_base: '', has_douban_proxy_token: false, cookie_summary: { configured: false }, douban_failover_cooldown_seconds: 300 },
      source_summary: 'default', saved_version: 1, has_previous: false, health: { status: 'online' },
    },
    neodb: {
      id: 'neodb', name: 'NeoDB', display_name: 'NeoDB 元数据兜底',
      config: { neodb_enabled: true, neodb_base_url: 'https://neodb.social', neodb_timeout_seconds: 6 },
      source_summary: 'default', saved_version: 2, has_previous: false, health: { status: 'online' },
    },
  },
};

let mockOpenKeysPayload = {
  ok: true,
  version: 'rev_v1',
  file_path: '/data/open_api_keys.json',
  file_format: 'object',
  file_writable: true,
  file_error: null,
  env_error: null,
  access_context: { client_ip: '127.0.0.1', auth_token_configured: false, strict_isolation: true, internal_admin_cidrs: ['127.0.0.1/32'], enabled_key_count: 1, will_lockout_on_first_key: false },
  keys: [
    { key_id: 'env_k1', name: 'EnvKey', source: 'env', readonly: true, shadowed: false, enabled: true, expired: false, scopes: ['read:all'], allowed_cidrs: [], rate_limit: { read_qps: 20, pt_live_per_minute: 10 }, webhook_configured: false, has_webhook_secret: false, active_issue_count: 0, active_job_count: 0 },
    { key_id: 'mfk_file1', name: 'FileKey', source: 'file', readonly: false, shadowed: false, enabled: true, expired: false, scopes: ['read:all', 'pt:search'], allowed_cidrs: ['192.168.1.0/24'], rate_limit: { read_qps: 30, pt_live_per_minute: 10 }, webhook_configured: true, webhook_url_masked: 'http://hook.local/***', has_webhook_secret: true, active_issue_count: 2, active_job_count: 1 },
  ],
};

let mockApiStatusPayload = {
  ok: true,
  external_services: [
    { id: 'cd2', name: 'CD2', status: 'online', raw_status: 'online', latency_ms: 12, checked_at: '2026-12-20T06:00:00Z', reason: '正常' },
    { id: 'moviepilot', name: 'MoviePilot', status: 'error', raw_status: 'error', latency_ms: 0, reason: '连接失败' },
  ],
  open_api_overview: {
    mounted: true, mount_path: '/api/open/v1', docs_enabled: false, total_keys: 2, enabled_keys: 2, usable_keys: 2,
    state: 'ready_no_requests', process_pid: 4321, stats_started_at: '2026-12-20T05:00:00Z', window_minutes: 15,
    window_total_requests: 0, window_2xx_count: 0, window_4xx_count: 0, window_5xx_count: 0,
    window_success_2xx_ratio: null, last_request_at: null, metrics_incomplete: false,
    scope_note: '仅统计当前进程近 15 分钟内存窗口',
  },
  endpoints: [],
  external_issues_snapshot: { available: true, total: 1, counts: { queued: 1, processing: 0, pending_internal: 0, resolved: 0, rejected: 0, failed: 0 } },
  pt_search_jobs_snapshot: { available: true, total: 2, counts: { queued: 0, running: 0, completed: 1, failed: 1 }, partial_failed_jobs: 1 },
};

const ctx = {
  console,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Set,
  Map,
  JSON,
  encodeURIComponent,
  navigator: { clipboard: { writeText: async () => {} } },
  localStorage: {
    getItem: (k) => localStore.get(k) ?? null,
    setItem: (k, v) => localStore.set(k, String(v)),
    removeItem: (k) => localStore.delete(k),
  },
  sessionStorage: {
    getItem: (k) => sessionStore.get(k) ?? null,
    setItem: (k, v) => sessionStore.set(k, String(v)),
    removeItem: (k) => sessionStore.delete(k),
  },
  setInterval(fn, ms) {
    const id = nextIntervalId++;
    intervals.set(id, { fn, ms });
    return id;
  },
  clearInterval(id) { intervals.delete(id); },
  document: {
    visibilityState: 'visible',
    getElementById: getEl,
    querySelectorAll: () => [],
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
  },
  window: {
    scrollY: 320,
    scrollTo(x, y) { scrollRestoredTo = y; },
    _lastHealthData: {
      services: { cd2: 'online', moviepilot: 'error: timeout', tmdb: 'online', douban: 'online', neodb: 'online' },
      service_meta: { moviepilot: { status: 'error', reason: 'MP 超时', latency_ms: 5000 } },
    },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
  },
  currentTaskId: null, // 0 任务初始场景
  taskList: [],
  activeGapFillSitesTab: 'anime',
  gapFillSitesCatalogCache: { sites: [] },
  gapFillDraftRules: null,
  _gapFillDraftDirty: { anime: false, non_anime: false },
  closeSidebarDrawer() {},
  resetMPNavHighlight() {},
  openMoviePilotView() {},
  updateTaskCardActiveState() {},
  checkHealth: async () => {},
  loadGapFillSitesRules: async () => { gapFillCatalogLoads += 1; },
  renderGapFillSitesPanel() {},
  escapeHtml: (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  escapeJsAttr: (s) => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
  confirm: (msg) => { confirmPrompts.push(String(msg)); return confirmAnswer; },
  api: async (url, opts = {}) => {
    apiCalls.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
    if (url === '/api/system/settings/services') return mockServicesPayload;
    if (url === '/api/system/settings/services/cd2/test') {
      return { ok: true, status: 'online', message: 'CD2 正常', latency_ms: 18, roots: [{ key: 'source_root', label: '源库', path: '/src', status: 'readable', reason: '可读' }, { key: 'archive_root', label: '归档', path: '/dst', status: 'readable_empty', reason: '空目录' }] };
    }
    if (url === '/api/system/settings/services/moviepilot' && opts.method === 'PATCH') {
      return { ok: true, service: 'moviepilot', version: 3, url_changed: true, service_state: { has_previous: true } };
    }
    if (url.startsWith('/api/system/health?scope=moviepilot')) {
      return { ok: true, services: { moviepilot: 'error: auth_failed' }, service_meta: { moviepilot: { status: 'error', reason: 'Token 无效' } } };
    }
    if (url.startsWith('/api/system/settings/open-keys') && (!opts.method || opts.method === 'GET')) {
      return mockOpenKeysPayload;
    }
    if (url === '/api/system/settings/open-keys' && opts.method === 'POST') {
      return { ok: true, key: { key_id: 'mfk_new999', name: 'NewBot', enabled: true }, secret: 'mfk_super_one_time_secret_1234567890', version: 'rev_v2' };
    }
    if (url === '/api/system/settings/api-status') return mockApiStatusPayload;
    return { ok: true };
  },
};
vm.createContext(ctx);

const s14Start = html.indexOf('// ── 14. 独立「外层收尾」');
const s14End = html.indexOf('// ── v2.6.25 超范围尾集迁入 Season 0');
assert(s14Start > 0 && s14End > s14Start);
vm.runInContext(html.slice(s14Start, s14End) + '\nthis.__getSysCfgState = () => _sysCfgState;', ctx);

(async () => {
  // 1. 0 任务状态下可直接进入系统配置，默认收起下方编辑区，5 项均显示「配置」而非误显「编辑中」
  ctx.openSystemSettingsView('services');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(getEl('systemSettingsView').classList.contains('hidden'), false);
  assert.equal(getEl('sysCfgReturnBtnLabel').textContent, '返回任务概览');
  assert.equal(ctx.__getSysCfgState().selectedServiceId, '', '首次进入外部服务默认不得自动展开任何服务');
  assert.equal(getEl('sysCfgServiceEditor').classList.contains('hidden'), true, '默认收起时下方编辑容器必须隐藏');
  assert.equal(getEl('sysCfgServiceEditor').innerHTML, '');
  const initTableHtml = getEl('sysCfgServicesTableWrap').innerHTML;
  assert(initTableHtml.includes('CloudDrive2'));
  assert(!initTableHtml.includes('编辑中'), '未修改任何字段时不得出现「编辑中」按钮');
  assert(!initTableHtml.includes('收起'), '默认收起时列表不应显示「收起」');

  // 1b. 点击「配置」展开未修改时按钮显示「收起」，再次点击自动折叠
  ctx.selectSysCfgService('cd2');
  assert.equal(ctx.__getSysCfgState().selectedServiceId, 'cd2');
  assert.equal(getEl('sysCfgServiceEditor').classList.contains('hidden'), false);
  assert(getEl('sysCfgServiceEditor').innerHTML.includes('/src'));
  const expandedCleanTableHtml = getEl('sysCfgServicesTableWrap').innerHTML;
  assert(expandedCleanTableHtml.includes('收起'), '展开且未改动时按钮应显示「收起」');
  assert(!expandedCleanTableHtml.includes('编辑中'), '展开但未修改草稿时不得显示「编辑中」');
  ctx.selectSysCfgService('cd2');
  assert.equal(ctx.__getSysCfgState().selectedServiceId, '', '未修改时再次点击「收起」应折叠编辑区');
  assert.equal(getEl('sysCfgServiceEditor').classList.contains('hidden'), true);

  // 2. 无障碍 Tab 键盘导航 (ArrowRight -> Home -> End)
  ctx.handleSysCfgTabKeydown({ key: 'ArrowRight', preventDefault() {} });
  assert.equal(ctx.__getSysCfgState().activeTab, 'gap_fill_sites');
  assert.equal(getEl('sysCfgTabGapFill').getAttribute('aria-selected'), 'true');
  assert.equal(getEl('sysCfgPanelGapFill').hasAttribute('hidden'), false);
  assert.equal(getEl('sysCfgPanelServices').hasAttribute('hidden'), true);
  assert.equal(focusedId, 'sysCfgTabGapFill');

  ctx.handleSysCfgTabKeydown({ key: 'End', preventDefault() {} });
  assert.equal(ctx.__getSysCfgState().activeTab, 'api_status');
  assert.equal(intervals.size, 1, '进入接口状态页签必须启动 30 秒轮询定时器');
  await new Promise(r => setTimeout(r, 10));
  assert(getEl('sysCfgApiStatusOpenOverview').innerHTML.includes('—'), '空窗口成功率必须显示 — 而非 100%');
  assert(!getEl('sysCfgApiStatusOpenOverview').innerHTML.includes('100.0%'));
  assert(getEl('sysCfgApiStatusSnapshots').innerHTML.includes('部分查询失败'));

  // 页面隐藏必须立即暂停轮询；重新可见后恢复
  ctx.document.visibilityState = 'hidden';
  for (const fn of (docListeners.get('visibilitychange') || [])) fn();
  assert.equal(intervals.size, 0, '页面隐藏时必须暂停 30 秒轮询');
  ctx.document.visibilityState = 'visible';
  for (const fn of (docListeners.get('visibilitychange') || [])) fn();
  assert.equal(intervals.size, 1, '页面重新可见后应恢复 30 秒轮询');

  // 离开接口状态页签立即停表
  ctx.handleSysCfgTabKeydown({ key: 'Home', preventDefault() {} });
  assert.equal(ctx.__getSysCfgState().activeTab, 'services');
  assert.equal(intervals.size, 0, '切离接口状态页签必须停止轮询');

  // 3. CD2 展开并进入真实编辑后才显示「编辑中」与「未保存」，且敏感草稿绝不写入 storage；豆瓣测试剧名不污染 dirty
  ctx.onSysCfgServiceFieldChange('douban', 'test_query', '狂飙');
  assert.equal(Boolean(ctx.__getSysCfgState().serviceDrafts.douban?.dirty), false, '输入豆瓣测试剧名不得将草稿标记为未保存');
  ctx.selectSysCfgService('cd2');
  ctx.onSysCfgServiceSecretAction('cd2', 'cd2_token', 'replace');
  assert(getEl('sysCfgServicesTableWrap').innerHTML.includes('编辑中'), '产生未保存草稿后按钮应切换为「编辑中」');
  assert(getEl('sysCfgServicesTableWrap').innerHTML.includes('未保存'), '产生未保存草稿后行内应显示「未保存」徽标');
  ctx.selectSysCfgService('cd2');
  assert.equal(ctx.__getSysCfgState().selectedServiceId, 'cd2', '存在未保存草稿时点击「编辑中」不得意外折叠编辑区');
  ctx.onSysCfgServiceFieldChange('cd2', 'cd2_token', 'super_secret_draft_token_xyz', 'replace');
  for (const v of [...localStore.values(), ...sessionStore.values()]) {
    assert(!v.includes('super_secret_draft_token_xyz'), '草稿凭据绝不能落盘到 localStorage/sessionStorage');
  }
  await ctx.testSysCfgServiceDraft('cd2');
  assert(getEl('sysCfgServiceEditor').innerHTML.includes('可读（空目录）'));

  // 4. 未保存草稿切换拦截：取消保持原分区，确认后清空草稿并切换
  confirmAnswer = false;
  ctx.switchSysCfgTab('open_keys', false);
  assert.equal(ctx.__getSysCfgState().activeTab, 'services', '取消切换确认时必须停留在当前分区');
  confirmAnswer = true;
  ctx.switchSysCfgTab('open_keys', false);
  assert.equal(ctx.__getSysCfgState().activeTab, 'open_keys');
  assert.equal(Object.keys(ctx.__getSysCfgState().serviceDrafts).length, 0, '放弃草稿后内存凭据必须立即清空');

  // 5. 开放 API Key 管理：无防自锁拦截提醒 + env 只读 vs file 可操作 + 一次性密钥弹窗关闭即销毁
  await new Promise(r => setTimeout(r, 10));
  const accBarHtml = getEl('sysCfgOpenKeysAccessBar').innerHTML;
  assert(!accBarHtml.includes('防自锁'), 'v2.6.42 应移除防自锁拦截提醒');
  assert(!html.includes('id="openKeyCreateLockoutBanner"'), 'v2.6.42 应移除创建弹窗防自锁提醒横幅');
  const okHtml = getEl('sysCfgOpenKeysList').innerHTML;
  assert(okHtml.includes('环境变量只读'));
  assert(okHtml.includes('FileKey'));

  getEl('openKeyNameInput').value = 'NewBot';
  getEl('openKeyScopeRead').checked = true;
  getEl('openKeyScopeRead').value = 'read:all';
  await ctx.submitCreateOpenKeyForm({ preventDefault() {} });
  assert.equal(getEl('openKeySecretDialog').open, true);
  assert.equal(getEl('openKeyOneTimeSecretValue').textContent, 'mfk_super_one_time_secret_1234567890');
  ctx.dismissOneTimeOpenKeyDialog();
  assert.equal(getEl('openKeySecretDialog').open, false);
  assert.equal(getEl('openKeyOneTimeSecretValue').textContent, '', '关闭一次性密钥窗口后必须立即清除 DOM 与内存明文');
  assert.equal(ctx.__getSysCfgState().openKeyOneTimeSecret, '');

  // 6. 顶栏 MP 异常弹窗 -> 点「配置 MP」直达 MoviePilot 表单 -> 保存后复测异常展示「一键恢复上一版」且清空补缺站点目录缓存
  ctx.openServiceStatusDetail('moviepilot');
  assert.equal(getEl('serviceStatusDetailDialog').open, true);
  assert.equal(getEl('serviceStatusConfigureBtn').textContent, '配置 MP');
  ctx.jumpToServiceConfigFromDetail();
  assert.equal(ctx.__getSysCfgState().activeTab, 'services');
  assert.equal(ctx.__getSysCfgState().selectedServiceId, 'moviepilot');

  ctx.onSysCfgServiceFieldChange('moviepilot', 'mp_url', 'http://mp.new.local:3000', 'replace');
  ctx.onSysCfgServiceSecretAction('moviepilot', 'mp_token', 'replace');
  ctx.onSysCfgServiceFieldChange('moviepilot', 'mp_token', 'mp_new_tok', 'replace');
  await ctx.saveSysCfgService('moviepilot');
  assert.equal(ctx.gapFillSitesCatalogCache, null, '修改 MP 地址后必须失效补缺站点目录缓存');
  assert(getEl('sysCfgServiceEditor').innerHTML.includes('一键恢复上一版'), '保存后复测异常必须展示一键恢复上一版按钮');

  // 7. 返回原位置恢复滚动高度且不触发任何自动检索，再次进入默认保持收起
  const callsBeforeReturn = apiCalls.length;
  ctx.returnFromSystemSettings();
  assert.equal(getEl('systemSettingsView').classList.contains('hidden'), true);
  assert.equal(ctx.__getSysCfgState().selectedServiceId, '', '离开系统配置后应重置选中服务为空');
  assert.equal(scrollRestoredTo, 320, '返回后应恢复原滚动位置');
  assert.equal(apiCalls.length, callsBeforeReturn, '返回原位置不得自动触发搜索请求');

  ctx.openSystemSettingsView('services');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(ctx.__getSysCfgState().selectedServiceId, '', '再次从侧栏进入系统配置时应默认收起编辑区');
  assert.equal(getEl('sysCfgServiceEditor').classList.contains('hidden'), true);

  console.log('PASS: v2.6.40 System Settings Center UI & Accessibility Acceptance Suite passed!');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
