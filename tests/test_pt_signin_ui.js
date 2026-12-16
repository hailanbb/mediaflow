const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 语法与 DOM 结构断言
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}
assert.match(html, /<dialog\s+id="ptSigninDetailDialog"\s+closedby="any"\s+aria-labelledby="ptSigninDetailTitle"/);
assert.match(html, /\.pt-lamp-pill--green/);
assert.match(html, /\.pt-lamp-pill--red/);
assert.match(html, /@media\s*\(forced-colors:\s*active\)/);

// 2. 验证顶部栏豆瓣后紧接渲染 PT 签到红绿灯组，且红灯站点带 ! 非纯色标识、点击打开详情看板
const elements = new Map();
function makeEl(id) {
  return {
    id,
    innerHTML: '',
    textContent: '',
    open: false,
    disabled: false,
    showModal() { this.open = true; },
    close() { this.open = false; },
    addEventListener() {},
    getBoundingClientRect() { return { left: 0, right: 100, top: 0, bottom: 100 }; },
  };
}
function getElementById(id) {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
}

const samplePtPayload = {
  ok: true,
  status: 'has_red',
  required_days: 3,
  window_dates: ['12/15', '12/14', '12/13'],
  today_pending: true,
  total_pt_sites: 3,
  green_count: 1,
  red_count: 2,
  filtered_public_count: 2,
  sites: [
    {
      id: 1,
      name: '观众',
      domain: 'audiences.me',
      web_url: 'https://audiences.me',
      lamp: 'red',
      consecutive_abnormal: true,
      abnormal_streak_days: 6,
      has_sign: true,
      has_login: true,
      reason: '连续 6 日状态异常 · 12/15 签到未确认：登录成功，签到未确认',
      days: [
        { date: '12/15', in_window: true, sign_state: 'warning', sign_detail: '签到未确认', login_state: 'success', login_detail: '登录成功', day_ok: false },
        { date: '12/14', in_window: true, sign_state: 'warning', sign_detail: '签到未确认', login_state: 'success', login_detail: '登录成功', day_ok: false },
        { date: '12/13', in_window: true, sign_state: 'warning', sign_detail: '签到未确认', login_state: 'success', login_detail: '登录成功', day_ok: false },
      ],
    },
    {
      id: 14,
      name: '馒头',
      domain: 'm-team.cc',
      web_url: 'https://kp.m-team.cc',
      lamp: 'red',
      consecutive_abnormal: true,
      abnormal_streak_days: 6,
      has_sign: true,
      has_login: true,
      reason: '连续 6 日状态异常 · 12/15 登录异常：Token登录态已失效',
      days: [
        { date: '12/15', in_window: true, sign_state: 'error', sign_detail: '失败', login_state: 'error', login_detail: '失败', day_ok: false },
      ],
    },
    // 即使旧缓存混入绿灯站点，前端也应严格过滤隐藏，不展示非连续 3 日异常站点
    {
      id: 12,
      name: '麒麟',
      domain: 'hdkyl.in',
      web_url: 'https://www.hdkyl.in',
      lamp: 'green',
      consecutive_abnormal: false,
      streak_days: 7,
      has_sign: true,
      has_login: true,
      reason: '连续 7 日登录与签到正常',
      days: [
        { date: '12/15', in_window: true, sign_state: 'success', sign_detail: '成功', login_state: 'success', login_detail: '成功', day_ok: true },
      ],
    },
  ],
};

