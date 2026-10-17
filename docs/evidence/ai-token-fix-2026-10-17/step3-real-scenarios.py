"""Real provider QA, isolated cloned DB, external Chrome; no substituted responses."""
import importlib.util,json,time,asyncio,asyncpg
from pathlib import Path
from playwright.sync_api import sync_playwright
spec=importlib.util.spec_from_file_location('h',Path(__file__).with_name('step3-browser-real.py'));h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
P=h.PRIVATE;OUT=h.OUT;A=h.AUTH;tc=A['tc'];report=OUT/'step3-real-scenarios.json'
results=json.loads(report.read_text()) if report.exists() else {}
def save(name,value):
 results[name]=value;report.write_text(json.dumps(results,ensure_ascii=False,indent=2));print(name,json.dumps(value,ensure_ascii=False)[:450],flush=True);return value
def ok(r): return r['status']==200 and r['data'].get('success',False)
def api(page,path,method='GET',body=None,key=None): return h.call(page,path,method,body,key)
def provider_count(): return len((P/'provider-calls.jsonl').read_text().splitlines()) if (P/'provider-calls.jsonl').exists() else 0
def balance():
 import subprocess
 return int(subprocess.check_output(['docker','exec','ai-token-regression-pg','psql','-X','-U','postgres','-d','ai_token_acceptance_20261017','-Atc',f"SELECT ai_tokens FROM users WHERE id={A['user_id']}"]))
with sync_playwright() as p:
 b,c,page=h.connect(p);page.goto(h.BASE+'/content');page.wait_for_timeout(1000)
 for _ in range(8):
  close=page.get_by_role('button',name='Закрыть',exact=True)
  if not close.count(): break
  close.first.click();page.wait_for_timeout(300)
 if 'image' not in results:
  page.get_by_role('button',name='Создать пост',exact=True).first.click();page.get_by_role('button',name='🖼 ИИ Картинка',exact=True).click();prompt='Комнатное зелёное растение в белом горшке на светлом деревянном столе. Мягкий дневной свет. Без текста и людей.'
  page.get_by_placeholder('Например: молодая женщина-предприниматель работает за ноутбуком в светлой кофейне, утренний свет').fill(prompt)
  reqs=[];page.on('request',lambda r:reqs.append(r.url) if 'generate-image' in r.url else None)
  with page.expect_response(lambda r:'/ai-post/' in r.url and 'generate-image' in r.url,timeout=600000) as pending:
   button=page.get_by_role('button',name='Сгенерировать (10 ИИт)',exact=True);button.evaluate('(b)=>{b.click();b.click()}')
  response=pending.value;data=response.json();key=response.request.headers.get('idempotency-key');page.wait_for_timeout(700);page.screenshot(path=str(OUT/'step3-real-image-desktop.png'))
  save('image',{'status':response.status,'data':data,'double_click_requests':len(reqs)})
  if data.get('success'):
   n=provider_count();r=h.call(page,'/ai-post/'+tc+'/generate-image','POST',{'prompt':prompt,'format':'1:1'},key,True);save('image_replay',{'status':r['status'],'same_result':r['data']==data,'provider_calls_added':provider_count()-n})
 # Actual paid design. Avoid messenger install: check generated material and use explicit QA-only applied transition later.
 if 'design_id' not in results:
  r=api(page,f'/ai-design/{tc}/session','POST',{},'step3-design-20261017');save('design_create',r)
  if ok(r): save('design_id',r['data']['session_id'])
 if 'design_id' in results and 'design_generation' not in results:
  sid=results['design_id'];root=f'/ai-design/{tc}/session/{sid}'
  save('design_survey',api(page,root+'/survey','PUT',{'niche':'Уход за комнатными растениями','style':'минимализм','colors':['зелёный','белый'],'description':'Простой домашний уход','contact_link':'https://example.invalid/qa'}))
  r=page.evaluate('''async root=>{const headers={Authorization:'Bearer '+localStorage.getItem('token')};return await Promise.all(['generate-avatars','generate-descriptions'].map(async path=>{const r=await fetch(root+'/'+path,{method:'POST',headers});return {path,status:r.status,data:await r.json()}}))}''','/api'+root)
  save('design_generation',r)
 if 'landing_id' not in results:
  r=api(page,f'/ai-landing/{tc}/landing','POST',{},'step3-landing-20261017');save('landing_create',r)
  if ok(r):save('landing_id',r['data']['landing_id'])
 if 'landing_id' in results and 'landing_html' not in results:
  lid=results['landing_id'];root=f'/ai-landing/{tc}/landing/{lid}'
  save('landing_survey',api(page,root+'/survey','PUT',{'niche':'Комнатные растения','product':'Бесплатные советы по уходу','target_audience':'Начинающие цветоводы','design_style':'Зелёный минимализм','additional_info':'Тестовый макет, без форм и внешних скриптов. Короткая страница из трёх блоков.'}))
  r=api(page,root+'/generate-spec','POST');save('landing_spec',{'status':r['status'],'success':r['data'].get('success'),'length':len(r['data'].get('spec','')),'error':r['data'].get('error')})
  if ok(r):
   r=api(page,root+'/generate','POST');save('landing_html',{'status':r['status'],'success':r['data'].get('success'),'html_length':len(r['data'].get('html','')),'error':r['data'].get('error')})
  else:save('landing_html',{'not_attempted':'spec failed'})
 if 'content_id' not in results:
  r=api(page,f'/ai-content/{tc}/session','POST',{});save('content_create',r)
  if ok(r):save('content_id',r['data']['session_id'])
 if 'content_id' in results and 'content_started' not in results:
  sid=results['content_id'];root=f'/ai-content/{tc}/session/{sid}'
  save('content_brief',api(page,root+'/brief','PUT',{'topic':'Домашние комнатные растения: короткие полезные советы','goal_sales':0,'goal_warmup':50,'goal_activity':50,'posts_count':30,'first_post_time':'10:00','start_date':'2026-10-18'}))
  save('content_style',api(page,root+'/style','PUT',{'source':'text','text':'Пишите просто и кратко: один полезный совет, два предложения, без вступлений и рекламы. Пример: проверьте влажность грунта перед поливом. Если верхний слой сухой, полейте небольшим количеством воды.'}))
  save('content_quote',api(page,f'/ai-content/{tc}/cost?posts_count=30'))
  save('content_balance_before',balance())
  save('content_started',api(page,root+'/generate','POST',{},'step3-content-20261017'))
 if 'content_id' in results and 'content_final' not in results:
  root=f'/ai-content/{tc}/session/{results["content_id"]}'
  page.reload();save('content_reload','Browser reload while durable task active')
  deadline=time.time()+1200
  while time.time()<deadline:
   r=api(page,root+'/text-progress');d=r['data'];print('content progress',json.dumps(d,ensure_ascii=False)[:220],flush=True)
   if not d.get('in_progress'):
    save('content_final',r);save('content_balance_after',balance());break
   page.wait_for_timeout(4000)
  n=provider_count();r=api(page,root+'/generate','POST',{},'step3-content-20261017');save('content_replay',{'status':r['status'],'job_id':r['data'].get('job_id'),'provider_calls_added':provider_count()-n})
 save('final_balance',balance());c.close()
