// Run with node test_ui.cjs. No live endpoint or API key required.
const assert=require('node:assert/strict'),fs=require('node:fs');
const html=fs.readFileSync('index.html','utf8');
const elements={};
global.document={getElementById:id=>elements[id]??={value:'',options:[],style:{},addEventListener(){},scrollIntoView(){}}};
global.window=global;
window.innerWidth=390;
let posted,cancel=false,queries=[];
global.fetch=async (url,opts={})=>{
 let body={};
 if(url.includes('/api/cards')){
   queries.push(url);
   body.cards=[{code:Number(new URL(url,'http://localhost').searchParams.get('q')),name:'測試'}];
   if(url.includes('36326160'))await new Promise(r=>setTimeout(r,15));
 }else if(url==='/api/search'){
   posted=JSON.parse(opts.body);
   body.job_id='abc';
 }else if(url.endsWith('/cancel'))cancel=true;
 else if(url.includes('abc'))body={done:true,cancelled:cancel,routes:[]};
 return {ok:true,json:async()=>body};
};
eval(html.split('<script>')[1].split('</script>')[0]);
(async()=>{
 const el=document.getElementById;
 const query=async q=>{el('filter').value=q;await loadPool(q)};
 await Promise.all([query('小紅'),query('小藍')]);
 assert(el('cardList').innerHTML.includes('73810864'));
 await query('小藍');assert.equal(queries.length,2);
 await query('小紅');assert(el('cardList').innerHTML.includes('36326160'));
 for(let i=0;i<4;i++)addPick(36326160);
 el('aiKey').value='dummy';
 el('maxNodes').value='20000';
 const run=el('startBtn').onclick();
 assert(el('startBtn').disabled);
 el('cancelBtn').onclick();
 await run;
 assert(cancel);
 assert.equal(posted.hand_codes.length,3);
 assert.equal(posted.ai_api_key,'');
 assert(!el('startBtn').disabled);
 assert(el('progText').textContent.includes('已取消'));
 console.log('UI checks passed');
})().catch(e=>{console.error(e);process.exitCode=1});
