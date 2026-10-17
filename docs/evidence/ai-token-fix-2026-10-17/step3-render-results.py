"""Render real persisted QA results at desktop/mobile widths; no mocks or explicit mutations."""
import importlib.util,json,re
from pathlib import Path
from playwright.sync_api import sync_playwright
spec=importlib.util.spec_from_file_location('h',Path(__file__).with_name('step3-browser-real.py'));h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
O=h.OUT;results=[]
def entry(page,name,width,**extra):
 metrics=page.evaluate('({width:innerWidth,clientWidth:document.documentElement.clientWidth,scrollWidth:document.documentElement.scrollWidth,mobile:matchMedia("(max-width:768px)").matches})')
 if name!='generated-image':
  assert metrics['width']==width and width-20<=metrics['clientWidth']<=width,metrics
  assert metrics['mobile']==(width<768),metrics
  assert metrics['scrollWidth']<=width,metrics
 else:
  extra['native_image_viewer']=True
 results.append({'case':name,'viewport':metrics,**extra});(O/'step3-render-results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))
 page.screenshot(path=str(O/f'step3-{name}-{width}.png'));print(name,width,flush=True)
with sync_playwright() as p:
 for width,height in ((1440,1000),(390,844)):
  b,c,page=h.connect(p,{'width':width,'height':height});cdp=c.new_cdp_session(page);errors=[];mutations=[]
  page.on('pageerror',lambda e:errors.append(str(e)))
  page.on('request',lambda r:mutations.append({'url':r.url,'method':r.method}) if r.method not in ('GET','OPTIONS') and '/api/announcements/' not in r.url else None)
  def size():cdp.send('Emulation.setDeviceMetricsOverride',{'width':width,'height':height,'deviceScaleFactor':1,'mobile':width<768})
  page.goto(h.BASE+'/ai-design');size();page.wait_for_timeout(700)
  for _ in range(8):
   close=page.get_by_role('button',name='Закрыть',exact=True)
   if not close.count():break
   close.first.click();page.wait_for_timeout(200)
  page.locator('.aid-card').first.wait_for(timeout=15000);page.locator('.aid-card').first.click();page.get_by_role('status').filter(has_text='Публикация закрепа не подтверждена').wait_for(timeout=15000)
  page.wait_for_timeout(400);size();entry(page,'saved-lm',width,publication='draft, warning visible')
  page.goto(h.BASE+'/ai-landing');size();page.get_by_text('Комнатные растения',exact=True).first.wait_for(timeout=15000);page.get_by_text('Комнатные растения',exact=True).first.click();frame=page.frame_locator('iframe[title="Landing Preview"]');frame.locator('body').wait_for(timeout=15000);text=frame.locator('body').inner_text();assert len(text)>100,text;size();entry(page,'saved-landing',width,rendered_text_length=len(text))
  page.goto(h.BASE+'/content');size();page.get_by_role('tab',name=re.compile('ИИ Контент')).click();summary=page.get_by_role('status').filter(has_text='Списано 242');summary.wait_for(timeout=20000);assert '29/30' in summary.inner_text();assert 'Ошибок: 1' in summary.inner_text();size();entry(page,'saved-content-partial',width,summary=summary.inner_text())
  page.reload();size();page.get_by_role('tab',name=re.compile('ИИ Контент')).click();page.get_by_role('status').filter(has_text='Списано 242').wait_for(timeout=20000);size();entry(page,'content-reload',width)
  page.goto(h.BASE+'/ai-tokens');size();r=h.call(page,'/billing/ai-tokens');balance=r['data']['balance'];page.get_by_text(re.compile(str(balance)[0:1]+r'[\s\u00a0]?'+str(balance)[1:])).last.wait_for(timeout=15000);size();entry(page,'balance',width,api_balance=balance)
  image=json.loads((O/'step3-real-scenarios.json').read_text())['image']['data']['image_url'];page.goto(h.BASE+image);size();page.locator('img').wait_for();dimensions=page.locator('img').evaluate('(i)=>({width:i.naturalWidth,height:i.naturalHeight,loaded:i.complete})');assert dimensions['width']>100 and dimensions['loaded'];size();entry(page,'generated-image',width,image=dimensions)
  unexpected=[r for r in mutations if not r['url'].endswith('/api/channels/scan')];assert not errors,errors;assert not unexpected,unexpected;results.append({'case':'no_script_errors_or_token_mutations','width':width,'page_errors':errors,'token_mutations':unexpected,'automatic_channel_scan_requests':len(mutations)});(O/'step3-render-results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2));c.close()
