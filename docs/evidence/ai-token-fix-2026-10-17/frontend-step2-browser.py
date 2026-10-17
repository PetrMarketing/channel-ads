"""Local compiled UI regressions with explicit mocked API; no external provider or real DB."""
import json
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[3]
OUT=Path(__file__).parent
user={'id':1,'first_name':'Token Test','email':'token-test@example.invalid','ai_tokens':850,'onboarding_completed':True}
channel={'id':1,'tracking_code':'token-test','title':'Token test','billing_active':True,'platform':'max','max_users':100}
state={'status':'applied','id':1,'niche':'Тест','avatars':['data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='], 'descriptions':['Сохранённое описание'], 'chosen_description_index':0,'chosen_description':'Сохранённое описание','lm_content':'','lm_ideas':[]}
calls=[]
def mock(route):
    path=route.request.url.split('/api',1)[1]
    calls.append({'path':path,'method':route.request.method})
    data={'success':True}
    if path=='/auth/me': data['user']=user
    elif path in ('/channels','/channels/'): data['channels']=[channel]
    elif path=='/onboarding/state': data.update(skipped=True,finished=True,completed_steps=[])
    elif path=='/feature-visibility/': data['items']=[]
    elif path.endswith('/sessions'): data['sessions']=[state]
    elif path=='/ai-design/token-test/session/1': data['session']=state
    elif path=='/billing/ai-tokens': data.update(balance=user['ai_tokens'],purchases=[],usage=[])
    elif path.startswith('/ai-assistant/1'): data['task']={'id':1,'status':'done','plan_json':{'steps':[]},'steps_results':[{'tool':'test','success':True,'message':'Сохранённый результат'}]}
    elif path.endswith('/levels'): data.update(skills=[])
    route.fulfill(json=data)

with sync_playwright() as p:
    port, endpoint = Path('/home/project/browser/profile/DevToolsActivePort').read_text().strip().split('\n')
    browser=p.chromium.connect_over_cdp(f'ws://127.0.0.1:{port}{endpoint}')
    checks=[]; layouts=[]
    for viewport in ({'width':1440,'height':1000},{'width':390,'height':844}):
        context=browser.new_context(viewport=viewport)
        context.route('**/api/**',mock)
        context.route('http://127.0.0.1:5187/**', lambda route: route.fallback() if '/api/' in route.request.url else route.fulfill(path=str(ROOT/'frontend-react/dist'/route.request.url.split(':5187/',1)[1]) if '/assets/' in route.request.url else str(ROOT/'frontend-react/dist/index.html')))
        context.add_init_script('localStorage.setItem("token","isolated-ui-test");localStorage.setItem("selected_channel","token-test");localStorage.setItem("user",'+json.dumps(json.dumps(user))+');')
        page=context.new_page()
        cdp=context.new_cdp_session(page)
        def resize(): cdp.send('Emulation.setDeviceMetricsOverride', {**viewport, 'deviceScaleFactor':1, 'mobile':viewport['width']<768})
        resize()
        errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
        state.update(status='applied',lm_ideas=[],lm_content='',publication_status=None)
        page.goto('http://127.0.0.1:5187/ai-design'); resize();page.get_by_text('Сгенерировать с нуля — пожелания',exact=True).first.wait_for(timeout=15000)
        checks.append({'viewport':viewport,'case':'applied reload resumes lead magnet survey','passed':True})
        state.update(status='lm_generated',lm_content='Сохранённый лид-магнит',lm_post_text='Сохранённый пост',lm_ideas=[{'title':'Идея'}])
        page.reload(); resize();page.get_by_text('Сохранённый лид-магнит',exact=False).first.wait_for(timeout=15000)
        checks.append({'viewport':viewport,'case':'paid lead magnet preview restored','passed':True})
        state.update(status='completed',publication_status='draft',lead_magnet_id=1,pin_post_id=1)
        page.reload(); resize();page.locator('.aid-card').first.wait_for(timeout=15000)
        page.locator('.aid-card').first.click()
        page.get_by_role('status').filter(has_text='Публикация закрепа не подтверждена').wait_for(timeout=10000)
        page.wait_for_timeout(400)
        assert page.evaluate('matchMedia("(max-width:768px)").matches') == (viewport['width']<768)
        layouts.append({'viewport':viewport,'layout':page.evaluate('({width:innerWidth, clientWidth:document.documentElement.clientWidth, visualWidth:visualViewport.width, mobile:matchMedia("(max-width:768px)").matches, scrollWidth:document.documentElement.scrollWidth,sidebar:document.querySelector(".sidebar")?.className,rect:document.querySelector(".sidebar")?.getBoundingClientRect().toJSON(),transform:getComputedStyle(document.querySelector(".sidebar")).transform})')})
        page.screenshot(path=str(OUT/f'frontend-step2-design-{viewport["width"]}.png'),full_page=False)
        user['ai_tokens']=777
        page.goto('http://127.0.0.1:5187/ai-tokens'); resize()
        page.get_by_text('777',exact=True).last.wait_for(timeout=10000)
        page.screenshot(path=str(OUT/f'frontend-step2-balance-{viewport["width"]}.png'),full_page=False)
        checks.append({'viewport':viewport,'case':'purchase page reads current balance without payment','passed':True})
        # The legacy widget is currently not mounted by App; validate it in an isolated fixture.
        context.route('http://127.0.0.1:5187/widget.js',lambda route:route.fulfill(path='/tmp/token-step2-widget.js',content_type='text/javascript'))
        context.route('http://127.0.0.1:5187/widget',lambda route:route.fulfill(body='<div id="root"></div><script src="/widget.js"></script>',content_type='text/html'))
        context.add_init_script('sessionStorage.setItem("ai-assistant-task:token-test","1")')
        page.goto('http://127.0.0.1:5187/widget'); resize()
        page.get_by_title('ИИ-Помощник',exact=True).click()
        page.get_by_text('✅ Готово',exact=True).wait_for(timeout=10000)
        page.screenshot(path=str(OUT/f'frontend-step2-legacy-widget-{viewport["width"]}.png'),full_page=False)
        checks.append({'viewport':viewport,'case':'legacy widget reload reads persisted task without resubmitting','passed':True})
        assert not errors,errors
        checks.append({'viewport':viewport,'case':'completed history opens saved result and unconfirmed publication note','passed':True,'page_errors':errors})
        context.close()
    # Shared browser stays running; only the isolated contexts above are closed.
    assert not any(c['method']=='POST' and ('/ai-design/' in c['path'] or '/ai-assistant/' in c['path'] or '/billing/' in c['path']) for c in calls),calls
    (OUT/'frontend-step2-browser.json').write_text(json.dumps({'mode':'local_compiled_ui_mock_api','checks':checks,'layouts':layouts,'api_calls':calls},ensure_ascii=False,indent=2))
    print(json.dumps({'checks':len(checks),'passed':True}))
