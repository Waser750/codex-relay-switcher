"""Route per-thread Codex requests, retaining native authentication for OpenAI."""
import http.client, http.server, os, pathlib, queue, secrets, sqlite3, subprocess, socket, ssl
import sys, threading, time, tomllib, urllib.parse, json, uuid, hashlib
from concurrent.futures import ThreadPoolExecutor
SOURCE=pathlib.Path(__file__).resolve().parent
sys.path.insert(0,str(SOURCE))
import inline_images, vault
ROOT=HOME=None  # Set only after validating the private data directory in main().
PROVIDER='crs_local'
LEGACY=('openai',)
PRED='composer_predictions'
TITLE='thread_title'
ARGS=['-c','model_provider="crs_local"','-c','model_providers.crs_local={name="Relay Switcher",wire_api="responses",requires_openai_auth=true,supports_websockets=false,request_max_retries=0,stream_max_retries=0}']
class Stop(Exception):pass
class RpcError(Exception):pass

def official_disconnect(error):
    """A native terminal transport failure permits new input, never a replay."""
    if not isinstance(error,dict):return False
    info=error.get('codexErrorInfo')
    if isinstance(info,dict):
        for kind in ('httpConnectionFailed','responseTooManyFailedAttempts',
                     'responseStreamConnectionFailed','responseStreamDisconnected'):
            detail=info.get(kind)
            if not isinstance(detail,dict):continue
            status=detail.get('httpStatusCode')
            if status is not None:return status in (408,429,500,502,503,504)
            if kind.startswith('responseStream'):return True
        return False
    if info not in (None,'other'):return False
    message=error.get('message')
    return isinstance(message,str) and message.startswith((
        'stream disconnected before completion: Transport error: network error:',
        'stream disconnected before completion: error sending request',
        'stream disconnected before completion: stream closed before response.completed',
        'stream disconnected before completion: idle timeout waiting for SSE',
        'stream disconnected before completion: request timed out'))

def db():
    conn=sqlite3.connect(ROOT/'choices.sqlite',timeout=3,isolation_level=None,check_same_thread=False)
    conn.execute('CREATE TABLE IF NOT EXISTS routes(id TEXT PRIMARY KEY,desired TEXT,actual TEXT,phase TEXT,stamp REAL,folder TEXT)')
    conn.execute("INSERT OR IGNORE INTO routes VALUES('new','openai','','new',0,'')")
    conn.execute('CREATE TABLE IF NOT EXISTS continuations(original TEXT PRIMARY KEY,child TEXT UNIQUE)')
    conn.execute('CREATE TABLE IF NOT EXISTS retained_sources(original TEXT PRIMARY KEY,child TEXT UNIQUE NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS image_turns(thread TEXT, turn TEXT, PRIMARY KEY(thread,turn))')
    return conn

def reset_cold_cache(conn):
    """Only the first overlapping backend can expire the previous run's cache."""
    if os.name!='nt':return
    import ctypes as ct, atexit
    kernel=ct.WinDLL('kernel32',use_last_error=True)
    kernel.CreateEventW.restype=ct.c_void_p
    name='Local\\CodexRelaySwitcher-'+hashlib.sha256(os.path.normcase(str(ROOT)).encode()).hexdigest()
    # Serialize event creation and the cold reset with other database writers.
    # All backends hold a handle until exit. The OS cleans up after crashes.
    conn.execute('BEGIN IMMEDIATE')
    try:
        ct.set_last_error(0)
        handle=kernel.CreateEventW(None,True,False,name)
        existed=ct.get_last_error()==183
        if handle:
            atexit.register(kernel.CloseHandle,ct.c_void_p(handle))
            if not existed:
                conn.execute("UPDATE routes SET actual='',phase='offline' WHERE id!='new'")
        conn.commit()
    except Exception:
        conn.rollback()
        raise

def select(conn,tid,route):
    if route not in ('relay','openai'):raise Stop('未知线路')
    cur=conn.execute("UPDATE routes SET desired=? WHERE id=? AND phase IN ('new','ready','offline')",(route,tid))
    return cur.rowcount==1

SPAWN=('thread_spawn','threadSpawn','collab_spawn')
def ancestry(gate,tid):
    # Only native thread/read or thread/started may populate this chain.
    seen=set()
    while tid not in gate.allowed:
        if not tid or tid in seen or len(seen)>=32:return None
        seen.add(tid)
        tid=gate.children.get(tid)
    return tid,len(seen)

def forget_children(gate,tid):
    tree=gate.children.copy()
    pending=[tid]
    while pending:
        parent=pending.pop()
        for child,origin in list(tree.items()):
            if origin==parent:
                pending.append(child)
                tree.pop(child)
                gate.children.pop(child,None)
                getattr(gate,'spawn_turns',{}).pop(child,None)

def observe_child(gate,t):
    source=t.get('source')
    sub=source.get('subAgent') if isinstance(source,dict) else None
    spawn=sub.get('thread_spawn') if isinstance(sub,dict) else None
    if not isinstance(spawn,dict):return
    parent=spawn.get('parent_thread_id')
    tid=t.get('id')
    chain=ancestry(gate,parent) if isinstance(parent,str) else None
    if (isinstance(tid,str) and tid and chain and chain[1]<32
            and tid!=parent and tid not in gate.allowed and t.get('modelProvider') in (PROVIDER,'relay')
            and t.get('parentThreadId') in (None,parent) and type(spawn.get('depth')) is int
            and spawn['depth']==chain[1]+1 and gate.children.get(tid,parent)==parent):
        gate.children[tid]=parent

def bound_thread(gate, headers):
    """A native Guardian child can only use the active Relay turn of its parent."""
    tid=headers.get('thread-id')
    if not tid or len(headers.get_all('thread-id',[]))!=1:
        return None
    if 'x-openai-subagent' not in headers and 'x-codex-parent-thread-id' not in headers:
        if tid in gate.allowed:return tid
        if not gate.samples or len(headers.get_all('x-codex-turn-metadata',[]))!=1:return None
        try:meta=json.loads(headers.get('x-codex-turn-metadata'))
        except (ValueError,RecursionError):return None
        if not isinstance(meta,dict):return None
        parent=meta.get('forked_from_thread_id')
        pair=(parent,meta.get('prediction_source_turn_id'))
        if (isinstance(parent,str) and parent in gate.allowed and pair in gate.samples.copy().values()
                and meta.get('thread_id')==tid and meta.get('prediction_source_thread_id')==parent
                and meta.get('thread_source')==meta.get('turn_trigger')==PRED):
            return parent
        return None
    if headers.get('x-openai-subagent') in SPAWN:
        # Never infer a child relationship from a request header alone.
        if len(headers.get_all('x-openai-subagent',[]))!=1 or len(headers.get_all('x-codex-parent-thread-id',[]))!=1:return None
        parent=headers.get('x-codex-parent-thread-id')
        chain=ancestry(gate,tid)
        if not chain or not chain[1] or gate.children.get(tid)!=parent:return None
        root=chain[0]
        if headers.get('x-openai-subagent')=='collab_spawn':
            if headers.get_all('session-id',[])!=[root] or len(headers.get_all('x-codex-turn-metadata',[]))!=1:return None
            try:meta=json.loads(headers.get('x-codex-turn-metadata'))
            except (ValueError,RecursionError):return None
            if not isinstance(meta,dict) or any(meta.get(k)!=v for k,v in dict(
                    thread_id=tid,parent_thread_id=parent,session_id=root,subagent_kind='thread_spawn').items()):return None
        return root
    if headers.get('x-openai-subagent')=='review':
        # An inline code review is a native subagent of a user-started review turn.
        for name in ('x-openai-subagent','x-codex-parent-thread-id','session-id','x-codex-turn-metadata'):
            if len(headers.get_all(name,[]))!=1:return None
        parent=headers['x-codex-parent-thread-id']
        turn=gate.reviews.get(parent)
        if (not turn or not gate.turns.get(parent) or parent not in gate.allowed
                or tid==parent or tid in gate.allowed or tid in gate.children
                or headers['session-id']!=parent):return None
        try:meta=json.loads(headers['x-codex-turn-metadata'])
        except (ValueError,RecursionError):return None
        expected=dict(thread_id=tid,session_id=parent,parent_thread_id=parent,
                      parent_turn_id=turn,root_turn_id=turn,subagent_kind='review',
                      thread_source='subagent',request_kind='turn')
        if isinstance(meta,dict) and all(meta.get(k)==v for k,v in expected.items()):return parent
        return None
    if not gate.review or headers.get('x-openai-subagent')!='guardian':
        return None
    for name in ('x-openai-subagent','x-codex-parent-thread-id','session-id','x-codex-turn-metadata'):
        if len(headers.get_all(name,[]))!=1:
            return None
    parent=headers.get('x-codex-parent-thread-id')
    chain=ancestry(gate,parent)
    if not chain or tid==parent or tid in gate.allowed or tid in gate.children:
        return None
    root,depth=chain
    if depth:
        turn,root_turn=gate.spawn_turns.get(parent,(None,None))
    else:
        turn=root_turn=gate.turns.get(parent)
    if not turn or not root_turn:return None
    try:
        meta=json.loads(headers.get('x-codex-turn-metadata'))
    except (ValueError,RecursionError):
        return None
    expected=dict(thread_id=tid,parent_thread_id=parent,session_id=root,
                  parent_turn_id=turn,root_turn_id=root_turn,subagent_kind='guardian',
                  thread_source='guardian_review',turn_trigger='guardian_review')
    if (headers.get('session-id')==root and isinstance(meta,dict)
        and all(meta.get(k)==v for k,v in expected.items())):
        return root
    return None

