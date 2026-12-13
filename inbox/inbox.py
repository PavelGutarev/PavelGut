"""Private reader for the callback service. The lead database is read-only here."""
from collections import deque
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import secrets
import sqlite3
import sys
import time

ORIGIN = "https://komdir-ai.ru"
PAGE = "/api/leads/config?inbox"
API = "/api/leads?inbox"
COOKIE = "__Host-kdInbox"
HOUR = 3600
DAY = HOUR * 24
PAIR = HOUR * 6
SESSION = DAY * 90
IDLE = DAY * 30
MAX_DEVICES = 8
BOOK = 'inbox.sqlite3'
HTML = Path(__file__).with_name('inbox.html').read_text(encoding="utf-8")
RECENT = deque(maxlen=150)
SCHEMA = """
CREATE TABLE IF NOT EXISTS device (
 digest TEXT PRIMARY KEY NOT NULL,
 label TEXT UNIQUE NOT NULL,
 platform TEXT NOT NULL,
 created INTEGER NOT NULL,
 approved INTEGER,
 used INTEGER
);
CREATE TABLE IF NOT EXISTS mark (
 key TEXT PRIMARY KEY NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('new','work','done')),
 changed INTEGER NOT NULL
);
"""

def key(text):
    return sha256(text.encode("utf-8")).hexdigest()

def cookie_id(req):
    fields = [c.strip()[len(COOKIE)+1:] for raw in req.headers.get_all("Cookie",[])
              for c in raw.split(';') if c.strip().startswith(COOKIE+'=')]
    if len(fields) == 1 and re.fullmatch('[a-f0-9]{64}',fields[0]):
        return key(fields[0])
    return ''

def make_cookie(token='', age=0):
    return f'{COOKIE}={token}; Max-Age={age}; Secure; HttpOnly; SameSite=Strict; Path=/'

def device_kind(ua):
    for platform, word in [('iPhone','iPhone'),('iPad','iPad'),('Android','Android'),
                           ('Windows','Windows'),('Mac','Macintosh'),('Linux','Linux')]:
        if word in ua:
            return platform
    return 'Браузер'

def prune(db, now):
    db.execute("""DELETE FROM device WHERE
       (used IS NULL AND created<=?) OR approved<=? OR used<=?""",
       (now-PAIR,now-SESSION,now-IDLE))
    db.execute("DELETE FROM mark WHERE changed<=?", (now-90*DAY,))

def approve(db, label, now):
    if not re.fullmatch('[A-F0-9]{12}',label):
        return False
    if db.execute("SELECT COUNT(*) FROM device WHERE approved IS NOT NULL").fetchone()[0]>=MAX_DEVICES:
        return False
    return db.execute("""UPDATE device SET approved=? WHERE label=?
                         AND created>? AND approved IS NULL""", (now,label,now-PAIR)).rowcount == 1

def enroll(db, req, now):
    peer = key(req.headers.get('X-Forwarded-For','').split(',')[-1].strip())
    while RECENT and RECENT[0][0] <= now-600:
        RECENT.popleft()
    if (len(RECENT)>=150 or sum(p==peer for t,p in RECENT)>=8 or
        db.execute('SELECT count(*) FROM device WHERE approved IS NULL').fetchone()[0] >= 800):
        return 429, {'error':'limit'}, None
    RECENT.append((now,peer))
    label = secrets.token_hex(6).upper()
    token = secrets.token_hex(32)
    db.execute("INSERT INTO device(digest,label,platform,created) VALUES(?,?,?,?)",
               (key(token),label,device_kind(req.headers.get('User-Agent','')),now))
    return 200, {'view':'pending','label':label}, make_cookie(token,PAIR)

def read_db(source):
    return sqlite3.connect(source.absolute().as_uri()+'?mode=ro', uri=True, timeout=1)

def listing(source, book, offset, now):
    with closing(read_db(source)) as conn:
        conn.row_factory=sqlite3.Row
        rows=conn.execute("""SELECT id,submitted_at,service,action,name,phone,team,crm,telephony
            FROM leads WHERE submitted_at > datetime('now','-90 days')
            ORDER BY submitted_at DESC, rowid DESC LIMIT 201 OFFSET ?""",(offset,)).fetchall()
    states=dict(book.execute('SELECT key,state FROM mark'))
    items=[]
    for row in rows[:200]:
        item=dict(row)
        item['state']=states.get(key(item['id']),'new')
        item['test']=(item['phone']=='+70000000000' and item['name'].lower().startswith('тест '))
        items.append(item)
    return dict(view='ready',items=items,more=len(rows)>200,at=now)

