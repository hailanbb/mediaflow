const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../frontend/index.html'), 'utf8');
const elements = new Map();
function getElementById(id) {
  if (!elements.has(id)) elements.set(id, {
    innerHTML: '', textContent: '', disabled: false,
    classList: {add() {}, remove() {}, toggle() {}}
  });
  return elements.get(id);
}
const calls = [];
const ctx = {
  console, document: {getElementById}, currentTaskId: 't', currentCategory: 'anomaly',
  localStorage: {setItem() {}}, openModal() {}, showTaskDetailView() {},
  activeInspectTaskId: null, _lastGapTaskId: null, updateTaskCardActiveState() {},
  formatReviewCategoryCount() {return '';}, gapFillCountLabel() {return '';},
  getReviewSingleSeasonItems() {return [];}, filterResultCategory() {},
  isBatchCleanupSourceMode() {return true;}, updateSelectedCount() {}, renderModalCleanItems() {},
  currentMediaTab: 'tv', getNowTimestamp() {return '';}, findShowDisplayName(id) {return id;},
  taskList: [{id:'t', title:'测试', status:'completed', counts:{}, _seasonsLoaded:true,
    categories:{anomaly:[{anomalySubCategory:'pending_evidence', raw:{status:'read_failed'}}]}}],
  allSubscriptions: ['downloadable','already_queued','error','skipped','unchecked'].map((status,i) => ({
    id:i+1, media_type:'tv', clean_rule:'stalled', resource_status:status
  })),
  async runBatchPipeline(options) {
    for (const item of options.items) await options.processItem(item, 0, options.items.length, () => {}, undefined);
  }
};
vm.createContext(ctx);
for (const name of ['escapeHtml','selectTask','openCategoryBatchUnsubModal','renderCleanSeasonPreview',
  'openCleanPreview','confirmCleanFromPreview','closeModal','renderBatchDiscardPreview','renderBatchDiscardResult']) {
  const block = html.match(new RegExp('(async )?function ' + name + '\\([^]*?\\n    \\}'));
  assert(block, name);
  vm.runInContext(block[0],ctx);
}
vm.runInContext('let cleanPreviewSequence=0, confirmedCleanPlan=null;',ctx);

async function main() {
  await ctx.selectTask('t');
  assert.match(getElementById('catCountAnomaly').innerHTML,/需你确认 0 季 · 待核实 1 季/);
  ctx.taskList[0].categories.anomaly = [];
  await ctx.selectTask('t');
  assert.match(getElementById('catCountAnomaly').innerHTML,/^0 /);
  ctx.openCategoryBatchUnsubModal('partial_stalled');
  assert.equal(ctx.modalSelectedIds.size,0);
  ctx.allSubscriptions.push({id:8,media_type:'tv',clean_rule:'stalled',resource_status:'no_resource'});
  ctx.openCategoryBatchUnsubModal('partial_stalled');
  assert.deepEqual(Array.from(ctx.modalSelectedIds),[8]);

  let finishOld;
  const previews = id => ({ok:true,previews:[{
    season_record_id:id, show_name:'样本', season_number:1, to_keep:[{name:'保留.mkv'}],
    to_delete:[{name:'旧版.mkv'}],can_clean:true,plan_id:'plan-'+id
  }]});
  ctx.api = async (url, opts) => {
    const input=JSON.parse(opts.body);
    calls.push({url,input});
    if(url.endsWith('clean-preview')) {
      if(input.season_record_ids[0]==='old')return new Promise(resolve => {finishOld=resolve;});
      return previews('new');
    }
    return {ok:true,message:'已核验'};
  };
  const old=ctx.openCleanPreview('old');
  await ctx.openCleanPreview(['new','unavailable']);
  finishOld(previews('old')); await old;
  const body=getElementById('cleanPreviewBody').innerHTML;
  assert(body.includes('保留.mkv') && body.includes('旧版.mkv') && body.includes('本次跳过'));
  await ctx.confirmCleanFromPreview();
  await ctx.confirmCleanFromPreview();
  const writes=calls.filter(call => call.url.endsWith('/clean'));
  assert.equal(writes.length,1);
  assert.equal(writes[0].input.plan_id,'plan-new');
  assert.deepEqual(writes[0].input.season_record_ids,['new']);

  await ctx.openCleanPreview('new');
  const messages = [];
  let cleanupResult;
  ctx.api = async () => ({ok:false, outcome:'partial', message:'部分执行', warnings:['一','二','<三>']});
  ctx.runBatchPipeline = async options => {
    cleanupResult = await options.processItem(options.items[0], 0, 1, s => messages.push(s));
  };
  await ctx.confirmCleanFromPreview();
  assert.equal(cleanupResult.partial, true);
  assert.equal(cleanupResult.skipped, false);
  assert(messages.some(s => s.includes('查看全部 3 项提醒') && s.includes('&lt;三&gt;')));

  const root={show_path:'/src/样本',season_paths:['/src/样本/S01'],files:[{path:'/src/样本/poster.jpg',size:35}],total_size_bytes:35};
  const plan=ctx.renderBatchDiscardPreview({message:'已预览',items:[],show_roots:[root]});
  assert(plan.includes('poster.jpg') && plan.includes('1 个剧集外层') && plan.includes('35 B'));
  const done=ctx.renderBatchDiscardResult({message:'已完成本季',show_root_results:[{show_path:root.show_path,message:'外层附件变化，已保留'}]});
  assert(done.includes('外层附件变化，已保留'));
  console.log('通过：异常计数、订阅预选、清理预览竞态与提交、剧根确认和回执');
}
main().catch(error => {console.error(error);process.exitCode=1;});
