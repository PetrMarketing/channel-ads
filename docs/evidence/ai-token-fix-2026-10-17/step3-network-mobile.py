"""Real provider response discarded at browser boundary; no fake provider response."""
import importlib.util,json,time
from pathlib import Path
from playwright.sync_api import sync_playwright
spec=importlib.util.spec_from_file_location('h',Path(__file__).with_name('step3-browser-real.py'));h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
P=h.PRIVATE;OUT=h.OUT;report={};prompt='Два коротких совета по поливу фикуса. На русском языке, до 300 знаков. Проверка восстановления запроса.'
def count():return len((P/'provider-calls.jsonl').read_text().splitlines())
def save(): (OUT/'step3-network-mobile.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
def open_modal(page):
 page.get_by_role('button',name='Создать пост',exact=True).first.click();page.get_by_role('button',name='🪄 Сгенерировать',exact=True).click();page.get_by_placeholder('Например: пост-анонс новой услуги уборки квартир с УТП и призывом записаться').fill(prompt)
with sync_playwright() as p:
 b,c,page=h.connect(p,{'width':390,'height':844});page.goto(h.BASE+'/content');cdp=c.new_cdp_session(page)
 def size():cdp.send('Emulation.setDeviceMetricsOverride',{'width':390,'height':844,'deviceScaleFactor':1,'mobile':True})
 size();page.wait_for_timeout(1000)
 for _ in range(8):
  close=page.get_by_role('button',name='Закрыть',exact=True)
  if not close.count():break
  close.first.click();page.wait_for_timeout(300)
 open_modal(page)
 def drop(route):
  r=route.fetch(timeout=300000);data=r.json();report['discarded_response']={'status':r.status,'success':data.get('success'),'message_text_length':len(data.get('message_text','')),'boundary':'actual backend response dropped after commit; provider not mocked'}
  (P/'network-result.json').write_text(json.dumps(data));route.abort('failed');save()
 pattern='**/api/ai-post/*/generate-text';page.route(pattern,drop)
 page.get_by_role('button',name='Сгенерировать (10 ИИт)',exact=True).click()
 page.get_by_text('Ошибка сети — результат мог сохраниться.',exact=False).first.wait_for(timeout=300000)
 page.screenshot(path=str(OUT/'step3-network-loss-mobile.png'));report['network_error_visible']=True;save();page.unroute(pattern,drop)
 page.reload();size();page.wait_for_timeout(1000);open_modal(page);n=count()
 with page.expect_response(lambda r:'/ai-post/' in r.url and 'generate-text' in r.url,timeout=300000) as pending:
  page.get_by_role('button',name='Сгенерировать (10 ИИт)',exact=True).click()
 r=pending.value;data=r.json();page.wait_for_timeout(700);report['replay_after_reload']={'status':r.status,'same_result':data==json.loads((P/'network-result.json').read_text()),'provider_calls_added':count()-n};save();page.screenshot(path=str(OUT/'step3-network-recovered-mobile.png'))
 size();report['layout']=page.evaluate('({innerWidth,clientWidth:document.documentElement.clientWidth,scrollWidth:document.documentElement.scrollWidth,mobile:matchMedia("(max-width:768px)").matches})');save();print(json.dumps(report,ensure_ascii=False),flush=True);c.close()