def native_review(gate,headers):
    # The root can already be idle while a worker is still processing its turn.
    parent=headers['x-codex-parent-thread-id']
    if parent in gate.allowed:return True
    try:
        child=headers['thread-id']
        agent=gate.lookup('thread/read',dict(threadId=child,includeTurns=False))['thread']
        if (agent['id']!=child or agent.get('parentThreadId')!=parent
                or agent['modelProvider'] not in (PROVIDER,'relay')
                or agent['source']!={'subAgent':{'other':'guardian'}}):return False
        t=gate.lookup('thread/read',dict(threadId=parent,includeTurns=True))['thread']
        meta=json.loads(headers['x-codex-turn-metadata'])
        return (t['id']==parent and t['modelProvider']==agent['modelProvider']
                and t['status']['type']=='active' and t['turns'][-1]['status']=='inProgress'
                and t['turns'][-1]['id']==meta['parent_turn_id'])
    except (RpcError,TimeoutError,KeyError,IndexError,ValueError,TypeError):
        return False

_log_lock=threading.Lock()
def relay_event(stage,kind,attempt,started):
    # Never serialize a URL, exception text, credentials or conversation data.
    try:
        with _log_lock:
            path=ROOT/'relay-errors.jsonl'
            if path.exists() and path.stat().st_size>524288:
                path.replace(ROOT/'relay-errors.previous.jsonl')
            with path.open('a',encoding='utf8') as f:
                print(json.dumps(dict(at=time.strftime('%Y-%m-%dT%H:%M:%S%z'),stage=stage,
                    kind=kind,attempt=attempt,ms=int(1000*(time.monotonic()-started)))),file=f)
    except OSError:pass

def connect_for_post(gate,started):
    # Only retry the handshake. Once request() starts, delivery is uncertain.
    for attempt in range(1,4):
        upstream=gate.connect()
        try:
            upstream.timeout=10
            upstream.connect()
            upstream.sock.settimeout(180)
            return upstream
        except (OSError,http.client.HTTPException) as exc:
            upstream.close()
            relay_event('connect',type(exc).__name__,attempt,started)
            if attempt==3 or isinstance(exc,ssl.SSLCertVerificationError):raise
            time.sleep(.3*attempt)

