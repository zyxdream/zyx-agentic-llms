/* Test-only normal signed-in Workspace UI. ChatGPT actions remain in the app.
 * The supported optional judge_models field is omitted only on admission;
 * products_replay.py supplies exactly two GPT-6.1 Sol judges after each turn. */
const fs=require('fs'),path=require('path'),crypto=require('crypto'),{execFileSync}=require('child_process');
const ROOT=path.resolve(__dirname,'../../..');
const {chromium}=require(path.join(ROOT,'frontend/node_modules/playwright'));
const RUN=path.resolve(process.argv[2]),ACTION=process.argv[3]||'prepare';
const cfg=JSON.parse(fs.readFileSync(path.join(RUN,'scenarios.json')));
const workflow=cfg.product_comparisons.find(w=>w.id==='umi-research');
const state=JSON.parse(fs.readFileSync(path.join(RUN,'state.json')));
const save=()=>fs.writeFileSync(path.join(RUN,'state.json'),JSON.stringify(state,null,2)+'\n');
const log=x=>{const v={at:new Date().toISOString(),...x};fs.appendFileSync(path.join(RUN,'browser-actions.jsonl'),JSON.stringify(v)+'\n');console.log(JSON.stringify(v));};
const hash=b=>crypto.createHash('sha256').update(b).digest('hex');
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const status=()=>JSON.parse(execFileSync(path.join(ROOT,'.venv/bin/python'),[path.join(__dirname,'products_replay.py'),RUN,'status'],{encoding:'utf8'}));
(async()=>{
 const port=JSON.parse(fs.readFileSync(path.join(RUN,'controlled-browser.json'))).port;
 const browser=await chromium.connectOverCDP('http://127.0.0.1:'+port,{noDefaults:true});
 try {
  const page=browser.contexts()[0].pages().find(p=>p.url().startsWith('http://localhost:3010/'));
  if(!page)throw Error('Signed-in Workspace evaluation tab missing.');
  page.setDefaultTimeout(30000);
  await page.setViewportSize({width:1440,height:1000});
  await page.reload({waitUntil:'domcontentloaded'});
  await page.getByRole('textbox',{name:'Message',exact:true}).waitFor();
  const expand=async()=>{const b=page.getByRole('button',{name:'Expand sidebar',exact:true});if(await b.isVisible())await b.click();};
  let c=state.product_case;
  if(!c){c=state.product_case={project_name:'UMI GPT-6.2 Medium products '+new Date().toISOString()};save();}
  if(!c.project_id){
   await expand();await page.getByRole('button',{name:'New project',exact:true}).click();
   await page.getByRole('textbox',{name:'Project name',exact:true}).fill(c.project_name);
   const pending=page.waitForResponse(r=>r.url().endsWith('/api/workspace/projects')&&r.request().method()==='POST');
   await page.getByRole('button',{name:'Create project',exact:true}).click();const r=await pending,v=await r.json();
   if(r.status()!==201)throw Error('Project creation failed '+r.status());c.project_id=v.id;save();
  }
  await expand();await page.getByRole('button',{name:'Open project '+c.project_name,exact:true}).click();
  if(!c.chat_id){
   const pending=page.waitForResponse(r=>r.url().includes('/projects/'+c.project_id+'/conversations')&&r.request().method()==='POST');
   await page.getByRole('button',{name:'New conversation in '+c.project_name,exact:true}).click();
   const r=await pending,v=await r.json();if(r.status()!==201)throw Error('Conversation creation failed '+r.status());
   c.chat_id=v.id;save();
  }
  await page.goto('http://localhost:3010/projects/'+c.project_id+'/conversations/'+c.chat_id,{waitUntil:'domcontentloaded'});
  await page.getByRole('textbox',{name:'Message',exact:true}).waitFor();
  if(!c.uploaded){
   const files=workflow.project_documents.map(k=>cfg.files[k]);
   if(files.length!==9)throw Error('Expected nine original UMI files.');
   for(const f of files)if(hash(fs.readFileSync(path.join(ROOT,f.path)))!==f.sha256)throw Error('Original input hash mismatch.');
   await page.locator('.workspace-main').getByRole('button',{name:'Project documents',exact:true}).click();
   const chooser=page.waitForEvent('filechooser');await page.getByRole('button',{name:'Upload files',exact:true}).click();
   const picker=await chooser;
   const pending=page.waitForResponse(r=>/\/upload-groups\/[^/]+\/files(?:\?|$)/.test(r.url())&&r.request().method()==='POST',{timeout:60000});
   await picker.setFiles(files.map(f=>path.join(ROOT,f.path)));
   const r=await pending,v=await r.json();if(r.status()!==202||v.failed?.length)throw Error('Upload failed '+r.status());
   c.uploaded=true;save();log({event:'uploaded',files:files.length,project_id:c.project_id,chat_id:c.chat_id});
  }
  const start=Date.now();let last=0;
  while(true){
   const preparations=status().preparations;
   if(preparations.some(p=>['failed','cancelled'].includes(p.status)))throw Error('Document preparation failed.');
   if(preparations.length===9&&preparations.every(p=>p.status==='ready'))break;
   if(Date.now()-start>20*60*1000)throw Error('Preparation observer timed out; do not resubmit.');
   if(Date.now()-last>30000){last=Date.now();log({event:'preparing',ready:preparations.filter(p=>p.status==='ready').length,total:preparations.length});}
   await sleep(3000);
  }
  if(ACTION==='prepare'){log({event:'ready',project_id:c.project_id,chat_id:c.chat_id});return;}
  const spec=workflow.turns.find(t=>t.id===ACTION);if(!spec)throw Error('Unknown turn.');
  if(state.turns.some(t=>t.id===ACTION))throw Error('Turn already recorded: no automatic resubmission.');
  const index=workflow.turns.indexOf(spec);
  for(const prior of workflow.turns.slice(0,index))if(!fs.existsSync(path.join(RUN,prior.id,'judge-summary.json')))throw Error('Earlier turn judges are not both complete.');
  const prompt=fs.readFileSync(path.join(RUN,spec.prompt_file),'utf8');if(hash(prompt)!==spec.prompt_sha256)throw Error('Prompt hash mismatch.');
  const form=page.locator('form.workspace-composer');
  await form.getByRole('button',{name:/^Model: /}).click();
  await page.getByRole('option',{name:'Compare products',exact:true}).click();
  const panel=page.getByRole('region',{name:'Compare products',exact:true});
  const model=panel.getByRole('button',{name:/^Model: /});
  if(await model.getAttribute('aria-label')!=='Model: OpenAI GPT-6.2 Sol'){
   await model.click();await page.getByRole('listbox',{name:'Choose Workspace model',exact:true}).getByRole('option',{name:/OpenAI GPT-6.2 Sol/}).click();
  }
  const product=panel.getByRole('button',{name:/^Product: /});
  if(!((await product.getAttribute('aria-label'))||'').includes('ChatGPT')){
   await product.click();await page.getByRole('listbox',{name:'Choose product',exact:true}).getByRole('option',{name:/ChatGPT \(Web\)/}).click();
  }
  for(const checkbox of await panel.getByRole('checkbox').all())await checkbox.uncheck();
  await panel.getByRole('checkbox',{name:'OpenAI GPT-6.2 Sol',exact:true}).check();
  // UI requires a checkbox; the API expressly supports omitted optional judges.
  // Use that admission, rather than executing unwanted 6.2/conditional judges.
  let intercepted=0;
  await page.route('**/conversations/'+c.chat_id+'/comparisons',async route=>{
   if(route.request().method()!=='POST')return route.continue();
   const body=route.request().postDataJSON();
   if(JSON.stringify(body.generator_models)!==JSON.stringify(['openai-sol','chatgpt-web']))throw Error('Unexpected generator selection.');
   delete body.judge_models;intercepted++;
   fs.writeFileSync(path.join(RUN,ACTION+'-admission-request.json'),JSON.stringify(body,null,2)+'\n');
   await route.continue({postData:JSON.stringify(body)});
  });
  await page.getByRole('textbox',{name:'Message',exact:true}).fill(prompt);
  await page.screenshot({path:path.join(RUN,ACTION+'-before-send.png')});
  const record={id:ACTION,clicked_at:new Date().toISOString()};state.turns.push(record);save();
  const pending=page.waitForResponse(r=>r.url().includes('/conversations/'+c.chat_id+'/comparisons')&&r.request().method()==='POST',{timeout:60000});
  const send=page.getByRole('button',{name:'Send',exact:true});
  if(!await send.isEnabled())throw Error('Compare products Send disabled.');
  await send.click();const r=await pending,v=await r.json();
  fs.writeFileSync(path.join(RUN,ACTION+'-admission.json'),JSON.stringify(v,null,2)+'\n');
  if(r.status()!==202||intercepted!==1)throw Error('Comparison admission failed '+r.status());
  if(v.judges?.length)throw Error('Unexpected application judge admitted.');
  record.comparison_id=v.run_id;state.status='running';save();
  log({event:'comparison_admitted',turn:ACTION,comparison_id:v.run_id,generators:v.generators,application_judges:0,external_judge_calls_planned:2});
 }finally{await browser.close();}
})().catch(e=>{log({event:'blocked',error:e.message});process.exit(1)});
