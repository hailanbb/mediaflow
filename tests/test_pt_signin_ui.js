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
  window_dates: ['12/9', '12/8', '12/7'],
  today_pending: false,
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
      streak_days: 0,
      has_sign: true,
      has_login: true,
      reason: '12/9 签到未确认：登录成功，签到未确认',
      days: [
        { date: '12/9', in_window: true, sign_state: 'warning', sign_detail: '签到未确认', login_state: 'success', login_detail: '登录成功', day_ok: false },
        { date: '12/8', in_window: true, sign_state: 'warning', sign_detail: '签到未确认', login_state: 'success', login_detail: '登录成功', day_ok: false },
        { date: '12/7', in_window: true, sign_state: 'warning', sign_detail: '签到未确认', login_state: 'success', login_detail: '登录成功', day_ok: false },
      ],
    },
    {
      id: 14,
      name: '馒头',
      domain: 'm-team.cc',
      web_url: 'https://kp.m-team.cc',
      lamp: 'red',
      streak_days: 0,
      has_sign: true,
      has_login: true,
      reason: '12/9 登录异常：Token登录态已失效',
      days: [
        { date: '12/9', in_window: true, sign_state: 'error', sign_detail: '失败', login_state: 'error', login_detail: '失败', day_ok: false },
      ],
    },
    {
      id: 12,
      name: '麒麟',
      domain: 'hdkyl.in',
      web_url: 'https://www.hdkyl.in',
      lamp: 'green',
      streak_days: 7,
      has_sign: true,
      has_login: true,
      reason: '连续 7 日登录与签到正常',
      days: [
        { date: '12/9', in_window: true, sign_state: 'success', sign_detail: '成功', login_state: 'success', login_detail: '成功', day_ok: true },
      ],
    },
  ],
};

const apiCalls = [];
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
  showToast() {},
  api: async (url) => {
    apiCalls.push(url);
    return {
      version: '2.6.30',
      services: { cd2: 'online', moviepilot: 'online (v2.15.6)', tmdb: 'online', douban: 'online', pt_signin: 'warning (1/3)' },
      douban_status: { active_channel: 'moviepilot' },
      pt_signin_status: samplePtPayload,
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
  const ptSummaryIdx = topHtml.indexOf('签到 1/3');
  const audIdx = topHtml.indexOf('观众');
  const mtIdx = topHtml.indexOf('馒头');
  const kylinIdx = topHtml.indexOf('麒麟');

  assert(doubanIdx > 0 && ptSummaryIdx > doubanIdx, 'PT 站点签到状态必须渲染在「豆瓣」状态后面');
  assert(audIdx > ptSummaryIdx && mtIdx > ptSummaryIdx && kylinIdx > mtIdx, '红灯 PT 站点优先展示，后跟绿灯 PT 站点');
  assert(topHtml.includes('pt-lamp-pill--red') && topHtml.includes('pt-lamp-bang'), '红灯站点必须兼具红灯样式与非纯色警示符 !');
  assert(topHtml.includes('pt-lamp-pill--green'), '连续 3 日正常 PT 站点必须渲染绿灯胶囊');

  await ctx.openPtSigninDetailModal('馒头');
  assert.equal(getElementById('ptSigninDetailDialog').open, true);
  const modalHtml = getElementById('ptSigninDetailBody').innerHTML;
  assert(modalHtml.includes('pt-site-focus-ring'), '点击特定站点打开看板时应高亮聚焦对应站点');
  assert(modalHtml.includes('https://kp.m-team.cc'), '应提供脱敏后的站点直达入口');
  assert(modalHtml.includes('签到未确认'), '应明确展示未满连续 3 日或未确认原因');
  assert(getElementById('ptSigninDetailSubtitle').textContent.includes('已自动过滤 2 个公开 BT 站'));

  await ctx.refreshPtSigninStatus();
  assert(apiCalls.includes('/api/system/health?force_refresh=true&scope=pt_signin'), '立即同步应调用 pt_signin 专项刷新');

  console.log('PASS: PT sign-in 3-day health top lamps and detail modal verified');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
