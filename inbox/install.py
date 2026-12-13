"""Install the sidecar module next to the callback handler. Run from that directory."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import uuid

HERE=Path(__file__).resolve().parent
BASE=Path.cwd()
FILES=['inbox.html','inbox.py']
LOAD="""
def _inbox_load():
    import runpy
    try:
        return runpy.run_path(str(ROOT/'inbox.py'))['handle']
    except Exception as error:
        print('Inbox unavailable',type(error).__name__,flush=True)
        return None

_inbox=_inbox_load()

"""
def patch(source):
    def once(src,a,b):
        if src.count(a)!=1:
            raise RuntimeError('Unexpected base version: '+a[:32])
        return src.replace(a,b)
    source=once(source,'class Handler(http.server.BaseHTTPRequestHandler):',
                LOAD+'class Handler(http.server.BaseHTTPRequestHandler):')
    for verb,path in [('GET','/api/leads/config?inbox'),('POST','/api/leads?inbox')]:
        start='    def do_'+verb+'(self):\n'
        source=once(source,start,start+f"""        if self.path == '{path}':
            if _inbox is None:
                return self.respond(503)
            return _inbox(self,DB)
""")
    # Keep the optional fields on historical records. New leads must have all three.
    source=once(source,"    if not (slug in MAP['services']", "    if not (team and crm and tel):\n        return 400\n    if not (slug in MAP['services']")
    compile(source,'leads.py','exec')
    return source

def replace(dest,raw):
    with tempfile.NamedTemporaryFile(dir=BASE,delete=False) as t:
        t.write(raw)
        t.flush()
        os.fsync(t.fileno())
        os.fchmod(t.fileno(),0o644)
    os.replace(t.name, dest)

def restart(unit):
    subprocess.run(['systemctl','restart',unit+'.service'],check=True,timeout=22)

def check(path, want, payload=None):
    cmd=['curl','-sS','--max-time','7','--unix-socket',str(BASE/'leads.sock'),'-w','\n%{http_code}']
    if payload is not None:
        cmd+=['-H','Origin: https://komdir-ai.ru','-H','Content-Type: application/json',
              '-H','X-KD-Inbox: 1','--data-binary',json.dumps(payload)]
    out=subprocess.check_output(cmd+['http://localhost'+path])
    content,status=out.rsplit(b'\n',1)
    if int(status)!=want:
        raise RuntimeError('Health check failed '+str(status))
    return content

def validate(data):
    with tempfile.TemporaryDirectory() as test:
        root=Path(test)
        os.environ['STATE_DIRECTORY']=test
        for f in FILES:
            (root/f).write_bytes((HERE/f).read_bytes())
        for f in ['mapping.json','leads.sql']:
            (root/f).write_bytes((BASE/f).read_bytes())
        new=root/'leads.py'
        new.write_bytes(data)
        app=runpy.run_path(str(new))
        if app['DB'].parent!=root or not callable(app['_inbox']):
            raise RuntimeError('Isolated handler failed to load')
        app['init']()
        sample=dict(id=str(uuid.uuid4()),slug=next(iter(app['MAP']['services'])),
                    consent=True,name='Тест',phone='+70000000000',action='demo',
                    team='1–3',crm='Битрикс24',tel='Да')
        for field in ('team','tel','crm'):
            if app['save'](dict(sample,**{field:''}))!=400:
                raise RuntimeError('A required field was not checked')
        if app['save'](sample)!=201:
            raise RuntimeError('Isolated form test failed')
        with app['connect']() as db:
            if db.execute('select count(*) from leads').fetchone()[0]!=1:
                raise RuntimeError('Isolated save failed')
        print('Dry run OK. Only the temporary fixture was written.')

def install(unit, prefix, live):
    base=BASE/'leads.py'
    old=base.read_bytes()
    if not base.is_file() or base.is_symlink() or len(prefix)<16 or not hashlib.sha256(old).hexdigest().startswith(prefix):
        raise RuntimeError('Check current callback version')
    if any((BASE/f).exists() or (BASE/f).is_symlink() for f in FILES):
        raise RuntimeError('Inbox already exists')
    data=patch(old.decode('utf-8')).encode('utf-8')
    validate(data)
    if not live:
        return
    if not json.loads(check('/api/leads/config',200)).get('ready'):
        raise RuntimeError('Form not ready')
    backup=Path(tempfile.mkdtemp(prefix='callback-backup-',dir=BASE))/'leads.py'
    backup.write_bytes(old)
    if backup.read_bytes()!=old or base.read_bytes()!=old:
        raise RuntimeError('Backup or version check failed')
    print('Backup',backup.parent.name)
    try:
        for f in FILES:
            replace(BASE/f,(HERE/f).read_bytes())
        replace(base,data)
        restart(unit)
        ready=json.loads(check('/api/leads/config',200))
        page=check('/api/leads/config?inbox',200)
        state=json.loads(check('/api/leads?inbox',200,{'op':'state'}))
        denied=json.loads(check('/api/leads?inbox',401,{'op':'list'}))
        if (ready!={'ready':True} or b'id="lock"' not in page or
            state!={'view':'lock'} or denied!={'error':'locked'}):
            raise RuntimeError('Readiness or privacy test failed')
        print('Healthy. Callback ready. Anonymous reads denied.')
    except BaseException:
        replace(base,backup.read_bytes())
        restart(unit)
        check('/api/leads/config',200)
        print('Restored original handler.')
        raise

if __name__=='__main__':
    os.umask(0o077)
    if len(sys.argv)!=4 or sys.argv[3] not in ('check','install'):
        sys.exit('Usage: install.py <service> <base sha256 prefix> check|install')
    install(sys.argv[1],sys.argv[2],sys.argv[3]=='install')