def dispatch(req, data, source, book, now):
    action=data.get('op')
    identity=cookie_id(req)
    device=book.execute('SELECT label,approved,used FROM device WHERE digest=?',(identity,)).fetchone()
    if action=='logout':
        book.execute('DELETE FROM device WHERE digest=?',(identity,))
        return 200, {'view':'lock'}, make_cookie()
    if not device:
        if action=='pair':
            return enroll(book,req,now)
        if action=='state':
            return 200, {'view':'lock'}, None
        return 401, {'error':'locked'}, None
    label,approved,used=device
    if not approved:
        if action in ('state','pair'):
            return 200, {'view':'pending','label':label}, None
        return 401, {'error':'locked'}, None
    refresh=None
    if not used:
        # Never authenticate a data request with a pending credential.
        if action!='state':
            return 401, {'error':'locked'}, None
        fresh=secrets.token_hex(32)
        book.execute("UPDATE device SET digest=?,used=? WHERE digest=?",(key(fresh),now,identity))
        refresh=make_cookie(fresh,SESSION)
    elif now-used>=300:
        book.execute("UPDATE device SET used=? WHERE digest=?",(now,identity))
    if action in ('pair','state'):
        return 200, {'view':'ready','label':label}, refresh
    if action=='list':
        offset=data.get('offset',0)
        if type(offset) is int and 0<=offset<=10000000:
            return 200, listing(source,book,offset,now), None
    if action=='mark':
        uid,state=data.get('id'),data.get('state')
        if isinstance(uid,str) and len(uid)==36 and state in ('new','work','done'):
            with closing(read_db(source)) as conn:
                found=conn.execute("SELECT 1 FROM leads WHERE id=? AND submitted_at>datetime('now','-90 days')",(uid,)).fetchone()
            if not found:
                return 404, {'error':'expired'}, None
            book.execute("""INSERT INTO mark VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET state=excluded.state,changed=excluded.changed""",
                         (key(uid),state,now))
            return 200, {'ok':True}, None
    if action=='devices':
        rows=book.execute("""SELECT label,platform,approved,used FROM device
                WHERE approved IS NOT NULL ORDER BY approved DESC""")
        return 200, {'devices':[dict(label=l,platform=p,approved=a,used=u,current=l==label)
                                for l,p,a,u in rows]}, None
    other=data.get('label','')
    if action in ('approve','remove') and isinstance(other,str) and other!=label:
        if action=='approve':
            ok=approve(book,other,now)
        else:
            ok=book.execute('DELETE FROM device WHERE label=? AND approved IS NOT NULL',(other,)).rowcount
        if ok:
            return 200, {'ok':True}, None
        return 409, {'error':'pairing'}, None
    return 400, {'error':'input'}, None

def call(req, source):
    if (req.headers.get('Origin')!=ORIGIN or req.headers.get('Sec-Fetch-Site','same-origin')!='same-origin'
        or req.headers.get('X-KD-Inbox')!='1' or req.headers.get_content_type()!='application/json'):
        return 403, {'error':'origin'}, None
    size=req.headers.get('Content-Length','')
    if not re.fullmatch('[0-9]{1,4}',size) or not 1<=int(size)<=1024:
        return 400, {'error':'input'}, None
    try:
        data=json.loads(req.rfile.read(int(size)).decode('utf-8'))
    except (ValueError,RecursionError):
        data=None
    if type(data) is not dict:
        return 400, {'error':'input'}, None
    with closing(sqlite3.connect(source.with_name(BOOK),timeout=1)) as book:
        book.executescript(SCHEMA)
        book.execute("PRAGMA secure_delete=ON")
        with book:
            now=int(time.time())
            prune(book,now)
            return dispatch(req,data,source,book,now)

def handle(req, source):
    html=req.command=='GET' and req.path==PAGE
    if not html and not (req.command=='POST' and req.path==API):
        return False
    cookie=None
    nonce=secrets.token_hex(20)
    if html:
        status=200
        body=HTML.replace('__NONCE__',nonce).encode('utf-8')
    else:
        try:
            status,data,cookie=call(req,source)
            body=json.dumps(data,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        except Exception as exc:
            print('Inbox request failed',type(exc).__name__,flush=True)
            status,body=503,b'{"error":"unavailable"}'
    req.send_response_only(status)
    req.send_header("Content-Type",('text/html' if html else 'application/json')+'; charset=utf-8')
    req.send_header("Cache-Control","private, no-store, max-age=0")
    req.send_header("Content-Security-Policy",
      f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    req.send_header("X-Frame-Options","DENY")
    req.send_header("X-Robots-Tag","noindex, nofollow, noarchive")
    req.send_header("Referrer-Policy","no-referrer")
    req.send_header("X-Content-Type-Options","nosniff")
    req.send_header("Cross-Origin-Resource-Policy","same-origin")
    req.send_header("Content-Length",str(len(body)))
    if cookie:
        req.send_header("Set-Cookie",cookie)
    req.end_headers()
    req.wfile.write(body)
    return True

def manage(path, label):
    # Local-only confirmation of an exact public device number. No blanket approval.
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri()+'?mode=rw',uri=True)) as book:
        with book:
            now=int(time.time())
            prune(book,now)
            if not approve(book,label.upper().replace('-',''),now):
                sys.exit('No matching pending device, expired request or device limit.')
        print('Device approved. Waiting for browser confirmation.')

if __name__=='__main__':
    os.umask(0o077)
    if len(sys.argv)==4 and sys.argv[1]=='approve':
        manage(Path(sys.argv[2]).with_name(BOOK),sys.argv[3])
    else:
        sys.exit('Usage: inbox.py approve <leads database path> <public device number>')
