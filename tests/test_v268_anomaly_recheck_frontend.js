const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
const html=fs.readFileSync('frontend/index.html','utf8');
const fn=html.match(/async function smartRecheckSelectedAnomalies\([^]*?\n    \}/)[0];
let calls=[],alerts=[], fail=false, refreshFail=false;
const ctx={currentTaskId:'t',anomalySmartRecheckBusy:false,taskList:[{id:'t',status:'completed'}],
 document:{querySelectorAll:()=>[{value:'a'},{value:'b'}]},findItemByRecordId:id=>({show:id,associatedRecords:[{id:id+'2'}]}),
 alert:m=>alerts.push(m),api:async(url,opts)=>{calls.push([url,JSON.parse(opts.body)]);if(fail)throw Error('lost response');return {ok:true};},
 loadTasks:async()=>{if(refreshFail)throw Error('refresh failed');},selectTask:async()=>{}};
vm.createContext(ctx);vm.runInContext(fn,ctx);
(async()=>{
 const btn={textContent:'智能核对所选',disabled:false,isConnected:true};
 await ctx.smartRecheckSelectedAnomalies(btn);
 assert.equal(calls.length,2);assert.deepEqual(calls[0][1].record_ids,['a','a2']);
 assert.equal(calls[0][1].fetch_remote,true);assert.match(alerts.at(-1),/核对完成 2 季/);
 calls=[];fail=true;await ctx.smartRecheckSelectedAnomalies(btn);
 assert.equal(calls.length,1);assert.match(alerts.at(-1),/未执行 1 季/);assert.equal(btn.disabled,false);
 fail=false;refreshFail=true;await ctx.smartRecheckSelectedAnomalies(btn);
 assert.match(alerts.at(-1),/核对完成 2 季.*列表刷新失败/);
 calls=[];ctx.anomalySmartRecheckBusy=true;await ctx.smartRecheckSelectedAnomalies(btn);assert.equal(calls.length,0);
 console.log('PASS: 逐季核对、关联记录、进度回执、断连停止、防重入与刷新失败');
})().catch(e=>{console.error(e);process.exitCode=1;});
