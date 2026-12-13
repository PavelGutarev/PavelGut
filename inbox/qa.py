from pathlib import Path
import tempfile, http.server, threading, ssl, http.client, sqlite3, json
from playwright.sync_api import sync_playwright
import inbox as app
import os, subprocess, uuid, datetime

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        if not app.handle(self,db): self.send_response(404);self.end_headers()
    do_POST=do_GET

def post(op,token='',origin=None,**extra):
    c=http.client.HTTPSConnection('localhost',port,context=ssl._create_unverified_context())
    c.request("POST",app.API,json.dumps(dict(op=op,**extra)),{
        'Content-Type':'application/json','Origin':origin or app.ORIGIN,
        'X-KD-Inbox':'1','Cookie':token})
    r=c.getresponse()
    result=r.status,json.loads(r.read()),r.getheader('Set-Cookie','').split(';')[0]
    c.close()
    return result

def add(name,phone,action='Демонстрация',delta=0):
    stamp=(datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(minutes=delta)).strftime('%Y-%m-%d %H:%M:%S')
    with sqlite3.connect(db) as conn:
        conn.execute('insert into leads values (?,?,?,?,?,?,?,?,?)',(str(uuid.uuid4()),stamp,'Построение отдела продаж',action,name,phone,'7–15','Битрикс24','Не знаю'))

def verify_browser(p,w):
    p.set_viewport_size(dict(width=w,height=860))
    p.screenshot(path='/tmp/desk-'+str(w)+'.jpg',full_page=True)
    overflow=p.evaluate("document.documentElement.scrollWidth-innerWidth")
    assert overflow<=0,(w,overflow)
    assert p.locator('.top h1').bounding_box()['x']+p.locator('.top h1').bounding_box()['width']<=p.locator('.controls').bounding_box()['x']+1 or w>=640, w

def sign(p):
    p.on('pageerror',lambda e: errors.append(str(e)))
    p.on('console',lambda msg:errors.append(msg.text) if msg.type=='error' and '401' not in msg.text else None)
    p.goto(app.ORIGIN+app.PAGE)
    p.locator('#pair').wait_for()
    p.locator('#pair').click()
    p.locator('#number').wait_for()
    return p.locator('#number').inner_text()

with tempfile.TemporaryDirectory() as folder:
    tmp=Path(folder)
    os.umask(0o077)
    db=tmp/'leads.sqlite3'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE leads(id text primary key,submitted_at text,service text,action text,name text,phone text,team text,crm text,telephony text)')
    add('Алексей','+70000000001',delta=40)
    add('Тест команды','+70000000000',delta=20)
    add('Старая запись','+70000000002',delta=92*24*60)
    original=db.read_bytes()
    cert=str(tmp/'qa.crt');keys=str(tmp/'qa.key')
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-keyout',keys,'-out',cert,'-days','1','-nodes','-subj','/CN=localhost'],capture_output=True,check=True)
    server=http.server.HTTPServer(('127.0.0.1',0),Handler)
    port=server.server_port
    app.ORIGIN='https://localhost:'+str(port)
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert,keys);server.socket=ctx.wrap_socket(server.socket,server_side=True)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    for op in ('list','approve','remove','devices','mark'):
        assert post(op)[0]==401
    assert post('state',origin='https://example.com')[0]==403
    _,req,cookie=post('pair')
    assert post('list',cookie)[0]==401
    assert post('approve',cookie,label=req['label'])[0]==401
    assert post('state',app.COOKIE+'='+req['label'])[1]=={'view':'lock'}
    app.manage(tmp/app.BOOK,req['label'])
    assert post('list',cookie)[0]==401
    _,res,cookie2=post('state',cookie)
    assert res['view']=='ready' and cookie!=cookie2 and cookie2
    assert post('list',cookie)[0]==401
    assert len(post('list',cookie2)[1]['items'])==2
    assert post('logout',cookie2)[0]==200 and post('list',cookie2)[0]==401
    print('Access, rotation, CSRF, expiry, logout OK')
    errors=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path='/tmp/chromium',args=['--no-sandbox'])
        p=browser.new_page(viewport=dict(width=390,height=844),is_mobile=True,has_touch=True,ignore_https_errors=True)
        p.set_default_timeout(11500)
        n=sign(p)
        p.screenshot(path='/tmp/desk-hand.jpg',full_page=True)
        assert not p.locator('#app').is_visible()
        subprocess.run(['python3','-IB','inbox.py','approve',str(db),n],check=True)
        p.locator('article').first.wait_for()
        assert p.locator('article').count()==2
        assert p.locator('[data-filter=new] strong').inner_text()=='1'
        assert p.locator('a[href^="tel:"]').count()==2
        for w in [390,320,360,375,410,430,480,640,768,1024,1440]:
            verify_browser(p,w)
        p.locator('[data-filter=new]').click()
        assert p.locator('article').count()==1
        p.locator('article select').select_option('work')
        p.locator('#empty').wait_for()
        p.reload()
        p.locator('article .work').wait_for()
        assert db.read_bytes()==original
        p.locator('#q').fill('000001')
        assert p.locator('article').count()==1
        p.locator('#q').fill('')
        p.locator('#sound').click()
        p.locator('#devices').click()
        q=browser.new_page(ignore_https_errors=True)
        code=sign(q)
        p.on('dialog',lambda dialog:dialog.accept())
        p.locator('#other').fill(code)
        p.locator('#add button').click()
        q.locator('article .work').wait_for()
        p.locator('.device button').click()
        p.locator('#close').click()
        q.reload()
        q.locator('#pair').wait_for()
        print('Mobile, status, filters, second device, revocation OK')
        add('Анна','+70000000003','Тест-драйв')
        p.locator('#bar').wait_for(timeout=20000)
        p.locator('#bar').click()
        assert p.locator('article').count()==3
        assert p.locator('article').first.locator('h3').inner_text()=='Анна'
        assert p.locator('[data-filter=new] strong').inner_text()=='1'
        p.locator('#devices').click();p.locator('#leave').click()
        p.locator('#pair').wait_for()
        assert not p.locator('article').count()
        print('Automatic refresh, logout, counters OK')
        browser.close()
        assert not errors,errors
    server.shutdown()