class Relay(http.server.BaseHTTPRequestHandler):
    """Only allow active B threads. No cookies, OpenAI account IDs or redirects."""
    def log_message(self,*args): pass
    def reject(self,status,stage,kind):
        message=f'Relay {stage} ({kind})'
        if stage=='connect':message+='，未向上游发送消息。'
        elif stage in ('send','response'):message+='，无法确认上游是否已处理，未自动重发。'
        data=json.dumps({'error':{'message':message,'type':'relay_error','code':'relay_'+stage}},
                        ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        return self.send_error(403,'relay realtime is disabled')

    def do_POST(self):
        gate=self.server
        auth=self.headers.get('Authorization','')
        if (self.path!='/responses' or
            len(self.headers.get_all('X-Route-Key',[]))!=1 or
            not secrets.compare_digest(self.headers.get('X-Route-Key','').encode(),gate.key.encode())
            or auth!='Bearer crs-local' or self.headers.get('Origin')
            or self.headers.get('Cookie') or self.headers.get('ChatGPT-Account-ID')
            or len(self.headers.get_all('Authorization',[]))!=1):
            return self.send_error(400,'relay routing or authentication unavailable')
        child=self.headers.get('thread-id')
        if (self.headers.get('x-openai-subagent') in SPAWN
                and ancestry(gate,self.headers.get('x-codex-parent-thread-id'))
                and child and child not in gate.children and getattr(gate,'lookup',None)):
            try:
                v=gate.lookup('thread/read',dict(threadId=child,includeTurns=False))['thread']
                if v.get('id')==child:observe_child(gate,v)
            except (RpcError,TimeoutError,KeyError):pass
        tid=bound_thread(gate,self.headers)
        if not tid or tid not in gate.allowed:return self.send_error(400,'unconfirmed relay thread')
        kind=self.headers.get('x-openai-subagent')
        if kind=='guardian' and not native_review(gate,self.headers):
            return self.reject(409,'review','unverified parent turn')
        turn=gate.turns.get(tid) if child==tid else None
        size=self.headers.get('Content-Length','')
        if not size.isdigit() or int(size)>67108864 or self.headers.get('Transfer-Encoding'):
            return self.send_error(400,'unsupported request body')
        self.connection.settimeout(90)
        body=self.rfile.read(int(size))
        if len(body)!=int(size) or tid!=bound_thread(gate,self.headers):return self.send_error(400)
        headers={k:self.headers[k] for k in ('Content-Type','Content-Encoding','Accept','User-Agent') if k in self.headers}
        headers['Authorization']='Bearer '+gate.upstream_key
        started=time.monotonic()
        upstream=None
        stage='connect'
        sent=False
        try:
            upstream=connect_for_post(gate,started)
            if tid!=bound_thread(gate,self.headers) or tid not in gate.allowed:
                return self.reject(409,'route','changed')
            if turn and gate.turns.get(tid)!=turn:
                # The native turn ended during the read or handshake. Do not submit.
                return
            stage='send'
            if kind=='collab_spawn':
                meta=json.loads(self.headers['x-codex-turn-metadata'])
                gate.spawn_turns[child]=(meta.get('turn_id'),meta.get('root_turn_id'))
            upstream.request('POST',gate.path,body=body,headers=headers)
            stage='response'
            res=upstream.getresponse()
            if res.status!=200:
                if turn and gate.turns.get(tid)==turn and res.status in (408,429,500,502,503,504):
                    gate.transient.add((tid,turn))
                relay_event('upstream',str(res.status),1,started)
                # An upstream 401 normally triggers an automatic CLI auth replay.
                # This credential belongs to the relay, never refresh the user's session.
                status=403 if res.status==401 else res.status
                return self.reject(status if 400<=status<600 else 502,'upstream',str(res.status))
            stage='stream'
            sent=True
            self.send_response(200)
            self.send_header('Content-Type',res.getheader('Content-Type','text/event-stream'))
            self.end_headers()
            observer=inline_images.Observer(gate,(tid,turn)) if turn else None
            while data:=res.read1(65536):
                if observer:observer.feed(data)
                self.wfile.write(data)
                self.wfile.flush()
            if turn and gate.turns.get(tid)==turn:
                gate.eof.add((tid,turn))
        except (OSError,http.client.HTTPException) as exc:
            kind=type(exc).__name__
            if stage!='connect':relay_event(stage,kind,1,started)
            if turn and gate.turns.get(tid)==turn and not isinstance(exc,ssl.SSLCertVerificationError):
                gate.transient.add((tid,turn))
            if not sent:self.reject(502,stage,kind)
        finally:
            if upstream:upstream.close()

def create_gate(relay):
    u=urllib.parse.urlsplit(relay['base_url'])
    if u.scheme!='https' or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise Stop('需要已配置的 HTTPS 中转站地址')
    gate=http.server.ThreadingHTTPServer(('127.0.0.1',0),Relay)
    gate.key=secrets.token_hex(32)
    gate.path=u.path.rstrip('/')+'/responses'
    gate.connect=lambda:http.client.HTTPSConnection(u.hostname,u.port or 443,timeout=180)
    gate.allowed=set()
    gate.children={}
    gate.spawn_turns={}
    gate.realtime={}
    gate.voice=False
    gate.archive_recovery=os.environ.get('CRS_ARCHIVE_RECOVERY')=='1'
    gate.upstream_key=relay['key']
    gate.models=frozenset(relay['models'])
    gate.label=relay['label']
    gate.samples={}
    gate.reviews={}
    gate.review=os.environ.get('CRS_REVIEW')=='1'
    gate.turns={}
    gate.transient=set()
    gate.eof=set()
    gate.images={}
    threading.Thread(target=gate.serve_forever,daemon=True).start()
    return gate

def relay_config(gate):
    return {'model_providers.crs_local.'+k:v for k,v in dict(
        base_url=f'http://127.0.0.1:{gate.server_port}',auth=dict(command=sys.executable,args=['-I','-B','-c',"print('crs-local')"],timeout_ms=5000,refresh_interval_ms=60000),
        requires_openai_auth=False,http_headers={'X-Route-Key':gate.key}).items()}

class Router:
    def __init__(self,call,gate,options):
        self.call=call
        self.gate=gate
        self.options=options
        self.active={}
        self.temporary={}
        self.legacy={}
        self.titles={}
        self.new_chats={}
        self.failed=set()
        self.official_fault=set()
        self.relay_fault={}
        self.releasing=set()
        self.busy={}  # thread -> native turn id
        self.saved={}
        self.overrides={}
        self.switching=set()
        self.remote=False
        self.sql=db()
        self.repair={}
        if self.sql.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='official_recovery'").fetchone():
            self.repair=dict(self.sql.execute('SELECT id,signature FROM official_recovery'))
        self.links=dict(self.sql.execute('SELECT original,child FROM continuations'))
        self.parents={v:k for k,v in self.links.items() if v}
        self.retained={r for r,c in self.sql.execute('SELECT original,child FROM retained_sources')
                       if self.links.get(r)==c}
        self.forking=None
        reset_cold_cache(self.sql)
    def public_id(self,tid):
        original=self.parents.get(tid)
        return original if original and original not in self.retained else tid
    def state(self,tid):
        if tid in self.temporary:return self.temporary[tid]
        if tid in self.legacy:return self.legacy[tid]
        row=self.sql.execute('SELECT desired FROM routes WHERE id=?',(tid,)).fetchone()
        if row and row[0] in ('relay','openai'):return row[0]
        raise Stop('未确认聊天的原线路，请重新打开聊天后发送。')
    def phase(self,tid,value):
        self.sql.execute('UPDATE routes SET actual=?,phase=?,stamp=? WHERE id=?',
                         (self.active.get(tid,''),value,time.time(),tid))
    def options_for(self,params,dest,provider=PROVIDER):
        config=dict(params.get('config') or {})
        for key in config:
            if key.split('.')[0] in ('model_provider','model_providers','openai_base_url','chatgpt_base_url'):
                raise Stop('存在冲突的供应商设置')
        if dest=='relay':
            config.update({k.replace('model_providers.'+PROVIDER+'.','model_providers.'+provider+'.',1):v
                           for k,v in self.options.items()})
        return dict(params,modelProvider=provider,config=config)
    def accept(self,v,tid,dest):
        t=v['thread']
        expected=self.legacy.get(tid,PROVIDER)
        if t['id']!=tid or t.get('modelProvider')!=expected or v['modelProvider']!=expected:
            raise Stop('恢复结果不匹配，已停止')
        self.active[tid]=dest
        if dest=='relay':self.gate.allowed.add(tid)
        else:
            self.gate.allowed.discard(tid)
            self.gate.turns.pop(tid,None)
        if dest=='openai':self.relay_fault.pop(tid,None)
        if dest=='relay' and tid in self.relay_fault and tid in self.failed:
            self.phase(tid,'error')
        else:
            self.failed.discard(tid)
            self.phase(tid,'sending' if tid in self.busy else 'ready')
    def resume(self,p,tid,dest):
        v=self.call('thread/resume',self.options_for(p,dest,self.legacy.get(tid,PROVIDER)))
        if tid in self.switching and self.overrides.get(tid):
            if v['thread']['id']!=tid or v.get('modelProvider')!=PROVIDER:
                raise Stop('切换目标不匹配，未应用设置')
            self.call('thread/settings/update',dict(threadId=tid,**self.overrides[tid]))
        elif p.get('permissions') is not None or p.get('sandbox') is not None:
            self.overrides.get(tid,{}).pop('sandboxPolicy',None)
        self.accept(v,tid,dest)
        if tid not in self.switching and tid in self.saved:
            # Reopening an already subscribed tab may omit its model. Keep
            # the defaults returned by native resume for a later route swap.
            self.remember_settings(tid,dict(model=v.get('model'),effort=v.get('reasoningEffort')))
        for key in ('approvalPolicy','approvalsReviewer'):
            if v.get(key) is not None and tid in self.saved:self.saved[tid][key]=v[key]
        return v
    def remember_settings(self,tid,p):
        # Only record settings acknowledged by the native app-server.
        saved=self.saved.get(tid)
        if saved is None:return
        for k in ('approvalPolicy','approvalsReviewer','cwd','permissions','serviceTier'):
            if p.get(k) is not None or (k=='serviceTier' and k in p):saved[k]=p[k]
        extra=self.overrides.setdefault(tid,{})
        if p.get('permissions') is not None:
            saved.pop('sandbox',None)
            extra.pop('sandboxPolicy',None)
        if p.get('sandboxPolicy') is not None:
            saved.pop('permissions',None)
            saved.pop('sandbox',None)
            extra['sandboxPolicy']=p['sandboxPolicy']
        for k in ('effort','summary','personality','disabledPluginIds','multiAgentMode','environments','collaborationMode'):
            if p.get(k) is not None:extra[k]=p[k]
        # A later top-level edit supersedes the model/effort in a previously
        # saved collaboration mode. Native resume replays both together.
        mode=extra.get('collaborationMode')
        if mode:
            settings=dict(mode['settings'])
            for field,nested in (('model','model'),('effort','reasoning_effort')):
                if p.get(field) is not None:settings[nested]=p[field]
                elif p.get('collaborationMode') and settings.get(nested) is not None:
                    if field=='model':saved[field]=settings[nested]
                    else:extra[field]=settings[nested]
            extra['collaborationMode']=dict(mode,settings=settings)
        if p.get('model'):saved['model']=p['model']
        if saved.get('model') and isinstance(saved.get('config'),dict) and 'model' in saved['config']:
            saved['config']=dict(saved['config'],model=saved['model'])
    def prepare_remote(self):
        # Remote clients talk directly to the native server. A cold, unqualified
        # resume uses its official default. Subscribe before enabling that channel.
        if (ROOT/'disabled.flag').exists():raise Stop('选择器已停用')
        wanted={i for i, in self.sql.execute(
            "SELECT id FROM routes WHERE desired='relay' AND id!='new'")}
        if wanted:
            cursor=None
            seen=set()
            while True:
                page=self.call('thread/list',dict(modelProviders=[PROVIDER],archived=False,
                                                  limit=100,cursor=cursor))
                for t in page['data']:
                    tid=t['id']
                    if tid not in wanted:continue
                    wanted.remove(tid)
                    # The native list can omit forkedFromId on disk-backed rows.
                    t=self.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
                    if (t.get('id')!=tid or t.get('modelProvider')!=PROVIDER or t.get('ephemeral')
                            or pathlib.Path(t.get('path') or '').parent.name=='archived_sessions'
                            or t.get('canAcceptDirectInput') is False
                            or (tid in self.parents and t.get('forkedFromId')!=self.parents[tid])):
                        raise Stop('无法核对手机会话身份，未开启远控')
                    if tid in self.active:
                        if self.active[tid]!='relay':self.activate(tid,'relay')
                        continue
                    if tid in self.failed or tid in self.busy or (t.get('status') or {}).get('type')=='active':
                        raise Stop('无法确认手机会话线路，未开启远控')
                    self.handle('thread/resume',dict(threadId=tid,excludeTurns=True))
                cursor=page.get('nextCursor')
                if not wanted or not cursor:break
                if cursor in seen:raise Stop('远控会话分页异常')
                seen.add(cursor)
        self.remote=True
    def resume_original(self,p,tid):
        if tid in self.links:
            raise Stop('旧聊天已有接续记录或接续中断，请从菜单版核对后继续')
        if not tid or p.get('history') is not None:
            raise Stop('旧聊天需要使用原始会话 ID 恢复')
        t=self.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
        source=t.get('modelProvider')
        # A chat created directly on the phone has no desktop choices row.
        if (source==PROVIDER and t.get('id')==tid and not t.get('ephemeral')
                and t.get('canAcceptDirectInput') is not False and not t.get('forkedFromId')
                and tid not in self.parents and t.get('source') in ('cli','vscode','appServer')):
            self.sql.execute('INSERT INTO routes VALUES(?,?,?,?,?,?)',
                (tid,'openai','','offline',time.time(),pathlib.Path(t.get('cwd') or '').name))
            return self.handle('thread/resume',p)
        if t.get('id')!=tid or source not in LEGACY or t.get('ephemeral') or t.get('canAcceptDirectInput') is False:
            raise Stop('无法确认可续聊的官方或 Relay 原会话，已停止')
        if (tid in self.failed and tid not in self.relay_fault) or tid in self.switching:
            raise Stop('请重启后重新打开旧聊天')
        if tid in self.legacy and self.legacy[tid]!=source:
            raise Stop('聊天原线路已发生变化，请重新打开')
        params=dict(p)
        params.pop('path',None)
        self.legacy[tid]=source
        try:
            v=self.resume(params,tid,source)
            saved={k:x for k,x in params.items() if k in KEEP}
            for k in ('cwd','approvalPolicy','approvalsReviewer','model'):
                if v.get(k) is not None:saved[k]=v[k]
            self.saved[tid]=saved
            return v
        except Exception:
            self.failed.add(tid)
            self.gate.allowed.discard(tid)
            self.gate.turns.pop(tid,None)
            raise
    def archive_pair(self,root,archive):
        child=self.links[root]
        if not child or root==child or self.parents.get(child)!=root:
            raise Stop('接续记录不完整，未更改归档状态')
        # A retained source is the immutable base of a mobile continuation.
        pair=(child,) if root in self.retained else (root,child)
        if any(i in self.busy or i in self.switching for i in pair):
            raise Stop('请等待回答结束后再更改归档状态')
        def read(i):
            t=self.call('thread/read',dict(threadId=i,includeTurns=False))['thread']
            path=pathlib.Path(t.get('path') or '')
            if (t.get('id')!=i or not path.name.endswith(i+'.jsonl')
                    or (i==child and (t.get('forkedFromId')!=root or t.get('modelProvider')!=PROVIDER))
                    or (i==root and t.get('modelProvider') not in LEGACY)
                    or (t.get('status') or {}).get('type')=='active'):
                raise Stop('无法核对接续关系或会话正在运行，已停止归档操作')
            return path.parent.name=='archived_sessions',t
        def change(i,value):
            self.call('thread/archive' if value else 'thread/unarchive',dict(threadId=i))
        before={i:read(i)[0] for i in pair}
        attempted=[]
        try:
            for i in pair:
                if before[i]!=archive:
                    attempted.append(i)
                    change(i,archive)
            after={i:read(i) for i in pair}
            if any(x[0]!=archive for x in after.values()):
                raise Stop('归档状态核对失败')
        except Exception:
            for i in reversed(attempted):
                try:
                    if read(i)[0]!=before[i]:change(i,before[i])
                    if read(i)[0]!=before[i]:raise Stop('回退失败')
                except Exception:
                    raise Stop('两段历史归档状态未能同步，请核对后重试')
            raise
        if archive:
            for i in pair:
                self.gate.allowed.discard(i)
                self.gate.turns.pop(i,None)
                self.active.pop(i,None)
                self.failed.discard(i)
                self.saved.pop(i,None)
                self.overrides.pop(i,None)
            self.phase(child,'offline')
        return {} if archive else {'thread':after[child][1]}

    def leaving_fault(self,tid,dest):
        return (dest=='openai' and tid in self.relay_fault
                and self.active.get(tid)=='relay' and tid not in self.switching)
    def switch_source(self,tid,dest):
        recovery=self.leaving_fault(tid,dest)
        t=self.call('thread/read',dict(threadId=tid,includeTurns=recovery))['thread']
        if recovery and t['status']['type']=='systemError':
            turns=t.get('turns') or []
            if (not turns or turns[-1]['id']!=self.relay_fault.get(tid)
                    or turns[-1]['status']!='failed' or tid in self.busy):
                raise Stop('无法核对失败轮次，未切换线路')
        elif t['status']['type']!='idle':
            raise Stop('请先结束当前轮次再切换线路')
        return t
    def continue_once(self,tid,dest,slug):
        self.require_empty_queue(tid)
        if (tid in self.links or tid in self.busy or (tid in self.failed and not self.leaving_fault(tid,dest)) or tid not in self.legacy
                or tid not in self.active or self.active[tid]==dest or dest not in ('openai','relay')):
            raise Stop('旧聊天尚未就绪，已停止接续')
        t=self.switch_source(tid,dest)
        if (t['id']!=tid or t['modelProvider']!=self.legacy[tid]
                or t.get('ephemeral') or t.get('canAcceptDirectInput') is False):
            raise Stop('仅支持空闲的旧聊天')
        saved=dict(self.saved[tid],model=slug or self.saved[tid].get('model') or t.get('model'))
        if not saved['model']:raise Stop('请明确选择模型')
        if 'model' in (saved.get('config') or {}):
            saved['config']=dict(saved['config'],model=saved['model'])
        args={k:x for k,x in saved.items() if k not in ('personality','useSearchMcp')}
        params=self.options_for(dict(args,threadId=tid,excludeTurns=True),dest)
        # Reserve before the RPC. A lost response must never create a second child.
        self.sql.execute('INSERT INTO continuations(original) VALUES(?)',(tid,))
        self.links[tid]=None
        self.forking=tid
        try:
            v=self.call('thread/fork',params)
            child=v['thread']
            cid=child.get('id')
            if (not cid or cid==tid or child.get('forkedFromId')!=tid or cid in self.active
                    or v.get('modelProvider')!=PROVIDER or child.get('modelProvider')!=PROVIDER
                    or v.get('model')!=saved['model'] or tid in self.busy):
                raise Stop('接续会话不匹配，未发送，请核对')
            if any(saved.get(k)!=v.get(k) for k in ('approvalPolicy','approvalsReviewer') if k in saved):
                raise Stop('接续后审批设置不一致，已停止')
            if self.overrides.get(tid):
                self.call('thread/settings/update',dict(threadId=cid,**self.overrides[tid]))
                self.overrides[cid]=dict(self.overrides[tid])
            self.sql.execute('BEGIN IMMEDIATE')
            try:
                self.sql.execute('INSERT INTO routes VALUES(?,?,?,?,?,?)',
                    (cid,dest,'','new',time.time(),pathlib.Path(child.get('cwd') or '').name))
                self.sql.execute('UPDATE continuations SET child=? WHERE original=?',(cid,tid))
                self.sql.commit()
            except Exception:
                self.sql.rollback()
                raise
            self.parents[cid]=tid
            self.links[tid]=cid
            self.saved[cid]=dict(saved,threadId=cid)
            self.accept(v,cid,dest)
            self.active.pop(tid,None)
            self.gate.allowed.discard(tid)
            self.gate.turns.pop(tid,None)
            if t.get('name') and not child.get('name'):
                try:self.call('thread/name/set',dict(threadId=cid,name=t['name']))
                except RpcError:pass
            self.call('thread/unsubscribe',dict(threadId=tid))
            return cid
        finally:self.forking=None

    def signature(self,t,tid):
        if (t.get('id')!=tid or t.get('modelProvider')!=PROVIDER or t.get('ephemeral')
            or t.get('threadSource') not in (None,'user') or t.get('source') not in ('cli','vscode','appServer')
            or t.get('parentThreadId') or t.get('attachedToThreadId') or not t.get('turns')
            or t['turns'][-1]['status']!='failed' or any(x['status']=='inProgress' for x in t['turns'])):
            raise Stop('仅可恢复已停止的普通聊天')
        fields=[tid,t.get('name'),t.get('cwd'),t.get('projectId'),[x['id'] for x in t['turns']]]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    def restore_pending(self,tid):
        def inspect():
            t=self.call('thread/read',dict(threadId=tid,includeTurns=True))['thread']
            if self.signature(t,tid)!=self.repair[tid]:raise Stop('待恢复聊天记录已变化')
            return pathlib.Path(t['path']).parent.name=='archived_sessions'
        if self.state(tid)!='openai':raise Stop('待恢复线路不匹配')
        if inspect():
            self.call('thread/unarchive',dict(threadId=tid))
            if inspect():raise Stop('恢复后仍处于归档状态')
        self.sql.execute('DELETE FROM official_recovery WHERE id=?',(tid,))
        self.repair.pop(tid)
    def release_fault(self,tid,t):
        # A native systemError thread survives unsubscribe. Only the explicit
        # official choice may cycle this single ID. Journal before changing it.
        if tid in self.repair or tid in self.busy or self.state(tid)!='openai':
            raise Stop('恢复状态发生变化，已停止')
        signature=self.signature(t,tid)
        if pathlib.Path(t['path']).parent.name=='archived_sessions':raise Stop('不能更改已归档聊天')
        self.sql.execute('CREATE TABLE IF NOT EXISTS official_recovery(id TEXT PRIMARY KEY,signature TEXT NOT NULL)')
        self.sql.execute('INSERT INTO official_recovery VALUES(?,?)',(tid,signature))
        self.repair[tid]=signature
        self.releasing.add(tid)
        try:
            try:self.call('thread/archive',dict(threadId=tid))
            finally:self.restore_pending(tid)
        finally:self.releasing.discard(tid)
    def activate(self,tid,dest,explicit=False):
        if tid in self.failed and not self.leaving_fault(tid,dest):
            if tid in self.relay_fault:raise Stop('Relay 请求失败，可选择官方模型继续')
            raise Stop('上次请求出错，先退出并重新打开选择器')
        if tid not in self.active:raise Stop('会话未恢复，请重新打开选择器聊天')
        if tid in self.busy:raise Stop('请等当前一轮结束')
        if self.active[tid]==dest:return
        self.require_empty_queue(tid)
        if tid in self.legacy:raise Stop('旧聊天仅支持原线路续聊')
        t=self.switch_source(tid,dest)
        if t['id']!=tid or t.get('modelProvider')!=PROVIDER:
            raise Stop('仅支持空闲的选择器聊天')
        release=t['status']['type']=='systemError'
        if release and not self.gate.archive_recovery:
            raise Stop('未启用临时归档恢复，请完整退出后重新打开选择器')
        if release and not (explicit and self.leaving_fault(tid,dest)):
            raise Stop('请在模型菜单手动选择官方再继续')
        self.switching.add(tid)
        self.relay_fault.pop(tid,None)
        self.gate.allowed.discard(tid)
        forget_children(self.gate,tid)
        self.gate.turns.pop(tid,None)
        self.phase(tid,'switching')
        try:
            if self.call('thread/unsubscribe',dict(threadId=tid)).get('status')!='unsubscribed':
                raise Stop('无法独占会话，请重启选择器')
            self.active.pop(tid,None)
            if release:self.release_fault(tid,t)
            self.resume(self.saved[tid],tid,dest)
        except Exception:
            self.failed.add(tid)
            self.phase(tid,'error')
            raise
        finally:self.switching.discard(tid)
    def title_start(self,m,p):
        # A fresh title RPC lacks the source ID. Bind to a unique recent chat
        # and verify the prompt before permitting its one ephemeral turn.
        now=time.monotonic()
        if m=='thread/fork':
            parent=p.get('threadId')
        else:
            cwd=os.path.normcase(p.get('cwd') or '')
            candidates=[i for i,(stamp,path,_) in self.new_chats.items()
                        if now-stamp<90 and i in self.active and (not cwd or cwd==path)]
            if len(candidates)!=1:raise Stop('无法唯一确认标题所属聊天')
            parent=candidates[0]
        dest=self.active.get(parent)
        if not dest or parent in self.failed or parent in self.switching:raise Stop('标题来源不可用')
        opts=dict(p)
        opts.pop('path',None)
        if m=='thread/start':opts['allowProviderModelFallback']=False
        if p.get('experimentalPredictionMode') and m=='thread/fork':
            # Native warm fork inherits the parent's configuration.
            provider=self.legacy.get(parent,PROVIDER)
        else:
            provider=PROVIDER
            opts=self.options_for(opts,dest)
        v=self.call(m,opts)
        t=v['thread']
        tid=t.get('id')
        if (not tid or not t.get('ephemeral') or tid in self.active or t.get('modelProvider')!=provider
                or v.get('modelProvider')!=provider or (m=='thread/fork' and t.get('forkedFromId')!=parent)):
            raise Stop('临时标题会话不匹配')
        self.titles[tid]=(parent,dest,m=='thread/start',now)
        return v
    def title_turn(self,p):
        tid=p['threadId']
        parent,dest,fresh,stamp=self.titles.pop(tid)
        if (p.get('turnTrigger')!=TITLE or self.active.get(parent)!=dest or parent in self.failed
                or time.monotonic()-stamp>90):raise Stop('标题请求已过期')
        if fresh:
            prompt=''.join(i.get('text','') for i in p.get('input',[]) if i.get('type')=='text')
            _,sep,text=prompt.partition('User prompt:\n')
            digest=self.new_chats.get(parent,(None,None,None))[2]
            if not sep or not digest or hashlib.sha256(text.strip().encode()).digest()!=digest:
                raise Stop('标题与首条消息不匹配')
            self.new_chats.pop(parent,None)
        if dest=='relay':self.gate.allowed.add(tid)
        try:return self.call('turn/start',p)
        except Exception:
            self.gate.allowed.discard(tid)
            raise
    def sample(self,msg,menu):
        p=dict(msg['params'])
        key=msg['id']
        source=p.get('threadId')
        tid=self.links.get(source,source)
        turn=p.get('expectedTurnId')
        if (not turn or tid not in self.active or tid in self.busy or tid in self.failed
                or tid in self.switching or p.get('threadSource')!=PRED or p.get('turnTrigger')!=PRED
                or p.get('disableMcp') is not True or (ROOT/'disabled.flag').exists()):
            raise Stop('仅支持当前空闲会话的输入预测')
        meta=dict(p.get('responsesapiClientMetadata') or {})
        if meta.get('prediction_source_thread_id')!=source or meta.get('prediction_source_turn_id')!=turn:
            raise Stop('预测来源不匹配')
        route,_=menu.unwrap(p)
        dest=self.state(tid)
        if (route and route!=dest) or menu.pending.get(tid,dest)!=dest:
            raise Stop('预测线路已变化')
        if self.active[tid]!=dest:self.activate(tid,dest)
        if self.state(tid)!=dest:raise Stop('预测线路已变化')
        meta['prediction_source_thread_id']=tid
        p.update(threadId=tid,responsesapiClientMetadata=meta)
        if self.active[tid]=='relay':self.gate.samples[key]=(tid,turn)
        return dict(msg,params=p)
    def with_images(self,m,p,tid):
        known={x for x, in self.sql.execute('SELECT turn FROM image_turns WHERE thread=?',(tid,))}
        if not known:return self.call(m,p)
        try:v=self.call(m,p)
        except RpcError as exc:
            if (m!='thread/images/read' or p.get('turnId') not in known or p.get('index')!=0
                    or p.get('sourceKey') or 'image is unavailable' not in str(exc)):raise
            src=self.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
            if src['id']!=tid:raise
            turn=p['turnId']
            found=inline_images.saved(HOME,src,{turn}).get(turn,{})
            if p.get('itemId') not in found:raise
            return {'result':found[p['itemId']]['result']}
        if m=='thread/images/read':return v
        if m=='thread/items/list':
            if p.get('turnId') not in known or p.get('cursor') or v.get('nextCursor'):return v
            turns=[dict(id=p['turnId'],items=[entry.get('item',{}) for entry in v['data']])]
        elif m=='thread/turns/list':turns=v['data']
        else:turns=v['thread']['turns']
        target=known.intersection(t['id'] for t in turns)
        if not target:return v
        src=v.get('thread') or self.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
        if src['id']!=tid:return v
        found=inline_images.saved(HOME,src,target)
        for turn in turns:
            added=inline_images.merge(turn,found.get(turn['id'],{}))
            if m=='thread/items/list':
                v['data'].extend(dict(item=i,startedAtMs=None,completedAtMs=None,outputDeferred=False) for i in added)
        return v

    def require_empty_queue(self,tid):
        if tid in self.gate.realtime:raise Stop('请先结束实时会话再切换线路')
        if self.call('thread/queue/list',dict(threadId=tid,limit=1))['data']:
            raise Stop('仍有排队消息，请先发送或移除，再切换线路')

    def branch_route(self,tid):
        if not tid or tid in self.failed or tid in self.switching:
            raise Stop('无法核对分支来源')
        if tid not in self.active:
            self.handle('thread/resume',dict(threadId=tid,excludeTurns=True))
        return self.state(tid)

    def branch(self,p):
        tid=p.get('threadId')
        if p.get('ephemeral') or p.get('experimentalPredictionMode') or p.get('history') is not None:
            raise Stop('此操作仅支持普通聊天的手动分支')
        dest=self.branch_route(tid)
        src=self.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
        if (src['id']!=tid or src.get('ephemeral') or src.get('modelProvider')!=self.legacy.get(tid,PROVIDER)
                or (p.get('path') and pathlib.Path(p['path']).resolve()!=pathlib.Path(src['path']).resolve())):
            raise Stop('分支来源与当前聊天不匹配')
        opts=dict(p,deferGoalContinuation=True)
        opts.pop('path',None)
        if not opts.get('model') and src.get('model'):opts['model']=src['model']
        v=self.call('thread/fork',self.options_for(opts,dest))
        t=v['thread']
        child=t.get('id')
        if (not child or child==tid or child in self.active or t.get('forkedFromId')!=tid
                or v.get('modelProvider')!=PROVIDER or t.get('modelProvider')!=PROVIDER
                or t.get('ephemeral') or self.state(tid)!=dest):
            raise Stop('分支结果不匹配，请检查会话列表')
        self.sql.execute('INSERT INTO routes VALUES(?,?,?,?,?,?)',
            (child,dest,'','new',time.time(),pathlib.Path(t.get('cwd') or '').name))
        self.saved[child]=dict(threadId=child,**{k:x for k,x in opts.items() if k in KEEP})
        self.accept(v,child,dest)
        return v

    def handle(self,m,p,new_route=None):
        tid=p.get('threadId')
        if (ROOT/'disabled.flag').exists():raise Stop('选择器已停用')
        if m in ('thread/start','thread/fork') and p.get('ephemeral') and p.get('threadSource')==TITLE:
            return self.title_start(m,p)
        if m=='turn/start' and tid in self.titles:return self.title_turn(p)
        if m=='thread/fork':return self.branch(p)
        if m in ('thread/compact/start','review/start'):
            dest=self.branch_route(tid)
            self.require_empty_queue(tid)
            self.activate(tid,dest)
            if self.state(tid)!=dest:raise Stop('线路已变化，请重新确认')
            if m=='review/start' and dest=='relay':
                self.gate.reviews[tid]=None
                try:return self.call(m,p)
                except Exception:
                    self.gate.reviews.pop(tid,None)
                    raise
            return self.call(m,p)
        if m in ('thread/read','thread/images/read','thread/items/list','thread/turns/list'):
            return self.with_images(m,p,tid)
        if m=='thread/realtime/start':
            dest=self.branch_route(tid)
            if dest=='relay':
                if not self.gate.voice:raise Stop('Relay 实时语音默认关闭，可切到官方后开启')
                if (p.get('transport') or {}).get('type','websocket')!='websocket':
                    raise Stop('Relay 实时模式仅支持 WebSocket')
            if self.active.get(tid)!=dest:self.activate(tid,dest)
            if tid in self.gate.realtime:raise Stop('此聊天已经有实时会话')
            self.gate.realtime[tid]=object()
            try:return self.call(m,p)
            except Exception:
                self.gate.realtime.pop(tid,None)
                raise
        if m=='thread/realtime/stop':
            result=self.call(m,p)
            self.gate.realtime.pop(tid,None)
            return result
        if m in ('thread/queue/add','thread/queue/start'):
            dest=self.branch_route(tid)
            if self.active.get(tid)!=dest:self.activate(tid,dest)
            if tid in self.failed or self.state(tid)!=dest:
                raise Stop('排队线路尚未就绪')
            # The native queue can start a turn as part of add, even while idle.
            return self.call(m,p)
        if m=='thread/start':
            if p.get('ephemeral'):
                # No route database or durable history for a temporary conversation.
                dest=new_route or 'openai'
                v=self.call(m,self.options_for(dict(p,allowProviderModelFallback=False),dest))
                t=v['thread']
                tid=t.get('id')
                if not tid or not t.get('ephemeral') or tid in self.active:raise Stop('临时会话不匹配')
                self.accept(v,tid,dest)
                self.temporary[tid]=dest
                return v
            dest=new_route or self.state('new')
            v=self.call(m,self.options_for(dict(p,allowProviderModelFallback=False),dest))
            t=v['thread']
            tid=t['id']
            self.sql.execute('INSERT INTO routes VALUES(?,?,?,?,?,?)',
                (tid,dest,'','new',time.time(),pathlib.Path(t.get('cwd') or '').name))
            self.saved[tid]=dict(threadId=tid,**{k:x for k,x in p.items() if k in KEEP})
            self.accept(v,tid,dest)
            now=time.monotonic()
            self.new_chats={i:x for i,x in self.new_chats.items() if now-x[0]<90}
            self.new_chats[tid]=(now,os.path.normcase(t.get('cwd') or ''),None)
            return v
        if m=='thread/resume':
            row=self.sql.execute('SELECT id FROM routes WHERE id=?',(tid,)).fetchone()
            if not row:return self.resume_original(p,tid)
            if p.get('history') is not None:raise Stop('不能用其他历史覆盖选择器聊天')
            p=dict(p)
            p.pop('path',None)
            if tid in self.failed and tid not in self.relay_fault:raise Stop('请重启选择器')
            self.saved[tid]=dict(threadId=tid,**{k:x for k,x in p.items() if k in KEEP})
            dest=self.active.get(tid) or self.state(tid)
            return self.resume(p,tid,dest)
        if m=='thread/unsubscribe':
            if tid in self.gate.realtime or tid in self.busy:
                return {'status':'unsubscribed'}
            if self.remote and self.active.get(tid)=='relay' and tid not in self.legacy and tid not in self.temporary:
                # Keep the stdio subscription when the desktop closes a tab.
                # Explicit switches still unsubscribe directly in activate().
                return {'status':'unsubscribed'}
            v=self.call(m,p)
            self.temporary.pop(tid,None)
            self.titles.pop(tid,None)
            self.new_chats.pop(tid,None)
            self.gate.allowed.discard(tid)
            forget_children(self.gate,tid)
            if tid in self.active:
                self.active.pop(tid,None)
                self.gate.allowed.discard(tid)
                self.gate.turns.pop(tid,None)
                self.phase(tid,'offline')
            return v
        if m=='turn/start':
            dest=self.state(tid)
            self.activate(tid,dest)
            if tid in self.new_chats and not self.new_chats[tid][2]:
                text=''.join(i.get('text','') for i in p.get('input',[]) if i.get('type')=='text').strip()[:2000].strip()
                if text:self.new_chats[tid]=(*self.new_chats[tid][:2],hashlib.sha256(text.encode()).digest())
            if self.state(tid)!=dest:raise Stop('选择已变更，请重新确认')
            self.phase(tid,'sending')
            try:
                result=self.call(m,p)
            except Exception:
                self.failed.add(tid)
                self.phase(tid,'error')
                raise
            # A model-only change must retain the effort supplied with the
            # current turn, even when a provider change requires resuming.
            settings=(p.get('collaborationMode') or {}).get('settings') or {}
            model=p.get('model') or settings.get('model')
            effort=p.get('effort') or settings.get('reasoning_effort')
            if model or effort:self.remember_settings(tid,dict(model=model,effort=effort))
            return result
        if m=='thread/sample':raise Stop('请在菜单版使用输入预测')
        return self.call(m,p)
KEEP={'cwd','model','config','permissions','approvalPolicy','approvalsReviewer','sandbox',
      'serviceTier','runtimeWorkspaceRoots','personality','useSearchMcp'}

class StartOrder:
    """Preserve native reply-before-notification order across the serial routing worker."""
    def __init__(self):
        self.lock=threading.Lock()
        self.key=self.tid=None
        self.held=[]

    def begin(self,key):
        with self.lock:
            if self.key is not None:raise Stop('重叠的会话创建请求')
            self.key=key

    def observe_reply(self,key,msg):
        # The reader must register the ID before waking the routing worker.
        with self.lock:
            if key==self.key:
                self.tid=((msg.get('result') or {}).get('thread') or {}).get('id')

    def defer(self,tid,packet):
        with self.lock:
            if not tid or tid!=self.tid:return False
            self.held.append(packet)
            return True

    def finish(self,emit):
        with self.lock:
            self.key=self.tid=None
            held,self.held=self.held,[]
            for packet in held:emit(packet)

def main():
    global ROOT,HOME
    ROOT=pathlib.Path(os.environ['CRS_DATA'])
    vault.ensure_layout(ROOT)
    HOME=ROOT/'home'
    if pathlib.Path(os.environ['CODEX_HOME']).resolve()!=HOME:
        raise Stop('Dedicated Codex home required')
    config=HOME/'config.toml'
    cfg=tomllib.loads(config.read_text('utf-8-sig')) if config.exists() else {}
    if (PROVIDER in cfg.get('model_providers',{}) or (ROOT/'disabled.flag').exists()
            or cfg.get('openai_base_url') or cfg.get('chatgpt_base_url')):
        raise Stop('Conflicting profile settings')
    relay=vault.load(ROOT)
    gate=create_gate(relay)
    proc=subprocess.Popen([os.environ['CRS_REAL_CLI'],*sys.argv[1:],*ARGS],stdin=-1,stdout=-1,creationflags=subprocess.CREATE_NO_WINDOW)
    client_lock,server_lock=threading.Lock(),threading.Lock()
    pending={}
    searches=set()
    prefix='picker-'+uuid.uuid4().hex
    def send(stream,lock,obj):
        raw=obj if isinstance(obj,bytes) else (json.dumps(obj,ensure_ascii=False,separators=(',',':'))+'\n').encode()
        with lock:
            stream.write(raw)
            stream.flush()
    def down(obj): send(proc.stdin,server_lock,obj)
    def up(obj): send(sys.stdout.buffer,client_lock,obj)
    starts=StartOrder()
    def call(method,params):
        key=prefix+uuid.uuid4().hex
        waiter=queue.Queue()
        pending[key]=(waiter, params.get('threadId') if method=='turn/start' else None)
        try:
            if method=='thread/start':starts.begin(key)
            down(dict(id=key,method=method,params=params))
            reply=waiter.get(timeout=15 if method=='model/list' else 120)
            if 'error' in reply: raise RpcError(reply['error'])
            return reply['result']
        except queue.Empty: raise TimeoutError()
        finally: pending.pop(key,None)
    router=Router(call,gate,relay_config(gate))
    gate.lookup=call
    methods={'thread/start','thread/resume','turn/start','thread/unsubscribe','thread/fork','thread/compact/start',
             'thread/realtime/start','thread/realtime/stop',
             'thread/queue/add','thread/queue/start','thread/sample','review/start'}
    from frontend import Menu
    menu=Menu(router,Stop,PROVIDER)
    methods.update(menu.methods)
    methods.add('remoteControl/enable')
    stopping=threading.Event()
    def receive():
        sql=db()
        try:
            for raw in proc.stdout:
                msg=json.loads(raw)
                key=msg.get('id')
                partial=menu and msg.get('method')=='thread/search/partial'
                if partial or ('method' not in msg and key in searches):
                    if not partial:searches.discard(key)
                    if partial or 'result' in msg:
                        try:
                            block=msg['params' if partial else 'result']
                            block['data']=[menu.present(item) for item in block['data']
                                if not router.links.get(item['thread']['id'])]
                        except Exception:
                            if partial:continue
                            msg=dict(id=key,error=dict(code=-32603,message='无法读取搜索结果'))
                    up(msg)
                    continue
                if 'method' not in msg:gate.samples.pop(key,None)
                if isinstance(key,str) and key.startswith(prefix) and 'method' not in msg:
                    waiting=pending.get(key)
                    if waiting:
                        waiter,starting=waiting
                        # A fast model edit can arrive between the turn/start
                        # response and turn/started. Register on the reader so
                        # an already completed turn can never be re-opened.
                        if starting:
                            turn=(msg.get('result') or {}).get('turn') or {}
                            if turn.get('status')=='inProgress' and turn.get('id'):
                                router.busy.setdefault(starting,turn['id'])
                        starts.observe_reply(key,msg)
                        waiter.put(msg)
                    continue
                method=msg.get('method')
                p=msg.get('params') or {}
                if not isinstance(p,dict):
                    up(raw)
                    continue
                tid=p.get('threadId') or (p.get('thread') or {}).get('id')
                if method=='thread/started':observe_child(gate,p.get('thread') or {})
                if method in ('thread/realtime/error','thread/realtime/closed','thread/closed'):
                    gate.realtime.pop(tid,None)
                if method=='thread/closed':
                    router.official_fault.discard(tid)
                    if tid in router.temporary:
                        router.temporary.pop(tid,None)
                        router.active.pop(tid,None)
                        router.failed.discard(tid)
                        router.relay_fault.pop(tid,None)
                        gate.allowed.discard(tid)
                        gate.turns.pop(tid,None)
                        gate.reviews.pop(tid,None)
                        if menu:menu.pending.pop(tid,None)
                    gate.children.pop(tid,None)
                    gate.spawn_turns.pop(tid,None)
                    forget_children(gate,tid)
                if method in ('thread/archived','thread/unarchived') and (tid in router.links or tid in router.parents or tid in router.releasing or tid in router.repair):
                    # Publish once after both native operations have been verified.
                    continue
                if menu and method=='thread/started':
                    parent=(p.get('thread') or {}).get('forkedFromId')
                    if parent and parent not in router.retained and (parent==router.forking or router.links.get(parent)==tid):continue
                if menu and tid in router.links and method in ('thread/closed','thread/status/changed'):continue
                if tid and tid in router.switching and method in ('thread/closed','thread/started','thread/status/changed'):
                    continue
                if tid and (method=='turn/started' or (method=='turn/completed'
                        and router.busy.get(tid,p['turn'].get('id'))==p['turn'].get('id'))):
                    phase='ready'
                    if method=='turn/started':
                        router.busy[tid]=p['turn']['id']
                        router.official_fault.discard(tid)
                        router.relay_fault.pop(tid,None)
                        if tid in gate.allowed:
                            gate.turns[tid]=(p.get('turn') or {}).get('id')
                            if tid in gate.reviews and gate.reviews[tid] is None:
                                gate.reviews[tid]=p['turn'].get('rootTurnId') or gate.turns[tid]
                        phase='sending'
                    else:
                        gate.turns.pop(tid,None)
                        gate.reviews.pop(tid,None)
                        if tid not in router.active:gate.allowed.discard(tid)
                        pair=(tid,(p.get('turn') or {}).get('id'))
                        images=gate.images.pop(pair,{})
                        if images and p['turn'].get('status')=='completed':
                            sql.execute('INSERT OR IGNORE INTO image_turns VALUES(?,?)',pair)
                            for item in inline_images.merge(p['turn'],images):
                                up(dict(method='item/completed',params=dict(threadId=router.public_id(tid) if menu else tid,
                                    turnId=pair[1],completedAtMs=int(time.time()*1000),item=item)))
                            raw=(json.dumps(msg)+'\n').encode()
                        recoverable=pair in gate.transient
                        gate.transient.discard(pair)
                        error=(p['turn'].get('error') or {})
                        if (pair in gate.eof and tid in gate.allowed and
                            error.get('message')=='stream disconnected before completion: stream closed before response.completed'):
                            recoverable=True
                            relay_event('stream','IncompleteEOF',1,time.monotonic())
                        gate.eof.discard(pair)
                        if p['turn'].get('status')=='failed':
                            if pair[1] and router.active.get(tid)=='relay' and tid not in router.switching:
                                router.relay_fault[tid]=pair[1]
                            # The next manual turn reuses the native subscription. No
                            # archive, provider change or automatic re-submission.
                            if (pair[1] and router.active.get(tid)=='openai'
                                    and tid not in router.switching and tid not in router.failed
                                    and official_disconnect(error)):
                                recoverable=True
                                router.official_fault.add(tid)
                            if not recoverable:
                                router.failed.add(tid)
                                phase='error'
                    sql.execute('UPDATE routes SET phase=?,stamp=? WHERE id=?',(phase,time.time(),tid))
                    if method=='turn/completed':
                        router.busy.pop(tid,None)
                        # Never make a blocking native call in the reader. Queue
                        # behind any settings RPC still awaiting its reply and
                        # ahead of the client's reaction to turn/completed.
                        if menu and tid in router.active and not stopping.is_set():
                            worker.submit(menu.finish_turn,tid,pair[1],p['turn'].get('status'))
                if msg.get('result') and isinstance(msg['result'],dict) and 'userAgent' in msg['result']:
                    reported=msg['result'].get('codexHome')
                    if not reported or pathlib.Path(reported).resolve()!=HOME:
                        up(dict(id=key,error=dict(code=-32603,message='Unexpected Codex home. Launch stopped.')))
                        return
                    (ROOT/'handshake.txt').write_text(os.environ.get('CRS_RUN_ID','local'),encoding='ascii')
                if menu and (method in ('thread/started','thread/settings/updated') or tid in router.parents):
                    if method in ('thread/started','thread/settings/updated'):menu.notify(p,tid,sql)
                    menu.alias(p)
                    packet=msg
                else:packet=raw
                # Server requests (including approvals) must always pass immediately.
                if method and 'id' not in msg and tid and starts.defer(tid,packet):continue
                up(packet)
        finally:
            sql.close()
            for waiter,_ in list(pending.values()):
                waiter.put({'error':{'code':-32603,'message':'app-server stopped'}})
            if not stopping.is_set():os._exit(1)
    def route(msg):
        out={'id':msg['id']}
        try:
            m=msg['method']
            p=msg.get('params') or {}
            if router.repair and m in ('thread/list','thread/resume','remoteControl/enable','thread/read','turn/start','thread/settings/update'):
                for target in list(router.repair):
                    try:router.restore_pending(target)
                    except Exception:
                        if target==p.get('threadId'):raise Stop('官方接续恢复未完成，请保留记录后核对')
            if m=='remoteControl/enable':
                router.prepare_remote()
                down(msg)
                return
            if m in ('thread/archive','thread/unarchive'):
                root=router.parents.get(p['threadId'],p['threadId'])
                archive=m=='thread/archive'
                result=router.archive_pair(root,archive)
                if menu:
                    for i in (root,router.links[root]):
                        menu.pending.pop(i,None)
                        menu.deferred.pop(i,None)
                    if not archive:result=menu.present(result)
                up(dict(id=msg['id'],result=result))
                child=router.links[root]
                for i in ([child] if root in router.retained else [root] if menu else [root,child]):
                    up(dict(method=m+'d',params=dict(threadId=i)))
                return
            if menu and m=='thread/sample':
                # Retain original request IDs so native cancellation stays functional.
                down(router.sample(msg,menu))
                return
            probe=(menu and m=='thread/resume' and str(msg['id']).startswith('thread/resume:')
                   and p.get('excludeTurns') is True and not any(p.get(k) for k in
                   ('model','modelProvider','cwd','path','history','developerInstructions')))
            if probe:
                tid=router.links.get(p.get('threadId'),p.get('threadId'))
                if tid not in router.active or tid in router.failed:raise Stop('后台预测会话未就绪')
                v=call(m,router.options_for(dict(p,threadId=tid),router.active[tid],
                                            router.legacy.get(tid,PROVIDER)))
                if v['thread']['id']!=tid or v.get('modelProvider')!=router.legacy.get(tid,PROVIDER):
                    raise Stop('后台会话不匹配')
                # Desktop checks the top-level protocol label before requesting a sample.
                out['result']=menu.alias(dict(v,modelProvider='openai'))
            else:out['result']=(menu or router).handle(m,p)
        except RpcError as e:out['error']=e.args[0]
        except Stop as e:out['error']=dict(code=-32602,message=str(e))
        except Exception as e:out['error']=dict(code=-32603,message='线路切换已停止 '+type(e).__name__)
        try:up(out)
        finally:
            if msg['method']=='thread/start':starts.finish(up)
    worker=ThreadPoolExecutor(max_workers=1)
    threading.Thread(target=receive,daemon=True).start()
    try:
        for raw in sys.stdin.buffer:
            msg=json.loads(raw)
            tid=(msg.get('params') or {}).get('threadId') if isinstance(msg.get('params'),dict) else None
            paired=msg.get('method') in ('thread/archive','thread/unarchive') and (tid in router.links or tid in router.parents)
            if menu and msg.get('method') in ('thread/search','thread/search/stream') and 'id' in msg:
                # Native cancellation addresses the original request id.
                # Keep search off the serial routing worker so cancel cannot overtake it.
                searches.add(msg['id'])
                down(raw)
                continue
            if 'id' in msg and (msg.get('method') in methods or paired):
                worker.submit(route,msg)
            elif menu and msg.get('method') and isinstance(msg.get('params'),dict) and msg['params'].get('threadId') in router.links:
                target=router.links[msg['params']['threadId']]
                if not target or msg['method']=='thread/delete':
                    if 'id' in msg:up(dict(id=msg['id'],error=dict(code=-32602,message='接续聊天不支持此操作')))
                    continue
                msg['params']['threadId']=target
                down(msg)
            else:down(raw)
    finally:
        stopping.set()
        worker.shutdown(cancel_futures=True)
        proc.stdin.close()
        try:proc.wait(5)
        except subprocess.TimeoutExpired:proc.kill()
        gate.shutdown()
        gate.server_close()
if __name__=='__main__':
    try:main()
    except Exception as exc:
        # Never echo native messages, URLs, keys, or chat contents on startup errors.
        print("Relay Switcher stopped:",type(exc).__name__,file=sys.stderr)
        sys.exit(1)
