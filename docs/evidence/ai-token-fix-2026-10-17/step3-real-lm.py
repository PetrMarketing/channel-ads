"""Real design/LM generation; only QA applied status is prepared without messenger installation."""
import importlib.util,json,subprocess
from pathlib import Path
from playwright.sync_api import sync_playwright
spec=importlib.util.spec_from_file_location('h',Path(__file__).with_name('step3-browser-real.py'));h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
OUT=h.OUT;P=h.PRIVATE;A=h.AUTH;tc=A['tc'];sid=json.loads((OUT/'step3-real-scenarios.json').read_text())['design_id'];root=f'/ai-design/{tc}/session/{sid}'
report=OUT/'step3-real-lm.json';results=json.loads(report.read_text()) if report.exists() else {}
def save(name,data):
 results[name]=data;report.write_text(json.dumps(results,ensure_ascii=False,indent=2));print(name,json.dumps(data,ensure_ascii=False)[:350],flush=True)
def api(page,path,method='GET',body=None):return h.call(page,path,method,body)
with sync_playwright() as p:
 b,c,page=h.connect(p);page.goto(h.BASE+'/ai-design');page.wait_for_timeout(1000)
 for _ in range(8):
  close=page.get_by_role('button',name='Закрыть',exact=True)
  if not close.count():break
  close.first.click();page.wait_for_timeout(300)
 if 'applied_fixture' not in results:
  save('choose_avatar',api(page,root+'/choose-avatar','POST',{'index':0}));save('choose_description',api(page,root+'/choose-description','POST',{'index':0}))
  page.reload();page.get_by_role('button',name='Применить и продолжить',exact=True).wait_for(timeout=15000)
  with page.expect_response(lambda r:r.url.endswith('/apply'),timeout=20000) as pending:
   page.get_by_role('button',name='Применить и продолжить',exact=True).click()
  r=pending.value;save('disconnected_messenger_apply',{'status':r.status,'data':r.json()})
  page.get_by_text('Оформление сохранено, но установка не завершена:',exact=False).wait_for(timeout=10000)
  save('partial_apply_ui',{'error_visible':True,'remains_on_choose':page.get_by_role('button',name='Применить и продолжить',exact=True).count()==1})
  page.screenshot(path=str(OUT/'step3-partial-apply-desktop.png'))
  # Explicitly prepared transition is QA fixture only, never a claim of real MAX installation.
  subprocess.run(['docker','exec','ai-token-regression-pg','psql','-X','-U','postgres','-d','ai_token_acceptance_20261017','-v','ON_ERROR_STOP=1','-c',f"UPDATE ai_design_sessions SET status='applied' WHERE id={sid} AND user_id={A['user_id']} AND status='partial'"],check=True,capture_output=True)
  save('applied_fixture',{'qa_session_id':sid,'mode':'explicit_db_fixture_after_real_generation_and_failed_install','no_external_installation':True})
 if 'ideas' not in results:
  page.reload();page.get_by_text('Сгенерировать с нуля — пожелания',exact=True).wait_for(timeout=15000)
  save('applied_reload_lm_survey',True);page.screenshot(path=str(OUT/'step3-applied-lm-survey-desktop.png'))
  with page.expect_response(lambda r:r.url.endswith('/generate-lm-ideas'),timeout=300000) as pending:
   page.get_by_role('button',name='Сгенерировать идеи',exact=True).click()
  r=pending.value;save('ideas',{'status':r.status,'data':r.json()})
 if results.get('ideas',{}).get('data',{}).get('success') and 'content' not in results:
  save('choose_idea',api(page,root+'/choose-lm-idea','POST',{'index':0}))
  r=api(page,root+'/generate-lm-content','POST');save('content',{'status':r['status'],'success':r['data'].get('success'),'lm_length':len(r['data'].get('lm_content','')),'post_length':len(r['data'].get('post_text','')),'banner_url':r['data'].get('banner_url'),'error':r['data'].get('error')})
 if results.get('content',{}).get('success') and 'install' not in results:
  page.reload();page.get_by_role('button',name='Установить лид-магнит',exact=True).wait_for(timeout=15000);page.screenshot(path=str(OUT/'step3-lm-preview-desktop.png'))
  with page.expect_response(lambda r:r.url.endswith('/install-lm'),timeout=30000) as pending:
   page.get_by_role('button',name='Установить лид-магнит',exact=True).click()
  r=pending.value;save('install',{'status':r.status,'data':r.json()})
  page.get_by_role('status').filter(has_text='Публикация').wait_for(timeout=10000);page.screenshot(path=str(OUT/'step3-lm-completed-desktop.png'))
  r=api(page,root+'/install-lm','POST');save('install_replay',{'status':r['status'],'same_result':r['data']==results['install']['data']})
  save('completed_session',api(page,root))
 c.close()
