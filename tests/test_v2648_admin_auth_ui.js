/**
 * v2.6.48 单管理员 (admin) 首次设密、登录、24h/30d 记住我、修改密码、退出与会话过期拦截前端验收测试
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');

// 1. 全量内联脚本语法编译校验
for (const m of html.matchAll(/<script\b[^>]*>([^]*?)<\/script>/g)) {
  if (m[1].trim()) new vm.Script(m[1]);
}

// 2. 语义化 HTML 与 Modern Web Guidance 表单/原生 <dialog> 规范断言
for (const requiredId of [
  'mfAuthScreen',
  'mfAuthSetupForm',
  'mfSetupUsername',
  'mfSetupPassword',
  'mfSetupConfirmPassword',
  'mfSetupRememberMe',
  'mfSetupSubmitBtn',
  'mfAuthLoginForm',
  'mfLoginUsername',
  'mfLoginPassword',
  'mfLoginRememberMe',
  'mfLoginSubmitBtn',
  'headerAdminAccountBar',
  'openChangePasswordBtn',
  'adminLogoutBtn',
  'sysCfgChangePwdBtn',
  'adminPasswordDialog',
  'adminChangePasswordForm',
  'mfCurrentPasswordInput',
  'mfNewPasswordInput',
  'mfConfirmNewPasswordInput',
  'adminPasswordSaveBtn',
]) {
  assert(html.includes(`id="${requiredId}"`), `缺少必需 DOM 元素 #${requiredId}`);
}

assert.match(html, /id="mfLoginUsername"[^>]*autocomplete="username"/, '登录用户名须声明 autocomplete="username"');
assert.match(html, /id="mfLoginUsername"[^>]*spellcheck="false"/, '登录用户名须关闭 spellcheck');
assert.match(html, /id="mfLoginPassword"[^>]*autocomplete="current-password"/, '登录密码须声明 autocomplete="current-password"');
assert.match(html, /id="mfSetupPassword"[^>]*autocomplete="new-password"/, '首次设密须声明 autocomplete="new-password"');
assert.match(html, /id="mfNewPasswordInput"[^>]*autocomplete="new-password"/, '修改新密码须声明 autocomplete="new-password"');
assert.doesNotMatch(html, /<dialog\s+id="adminPasswordDialog"[^>]*role="dialog"/, '原生 <dialog> 不应重复添加 role="dialog"');
assert.doesNotMatch(html, /<dialog\s+id="adminPasswordDialog"[^>]*aria-modal=/, '原生 <dialog> 不应重复添加 aria-modal');

// 3. VM 沙箱交互全流程验证
function makeEl(id = '') {
  const attrs = {};
  const classes = new Set();
  if (
    id === 'mfAuthSetupForm'
    || id === 'mfAuthNoticeBanner'
    || id === 'mfAuthSetupError'
    || id === 'mfAuthLoginError'
    || id === 'headerAdminAccountBar'
    || id === 'sysCfgChangePwdBtn'
    || id === 'adminPasswordDialogError'
  ) {
    classes.add('hidden');
  }
  if (id === 'mfAuthScreen') {
    attrs.hidden = '';
  }
  if (id === 'mfSetupUsername' || id === 'mfLoginUsername') {
    attrs.value = 'admin';
  }
  const isPwd = /Password/i.test(id) && !/Err|Hint|Form|Dialog|Title|Meta/i.test(id);
  return {
    id,
    type: isPwd ? 'password' : 'text',
    value: (id === 'mfSetupUsername' || id === 'mfLoginUsername') ? 'admin' : '',
    checked: false,
    disabled: false,
    open: false,
    innerHTML: '',
    textContent: '',
    title: '',
    customValidity: '',
    attrs,
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    setCustomValidity(msg) { this.customValidity = String(msg || ''); },
    showModal() { this.open = true; },
    close() { this.open = false; },
    reset() {},
    focus() { focusedId = id; },
  };
}

const els = new Map();
const getEl = (id) => {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
};
let focusedId = '';
const bodyClasses = new Set();
const fetchLog = [];
const toasts = [];

let serverState = {
  auth_enabled: true,
  initialized: false,
  corrupted: false,
  authenticated: false,
  username: null,
  remember_me: false,
  expires_at: null,
  password_updated_at: null,
  forceExpireNextTasksCall: false,
};

async function mockFetch(url, opts = {}) {
  const method = (opts.method || 'GET').toUpperCase();
  const body = opts.body ? JSON.parse(opts.body) : null;
  fetchLog.push({ method, url, body, credentials: opts.credentials });

  const jsonResp = (status, data) => ({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    async json() { return data; },
  });

  if (url === '/api/auth/status') {
    return jsonResp(200, { ...serverState });
  }
  if (url === '/api/auth/setup' && method === 'POST') {
    if (serverState.initialized) return jsonResp(409, { detail: '已完成初始化' });
    serverState = {
      ...serverState,
      initialized: true,
      authenticated: true,
      username: 'admin',
      remember_me: Boolean(body.remember_me),
      expires_at: '2026-12-30T12:00:00Z',
      password_updated_at: '2026-12-29T12:00:00Z',
    };
    return jsonResp(200, { ok: true, ...serverState });
  }
  if (url === '/api/auth/login' && method === 'POST') {
    if (body.username !== 'admin' || body.password !== 'NewStrongPass#2') {
      return jsonResp(401, { detail: '用户名或密码错误' });
    }
    serverState = {
      ...serverState,
      authenticated: true,
      username: 'admin',
      remember_me: Boolean(body.remember_me),
      expires_at: body.remember_me ? '2027-01-28T12:00:00Z' : '2026-12-30T12:00:00Z',
    };
    return jsonResp(200, { ok: true, ...serverState });
  }
  if (url === '/api/auth/change-password' && method === 'POST') {
    if (body.current_password !== 'FirstStrongPass#1') {
      return jsonResp(400, { detail: '当前密码不正确' });
    }
    serverState.password_updated_at = '2026-12-29T12:30:00Z';
    return jsonResp(200, {
      ok: true,
      username: 'admin',
      remember_me: serverState.remember_me,
      expires_at: serverState.expires_at,
      password_updated_at: serverState.password_updated_at,
      message: '密码已修改',
    });
  }
  if (url === '/api/auth/logout' && method === 'POST') {
    serverState.authenticated = false;
    return jsonResp(200, { ok: true, authenticated: false });
  }
  if (url === '/api/tasks/') {
    if (serverState.forceExpireNextTasksCall || !serverState.authenticated) {
      serverState.authenticated = false;
      serverState.forceExpireNextTasksCall = false;
      return jsonResp(401, { detail: '未授权，请先登录', auth_required: true, initialized: serverState.initialized });
    }
    return jsonResp(200, []);
  }
  if (url === '/api/system/config/roots') {
    return jsonResp(200, { source_root: '/src', archive_root: '/arc', library_root: '/arc', cd2_url: '', cd2_web_url: '' });
  }
  return jsonResp(200, { ok: true, version: '2.6.48' });
}

const apiStart = html.indexOf('async function api(path, opts = {})');
const apiEnd = html.indexOf('// ── 1. 主题切换');
const authStart = html.indexOf('// ── 12.9 单管理员 (admin) 登录、首次设密、退出与修改密码控制器');
const authEnd = html.indexOf('// ── 13. 页面初始化');
assert(apiStart > 0 && apiEnd > apiStart, '未定位到 api() 函数块');
assert(authStart > 0 && authEnd > authStart, '未定位到 12.9 认证控制器代码块');

const sandbox = {
  console,
  fetch: mockFetch,
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  clearInterval: () => {},
  location: { origin: 'http://127.0.0.1:8080' },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  window: {},
  document: {
    body: {
      classList: {
        add(...cs) { cs.forEach(c => bodyClasses.add(c)); },
        remove(...cs) { cs.forEach(c => bodyClasses.delete(c)); },
        contains(c) { return bodyClasses.has(c); },
      },
    },
    getElementById: getEl,
    querySelectorAll: () => {
      const openDlgs = [];
      for (const node of els.values()) {
        if (node.open) openDlgs.push(node);
      }
      return openDlgs;
    },
    addEventListener: () => {},
  },
  configRoots: {},
  taskList: [{ id: 't1' }],
  currentTaskId: 't1',
  heartbeatTimer: 99,
  inspectTimer: null,
  _sysCfgState: { servicesData: {}, openKeysData: {}, apiStatusData: {}, serviceDrafts: {} },
  loadTasks: async () => { await sandbox.api('/api/tasks/'); sandbox.taskList = []; },
  checkAppVersion: async () => {},
  checkHealth: async () => {},
  loadGapFillSitesRules: async () => {},
  clearTaskDetailView: () => {},
  startGlobalTaskHeartbeat: () => { sandbox.heartbeatTimer = 101; },
  stopSysCfgApiStatusPolling: () => {},
  confirmLeaveSystemSettingsIfDirty: () => true,
  showToast: (msg, type) => toasts.push({ msg, type }),
};
sandbox.window = sandbox;

const ctx = vm.createContext(sandbox);
vm.runInContext(
  html.slice(apiStart, apiEnd)
  + '\n'
  + html.slice(authStart, authEnd)
  + '\nthis.__authState = _mfAuthState;',
  ctx,
);

(async () => {
  // A. 首次未初始化：拦截进入工作台，展示初始化设密表单，不发 /api/tasks/
  const canEnter = await ctx.bootstrapAdminAuth();
  assert.equal(canEnter, false);
  assert(bodyClasses.has('mf-auth-locked'), '未登录应锁定主工作台');
  assert(!getEl('mfAuthScreen').hasAttribute('hidden'), '认证门禁页应显示');
  assert(!getEl('mfAuthSetupForm').classList.contains('hidden'), '未设密应展示首次设密表单');
  assert(getEl('mfAuthLoginForm').classList.contains('hidden'), '未设密应隐藏常规登录表单');
  assert(!fetchLog.some(x => x.url === '/api/tasks/'), '未登录前不应提前请求业务接口');

  // B. 密码显隐无障碍切换
  ctx.toggleAuthPasswordVisibility('mfSetupPassword', 'mfSetupTogglePwdBtn');
  assert.equal(getEl('mfSetupPassword').type, 'text');
  assert.equal(getEl('mfSetupTogglePwdBtn').getAttribute('aria-pressed'), 'true');
  ctx.toggleAuthPasswordVisibility('mfSetupPassword', 'mfSetupTogglePwdBtn');
  assert.equal(getEl('mfSetupPassword').type, 'password');

  // C. 首次设密表单前端校验（过短与不一致拦截）
  getEl('mfSetupPassword').value = '123';
  getEl('mfSetupConfirmPassword').value = '123';
  await ctx.submitAdminSetupForm({ preventDefault() {} });
  assert.equal(getEl('mfSetupPassword').getAttribute('aria-invalid'), 'true');
  assert(!fetchLog.some(x => x.url === '/api/auth/setup'), '前端校验未通过不应发请求');

  getEl('mfSetupPassword').value = 'FirstStrongPass#1';
  getEl('mfSetupConfirmPassword').value = 'DifferentPass#1';
  await ctx.submitAdminSetupForm({ preventDefault() {} });
  assert.equal(getEl('mfSetupConfirmPassword').getAttribute('aria-invalid'), 'true');

  // D. 正常完成首次设密并进入工作台
  getEl('mfSetupConfirmPassword').value = 'FirstStrongPass#1';
  getEl('mfSetupRememberMe').checked = false;
  await ctx.submitAdminSetupForm({ preventDefault() {} });
  assert(!bodyClasses.has('mf-auth-locked'), '设密成功后应解锁主工作台');
  assert(getEl('mfAuthScreen').hasAttribute('hidden'), '设密成功后应隐藏门禁页');
  assert(!getEl('headerAdminAccountBar').classList.contains('hidden'), '顶栏应显示 admin 账号与改密/退出按钮');
  assert(!getEl('sysCfgChangePwdBtn').classList.contains('hidden'), '系统配置页应显示修改密码按钮');
  assert.equal(getEl('mfSetupPassword').value, '', '提交后应清空内存中的密码输入框');

  // E. 打开修改密码弹窗：拦截新旧密码相同，随后正常改密
  ctx.openAdminPasswordDialog();
  assert.equal(getEl('adminPasswordDialog').open, true);
  getEl('mfCurrentPasswordInput').value = 'FirstStrongPass#1';
  getEl('mfNewPasswordInput').value = 'FirstStrongPass#1';
  getEl('mfConfirmNewPasswordInput').value = 'FirstStrongPass#1';
  await ctx.submitAdminPasswordForm({ preventDefault() {} });
  assert.equal(getEl('mfNewPasswordInput').getAttribute('aria-invalid'), 'true');
  assert.equal(getEl('adminPasswordDialog').open, true);

  getEl('mfNewPasswordInput').value = 'NewStrongPass#2';
  getEl('mfConfirmNewPasswordInput').value = 'NewStrongPass#2';
  await ctx.submitAdminPasswordForm({ preventDefault() {} });
  assert.equal(getEl('adminPasswordDialog').open, false, '改密成功后应自动关闭弹窗');
  assert.equal(ctx.__authState.passwordUpdatedAt, '2026-12-29T12:30:00Z');

  // F. 主动退出登录并切回登录页
  await ctx.handleAdminLogout();
  assert(bodyClasses.has('mf-auth-locked'));
  assert(!getEl('mfAuthLoginForm').classList.contains('hidden'));
  assert(getEl('headerAdminAccountBar').classList.contains('hidden'));

  // G. 勾选“记住我（30 天）”登录
  getEl('mfLoginUsername').value = 'admin';
  getEl('mfLoginPassword').value = 'NewStrongPass#2';
  getEl('mfLoginRememberMe').checked = true;
  await ctx.submitAdminLoginForm({ preventDefault() {} });
  assert.equal(ctx.__authState.authenticated, true);
  assert.equal(ctx.__authState.rememberMe, true);
  const lastLoginReq = [...fetchLog].reverse().find(x => x.url === '/api/auth/login');
  assert.equal(lastLoginReq.body.remember_me, true);
  assert.equal(lastLoginReq.credentials, 'same-origin');

  // H. 模拟后台会话过期/他处改密导致业务 API 返回 401 -> 自动平滑切回登录页并停掉后台轮询
  serverState.forceExpireNextTasksCall = true;
  await assert.rejects(() => ctx.api('/api/tasks/'), /未授权/);
  assert(bodyClasses.has('mf-auth-locked'), '收到 401 后应自动回退到登录锁定态');
  assert.equal(ctx.heartbeatTimer, null, '收到 401 后应停止全局心跳定时器');
  assert(getEl('mfAuthNoticeBanner').textContent.includes('重新登录'));

  console.log('PASS: v2.6.48 单管理员首次设密、登录、记住我、修改密码、退出与会话过期拦截前端验收全部通过');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
