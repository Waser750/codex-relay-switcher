"""Offline Codex route tests. Synthetic text, disposable CODEX_HOME and loopback only."""
import os,sys,shutil,pathlib,json,queue,threading,http.server,http.client,subprocess,tempfile,tomllib
from contextlib import contextmanager
from uuid import uuid4
Path=pathlib.Path
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tools")]
cli=os.environ.get("LAB_CLI") or shutil.which("codex.exe")
if not cli or not Path(cli).is_file(): sys.exit('Set LAB_CLI to the Codex CLI executable')
if not __debug__: sys.exit('Run without -O')
model='gpt-6.3-astra'
class Local(http.server.BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_POST(self):
        if not self.path.endswith('/responses'): return self.send_error(404)
        body=self.rfile.read(int(self.headers['Content-Length']))
        self.serve(body)
class Endpoint(Local):
    def serve(self,body):
        name=self.server.label
        if self.server.require_test_identity:
            if self.headers.get('Authorization')!='Bearer demo-'+name or self.headers.get('Cookie') or self.headers.get('ChatGPT-Account-Id'):
                return self.send_error(403,'identity mismatch')
            self.server.checked+=1
        self.server.requests.append((name,json.loads(body)))
        if self.server.fail: return self.send_error(400,'test rejection')
        ident="resp_"+uuid4().hex
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.end_headers()
        for kind,payload in [
          ('response.created',dict(response=dict(id=ident))),
          ('response.output_item.done',dict(item=dict(type='message',role='assistant',content=[dict(type='output_text',text=name+'_reply')]))),
          ('response.completed',dict(response=dict(id=ident,status='completed')))]:
            self.wfile.write(('data: '+json.dumps(dict(type=kind,**payload))+'\n\n').encode())

@contextmanager
def server(handler,name,requests):
    with http.server.ThreadingHTTPServer(('127.0.0.1',0),handler) as srv:
        srv.requests=requests
        srv.label=name
        srv.fail=False
        srv.require_test_identity=False
        srv.checked=0
        threading.Thread(target=srv.serve_forever,daemon=True).start()
        try: yield srv
        finally: srv.shutdown()

class Rpc(Exception): pass
class Native:
    def __init__(self,home,override):
        env={key:val for key,val in os.environ.items() if key.upper() in
             ('SYSTEMROOT','WINDIR','COMSPEC','PATH','PATHEXT','PROCESSOR_ARCHITECTURE','SYSTEMDRIVE','NUMBER_OF_PROCESSORS')}
        env.update(LAB_DUMMY_KEY='synthetic-client-only',CODEX_HOME=str(home/"home"),TEMP=str(home),TMP=str(home),USERPROFILE=str(home),
                   HTTP_PROXY='http://127.0.0.1:1',HTTPS_PROXY='http://127.0.0.1:1',NO_PROXY='127.0.0.1')
        self.p=subprocess.Popen([cli,'app-server','-c',override],env=env,cwd=home,stdin=-1,stdout=-1,stderr=-3,text=True,encoding='utf8')
        self.q=queue.Queue()
        threading.Thread(target=self.reader,daemon=True).start()
        self.n=0
        self.events=[]
    def reader(self):
        for line in self.p.stdout: self.q.put(json.loads(line))
        self.q.put(None)
    def call(self,method,**params):
        self.n+=1
        self.p.stdin.write(json.dumps(dict(id=self.n,method=method,params=params))+'\n')
        self.p.stdin.flush()
        while True:
            msg=self.q.get(timeout=15)
            if msg is None: raise RuntimeError('app-server stopped')
            if 'method' in msg:
                self.events.append(msg)
                continue
            assert msg['id']==self.n
            if 'error' in msg: raise Rpc(msg['error']['message'][:200])
            return msg['result']
    def turn(self,tid,text,ok=True,**kwargs):
        v=self.call('turn/start',threadId=tid,input=[dict(type='text',text=text)],**kwargs)
        while True:
            msg=self.events.pop(0) if self.events else self.q.get(timeout=15)
            if msg.get('method')!='turn/completed': continue
            p=msg['params']
            assert p['threadId']==tid and p['turn']['id']==v['turn']['id']
            assert p['turn']['status']==('completed' if ok else 'failed'),p['turn']['status']
            return
    def __enter__(self):
        self.call('initialize',clientInfo=dict(name='route_lab',version='1'),capabilities=dict(experimentalApi=True))
        return self
    def __exit__(self,*args):
        self.p.stdin.close()
        try:self.p.wait(6)
        except subprocess.TimeoutExpired:self.p.kill();self.p.wait()
        self.p.stdout.close()


class Checked(Endpoint):
    def serve(self,body):
        self.server.attempts+=1
        if self.headers.get('Authorization')!='Bearer demo-'+self.server.label:
            self.server.foreign=True
            return self.send_error(403)
        assert not any(self.headers.get(k) for k in ('Cookie','ChatGPT-Account-ID','X-Route-Key'))
        super().serve(body)


class FeatureEndpoint(Checked):
    def serve(self,body):
        s=self.server
        if getattr(s,'hold',False):
            s.hold=False
            s.started.set()
            assert s.release.wait(12)
        super().serve(body)


class App(Native):
    def __init__(self,h):
        env={k:v for k,v in os.environ.items() if k.upper() in
             ('SYSTEMROOT','WINDIR','COMSPEC','PATH','PATHEXT','SYSTEMDRIVE')}
        env.update(CRS_DATA=str(h),CRS_REAL_CLI=cli,CRS_PYTHON=sys.executable,CRS_RUN_ID='offline-test',
                   TEMP=str(h),TMP=str(h),USERPROFILE=str(h),CODEX_HOME=str(h/'home'),
                   HTTP_PROXY='http://127.0.0.1:1',HTTPS_PROXY='http://127.0.0.1:1',NO_PROXY='127.0.0.1')
        self.p=subprocess.Popen([h/'PickerHost.exe','app-server'],env=env,cwd=h,stdin=-1,stdout=-1,stderr=-3,
                                text=True,encoding='utf8',creationflags=subprocess.CREATE_NO_WINDOW)
        self.q=queue.Queue()
        threading.Thread(target=self.reader,daemon=True).start()
        self.n=0
        self.events=[]


def files(h):
    return list((h/'home/sessions').glob('*/*/*/rollout-*.jsonl'))


def run(callback):
    import build,vault
    with tempfile.TemporaryDirectory(dir=ROOT/'tests',prefix='isolated-') as tmp, \
            server(Checked,'A',obs:=[]) as a,server(FeatureEndpoint,'B',obs) as b:
        h=Path(tmp)/vault.NAME
        for srv in [a,b]:
            srv.foreign=False
            srv.attempts=0
            srv.require_test_identity=True
        vault.save(h, vault.settings(f'https://127.0.0.1:{b.server_port}','Local test',
                                     [model,'gpt-6.2-astra'],'demo-B'))
        (h/'home').mkdir()
        (h/'home/config.toml').write_text(f'model="{model}"\ncli_auth_credentials_store="file"\n[analytics]\nenabled=false\n',encoding='utf8')
        build.build(h/'PickerHost.exe')
        for name in ('vault.py','frontend.py','inline_images.py'):
            shutil.copyfile(ROOT/'src'/name,h/name)
        # Only the temporary copy talks HTTP to two fake services on loopback.
        src=(ROOT/'src/picker.py').read_text('utf8')
        assert src.count('http.client.HTTPSConnection')==1 and src.count('name="Relay Switcher",')==1
        src=src.replace('http.client.HTTPSConnection','http.client.HTTPConnection')
        src=src.replace('name="Relay Switcher",',f'name="Relay Switcher",base_url="http://127.0.0.1:{a.server_port}",')
        (h/'picker.py').write_text(src,encoding='utf8')
        callback(h,a,b,obs)
        assert not a.foreign and not b.foreign
