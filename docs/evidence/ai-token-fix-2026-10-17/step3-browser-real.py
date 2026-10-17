"""External Chrome, HTTPS isolated QA app, genuine provider; no API/provider mocks.
Credentials and DB snapshot live outside repository under .private.
"""
import json,time
from pathlib import Path
from playwright.sync_api import sync_playwright
PRIVATE=Path('/home/project/.private/ai-token-acceptance-20261017')
OUT=Path(__file__).parent
AUTH=json.loads((PRIVATE/'qa-auth.json').read_text())
BASE='https://itcakes.ru:8448'
checks=[]
def save():
 (OUT/'step3-browser-real.json').write_text(json.dumps({'mode':'external_chrome_real_https_backend_real_provider','base':BASE,'checks':checks},ensure_ascii=False,indent=2))
def record(name,**data):
 checks.append({'case':name,**data});save();print(json.dumps(checks[-1],ensure_ascii=False),flush=True)
def call(page,path,method='GET',body=None,key=None,form=False):
 return page.evaluate('''async a=>{let headers={Authorization:'Bearer '+localStorage.getItem('token')};if(a.key)headers['Idempotency-Key']=a.key;let body;if(a.form){body=new FormData();Object.entries(a.body||{}).forEach(([k,v])=>body.append(k,v))}else if(a.body!==null){headers['Content-Type']='application/json';body=JSON.stringify(a.body)}let r=await fetch('/api'+a.path,{method:a.method,headers,body});return {status:r.status,data:await r.json()}}''',{'path':path,'method':method,'body':body,'key':key,'form':form})
def connect(p,viewport=None):
 port,endpoint=Path('/home/project/browser/profile/DevToolsActivePort').read_text().splitlines()
 b=p.chromium.connect_over_cdp(f'ws://127.0.0.1:{port}{endpoint}');c=b.new_context(viewport=viewport or {'width':1440,'height':1000})
 c.add_init_script('if(window===window.top){localStorage.setItem("token",'+json.dumps(AUTH['token'])+');localStorage.setItem("selected_channel",'+json.dumps(AUTH['tc'])+');sessionStorage.setItem("testWarningDismissed","1");}')
 return b,c,c.new_page()
if __name__=='__main__':
 with sync_playwright() as p:
  b,c,page=connect(p);errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
  page.goto(BASE+'/content');page.get_by_role('button',name='Создать пост',exact=True).first.wait_for();
  for _ in range(8):
   close=page.get_by_role('button',name='Закрыть',exact=True)
   if not close.count(): break
   close.first.click();page.wait_for_timeout(300)
  page.get_by_role('button',name='Создать пост',exact=True).first.click();page.get_by_role('button',name='🪄 Сгенерировать',exact=True).click()
  print('Modal:',page.locator('body').inner_text()[-2100:],flush=True)
  page.get_by_placeholder('Например: пост-анонс новой услуги уборки квартир с УТП и призывом записаться').fill('Напиши короткий пост на русском: три совета по уходу за домашними растениями. Без рекламы, до 500 знаков.')
  with page.expect_response(lambda r:'/ai-post/' in r.url and 'generate-text' in r.url,timeout=300000) as pending:
   page.get_by_role('button',name='Сгенерировать (10 ИИт)',exact=True).click()
  response=pending.value;data=response.json();key=response.request.headers.get('idempotency-key')
  page.wait_for_timeout(500);page.screenshot(path=str(OUT/'step3-real-text-desktop.png'))
  record('real_text_via_ui',http_status=response.status,success=data.get('success'),text_length=len(data.get('message_text','')),key_present=bool(key))
  (PRIVATE/'text-result.json').write_text(json.dumps({'data':data,'key':key}))
  if data.get('success'):
   replay=call(page,'/ai-post/'+AUTH['tc']+'/generate-text','POST',{'prompt':'Напиши короткий пост на русском: три совета по уходу за домашними растениями. Без рекламы, до 500 знаков.','description':'','use_channel_style':'false'},key,True)
   record('real_text_successful_replay',http_status=replay['status'],same_result=replay['data']==data)
  record('page_errors',errors=errors)
  c.close()
