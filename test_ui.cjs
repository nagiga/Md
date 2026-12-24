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
 el('requireHand').checked=true;
 el('preferLinks').value='1';
 el('buildMode').value='auto';
 el('templates').checked=false;
 el('aiKey').value='dummy';
 el('maxNodes').value='20000';
 const run=el('startBtn').onclick();
 assert(el('startBtn').disabled);
 el('cancelBtn').onclick();
 await run;
 assert(cancel);
 assert(el('progText').textContent.includes('已取消'));
 assert.strictEqual(posted.templates,false);
 assert.strictEqual(posted.require_hand,true);
 assert.strictEqual(posted.prefer_links,true);
 assert(!('min_links' in posted) && !('max_links' in posted));
 assert.strictEqual(posted.auto_bridge,true);
 el('buildMode').value='fixed';
 el('buildMode').onchange();
 assert.strictEqual(el('openOptions').hidden,true);
 global.fetch=async url=>({ok:true,json:async()=>url==='/api/search'?{job_id:'demo'}:{
   done:true, exploration:{candidates:40,tested:3,replanned:1},routes:['First','Second'].map((name,i)=>({
    deck:{main:[11+i,11+i],extra:[13+i]},start_hand:[{code:11}], hand_usage:[{step:1,name:'GMX',action:'手牌效果'}],link_path:['A','B','C','D'],link_count:4,added_main:[{code:11+i,name}],added_extra:[],final_field:[],final_grave:[],final_hand:[],steps:['test']
   }))
 }});
 await el('startBtn').onclick();
 assert(el('autoAddedBox').innerHTML.includes('First'));
 assert(el('routeView').innerHTML.includes('GMX（第 1 步'));
 assert(el('routeView').innerHTML.includes('A → B → C → D'));
 pickRoute(1);
 assert(el('autoAddedBox').innerHTML.includes('Second'));
 assert(!el('autoAddedBox').innerHTML.includes('First'));
 assert(el('exploration').textContent.includes('重組 1 次'));
 assert.equal(posted.hand_codes.length,3);
 assert.equal(posted.ai_api_key,'');
 assert(!el('startBtn').disabled);

 assert.equal(routeYdk({deck:{main:[1,1,2],extra:[3,3]}}),'#created by MD Solver V5\n#main\n1\n1\n2\n#extra\n3\n3\n!side\n');
 assert.equal(el('exportYdk').disabled,false);
 assert.equal(posted.build_mode,'auto');
 console.log('UI checks passed');
})().catch(e=>{console.error(e);process.exitCode=1});