let currentPtPayload = samplePtPayload;
const apiCalls = [];
const toasts = [];
const ctx = {
  window: {},
  document: {
    getElementById,
    querySelector: () => null,
  },
  HTMLDialogElement: { prototype: { closedBy: 'any' } },
  console: { warn() {} },
  escapeHtml: (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  escapeJsAttr: (s) => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
  openDoubanConfigModal() {},
  showToast(msg, kind) { toasts.push({ msg, kind }); },
  api: async (url) => {
    apiCalls.push(url);
    return {
      version: '2.6.34',
      services: { cd2: 'online', moviepilot: 'online (v2.15.6)', tmdb: 'online', douban: 'online', neodb: 'online', pt_signin: 'warning (1/3)' },
      douban_status: { active_channel: 'moviepilot' },
      neodb_status: { ok: true, status: 'online', base_url: 'https://neodb.social', latency_ms: 380, reason: '公开元数据通道在线' },
      pt_signin_status: currentPtPayload,
    };
  },
};
vm.createContext(ctx);

const chMatch = html.match(/async function checkHealth\([^]*?\n    \}/);
assert(chMatch, 'checkHealth must exist');
vm.runInContext(chMatch[0], ctx);

const ptStart = html.indexOf('// ── v2.6.30 PT 站点自动签到连续 3 日健康看板控制器 ──');
const ptEnd = html.indexOf('</script>', ptStart);
assert(ptStart > 0 && ptEnd > ptStart, 'PT signin controller block must exist');
vm.runInContext(html.slice(ptStart, ptEnd), ctx);

(async () => {
  await ctx.checkHealth();
  const topHtml = getElementById('topStatusBar').innerHTML;
  const doubanIdx = topHtml.indexOf('豆瓣');
  const neodbIdx = topHtml.indexOf('NeoDB');
  const ptSummaryIdx = topHtml.indexOf('签到 1/3');
  const audIdx = topHtml.indexOf('观众');
  const mtIdx = topHtml.indexOf('馒头');

  assert(doubanIdx > 0 && neodbIdx > doubanIdx, 'NeoDB 连接状态必须按豆瓣同款样式渲染在「豆瓣」之后');
  assert(topHtml.includes('id="topNeodbStatusBtn"') && topHtml.includes('refreshNeodbHealthNow()'), 'NeoDB 顶部状态按钮应支持点击重探');
  assert(ptSummaryIdx > neodbIdx, 'PT 站点签到状态应渲染在「NeoDB」之后');
  assert(audIdx > ptSummaryIdx && mtIdx > ptSummaryIdx, '连续 3 日异常站点应展示在顶部栏');
  assert(topHtml.includes('pt-lamp-pill--red') && topHtml.includes('pt-lamp-bang'), '连续 3 日异常站点必须兼具红灯样式与非纯色警示符 !');
  assert(!topHtml.includes('麒麟') && !topHtml.includes('pt-lamp-pill--green'), '正常或非连续 3 日异常站点不得在顶部栏全部显示');

  await ctx.openPtSigninDetailModal('馒头');
  assert.equal(getElementById('ptSigninDetailDialog').open, true);
  const modalHtml = getElementById('ptSigninDetailBody').innerHTML;
  assert(modalHtml.includes('pt-site-focus-ring'), '点击特定站点打开看板时应高亮聚焦对应站点');
  assert(modalHtml.includes('https://kp.m-team.cc'), '应提供脱敏后的站点直达入口');
  assert(modalHtml.includes('连续6日异常') && modalHtml.includes('签到未确认'), '应明确展示连续多日异常天数与具体原因');
  assert(!modalHtml.includes('麒麟'), '看板详情列表仅展示连续 3 日状态异常的站点，不显示正常站点');
  assert(getElementById('ptSigninDetailSubtitle').textContent.includes('已自动过滤 2 个公开 BT 站'));
  assert(getElementById('ptSigninDetailSubtitle').textContent.includes('今日定时签到待执行'));

  await ctx.refreshPtSigninStatus();
  assert(apiCalls.includes('/api/system/health?force_refresh=true&scope=pt_signin'), '立即同步应调用 pt_signin 专项刷新');

  await ctx.refreshNeodbHealthNow();
  assert(apiCalls.includes('/api/system/health?force_refresh=true&scope=neodb'), '点击 NeoDB 状态应调用 neodb 专项刷新');
  assert(toasts.some(t => t.kind === 'success' && t.msg.includes('NeoDB')), 'NeoDB 重探成功后应给出提示');

  // 验证 0 个连续 3 日异常站点时的清爽状态（顶部无站点胶囊，看板展示零异常确认提示而非空数据报错）
  currentPtPayload = {
    ok: true,
    status: 'all_green',
    required_days: 3,
    window_dates: ['12/15', '12/14', '12/13'],
    today_pending: true,
    total_pt_sites: 9,
    green_count: 9,
    red_count: 0,
    filtered_public_count: 2,
    sites: [],
  };
  await ctx.checkHealth();
  const zeroTopHtml = getElementById('topStatusBar').innerHTML;
  assert(zeroTopHtml.includes('签到 9/9') && !zeroTopHtml.includes('pt-lamp-pill'), '零异常时顶部仅保留签到汇总胶囊，不铺开全部站点');
  ctx.renderPtSigninDetailModal('');
  const zeroModalHtml = getElementById('ptSigninDetailBody').innerHTML;
  assert(zeroModalHtml.includes('当前无连续 3 日状态异常的 PT 站点'), '零异常时看板应展示无异常确认提示');

  console.log('PASS: NeoDB status pill + PT sign-in 3-day consecutive anomaly filter verified');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
