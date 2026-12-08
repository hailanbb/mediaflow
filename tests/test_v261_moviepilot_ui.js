const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');
const elements = new Map();
function getElementById(id) {
  if (!elements.has(id)) {
    const classes = new Set();
    elements.set(id, {
      style: {}, textContent: '', innerHTML: '', disabled: false,
      classList: {add: c => classes.add(c), remove: c => classes.delete(c),
        toggle: (c, on) => on ? classes.add(c) : classes.delete(c), contains: c => classes.has(c)},
      setAttribute(k) { if (k === 'disabled') this.disabled = true; },
      removeAttribute(k) { if (k === 'disabled') this.disabled = false; },
    });
  }
  return elements.get(id);
}
const requests = [];
const ctx = vm.createContext({document: {getElementById}, window: {}, alert() {}, openModal() {},
  auditSelectedDownloadIds: new Set(), auditSelectedUnsubIds: new Set(), currentSubAuditTab: "downloadable",
  subAuditPollTimer: null, currentMediaTab: 'tv', currentSubAuditData: null, _subPosterUrl: () => '',
  allSubscriptions: ['downloadable', 'no_resource', 'unchecked', 'already_queued'].map((status, i) => ({
    id: i + 1, media_type: 'tv', clean_rule: 'stalled', name: '作品' + i, resource_status: status,
    resource_reason: '核对原因' + i,
  })), async api(url, req) {
    requests.push([url, JSON.parse(req.body)]);
    return url.endsWith('/download') ? {ok: false, message: '拒绝'} : [];
  },
});
for (const name of ['escapeHtml', 'formatSubscriptionSeason', 'openUnifiedGapFillModal', 'openSubBatchAuditModal', 'applySubAuditSnapshot', 'switchSubAuditResultTab',
  'updateAuditBottomButtons', 'renderSubBatchAuditResults', 'toggleAuditSelectAll', 'executeResourceSearch',
  'submitManualDownload', 'pollUnifiedSubscriptionQuery']) {
  const fn = html.match(new RegExp('(async )?function ' + name + '\\([^]*?\\n    \\}'));
  assert.ok(fn, name);
  vm.runInContext(fn[0], ctx);
}
(async () => {
  assert.equal(ctx.formatSubscriptionSeason(0), 'S00');
  assert.equal(ctx.formatSubscriptionSeason(null), '季号待核实');
  ctx.openUnifiedGapFillModal();
  assert.deepEqual(Array.from(ctx.auditSelectedUnsubIds), [2]);
  for (const [tab, reason] of [['unverified', '核对原因2'], ['already_queued', '核对原因3']]) {
    ctx.switchSubAuditResultTab(tab);
    assert.ok(getElementById('subAuditResultList').innerHTML.includes(reason));
    assert.ok(!getElementById('subAuditResultList').innerHTML.includes('type="checkbox"'));
    for (const id of ['subAuditBatchUnsubBtn', 'subAuditPushGapFillBtn', 'subAuditSelectionControls'])
      assert.ok(getElementById(id).classList.contains('hidden'), id);
    ctx.toggleAuditSelectAll(false);
    assert.deepEqual(Array.from(ctx.auditSelectedUnsubIds), [2]);
  }
  getElementById('resourceKeyword').value = '123';
  getElementById('resourceSearchMode').value = 'movie';
  await ctx.executeResourceSearch();
  assert.deepEqual(requests[0][1], {keyword: '', tmdb_id: 123, media_type: 'movie'});
  ctx.window._currentSearchResults = [{torrent_info: {title: '测试', description: '副标题测试', enclosure: 'mock'}}];
  await ctx.submitManualDownload(0);
  assert.equal(requests[1][1].clean_transfer_history, false);
  assert.equal(requests[1][1].subtitle, '副标题测试');
  assert.equal(getElementById('dl-btn-0').disabled, false);
  assert.match(getElementById('dl-btn-0').innerHTML, /重试/);
  let reloads = 0;
  let retryMs = 0;
  Object.assign(ctx, {
    api: async () => ({status: 'completed', data_ready: true, snapshot_version: 2}),
    loadSubscriptions: async () => ++reloads > 1, lastRenderedSnapshotVersion: 1, subPollFailures: 0,
    subCd2Meta: {}, renderUnifiedQueryBanner() {}, setTimeout(fn, ms) { retryMs = ms; return 1; },
  });
  await ctx.pollUnifiedSubscriptionQuery();
  assert.equal(ctx.lastRenderedSnapshotVersion, 1);
  assert.equal(retryMs, 2000);
  await ctx.pollUnifiedSubscriptionQuery();
  await ctx.pollUnifiedSubscriptionQuery();
  assert.equal(ctx.lastRenderedSnapshotVersion, 2);
  assert.equal(reloads, 2);
  console.log('MoviePilot 运维页四类结果、TMDB 搜索及失败回执通过');
})().catch(error => { console.error(error); process.exitCode = 1; });
