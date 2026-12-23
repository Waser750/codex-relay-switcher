"""Offline integration checks. Synthetic data, temp profiles and two loopback mocks only."""
import os, sys, time, threading, json, re, tomllib
from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace
from email.message import Message
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
sys.path[:0]=[str(HERE),str(HERE.parent/'src')]
import lab, picker
tt=lab
relay='crs@relay@'+lab.model
official='crs@openai@'+lab.model

def event(app):
    return app.events.pop(0) if app.events else app.q.get(timeout=20)

def wait(app,tids,expected='completed'):
    todo=set(tids)
    while todo:
        msg=event(app)
        assert msg and 'id' not in msg
        if msg.get('method')=='turn/completed':
            p=msg['params']
            if p['threadId'] in todo:
                assert p['turn']['status']==expected, str(p['turn'].get('error'))[:180]
                todo.remove(p['threadId'])

def app_start(app,model=relay,**kw):
    return app.call('thread/start',model=model,**kw)['thread']['id']

def send(app,i,text,**kw):
    return app.call('turn/start',threadId=i,input=[dict(type='text',text=text)],**kw)['turn']['id']

def blocked(fn):
    try:fn()
    except lab.Rpc:return
    raise AssertionError('operation unexpectedly permitted')

def login(app):
    app.call('account/login/start',type='apiKey',apiKey='demo-A')

def reply(handler,items,usage=None):
    handler.send_response(200)
    handler.send_header('Content-Type','text/event-stream')
    handler.end_headers()
    def write(kind,**data):
        handler.wfile.write(('data: '+json.dumps(dict(type='response.'+kind,**data))+'\n\n').encode())
    write('created',response={'id':'resp_synthetic'})
    for item in items:write('output_item.done',item=item)
    out=dict(id='resp_synthetic',status='completed')
    if usage:out['usage']=usage
    write('completed',response=out)

@contextmanager
def endpoint(action):
    """Capture only fake upstream B. Verify every request, including faults."""
    orig=tt.FeatureEndpoint.serve
    bodies=[]
    failures=[]
    def injected(handler,body):
        try:
            assert handler.headers.get('Authorization')=='Bearer demo-B'
            assert not any(handler.headers.get(k) for k in ('Cookie','ChatGPT-Account-ID','X-Route-Key'))
            data=json.loads(body)
            bodies.append(data)
            if not action(handler,data,bodies):return orig(handler,body)
        except BaseException as exc:
            failures.append(exc)
            raise
    with patch.object(tt.FeatureEndpoint,'serve',injected):
        yield bodies
    assert not failures,failures

def compact(h,a,b,obs):
    with tt.App(h) as app:
        login(app)
        tid=app_start(app)
        app.turn(tid,'long-context-marker ' + '中英混合 markdown 1234\n'*1300)
        for i in range(6):
            label,model=('A',official) if i%2==0 else ('B',relay)
            app.call('thread/settings/update',threadId=tid,model=model)
            n=len(obs)
            app.call('thread/compact/start',threadId=tid)
            wait(app,[tid])
            assert len(obs)==n+1 and obs[-1][0]==label
            assert 'CONTEXT CHECKPOINT COMPACTION' in str(obs[-1][1]['input'][-1])
            marker=f'post-compact-{i}'
            app.turn(tid,marker,model=model)
            hist=str(obs[-1][1]['input'])
            assert obs[-1][0]==label and label+'_reply' in hist and marker in hist
        assert len(lab.files(h))==1
    with tt.App(h) as app:
        assert app.call('thread/resume',threadId=tid)['model']==relay
        app.turn(tid,'resume-after-compact')
        assert 'post-compact-5' in str(obs[-1][1]['input']) and obs[-1][0]=='B'
        def first(handler,req,requests):
            if len(requests)!=1:return False
            reply(handler,[dict(type='message',role='assistant',content=[dict(type='output_text',text='auto')])],
                  dict(input_tokens=40000,output_tokens=20,total_tokens=40020))
            return True
        with endpoint(first) as bodies:
            t=app_start(app,config={'model_auto_compact_token_limit':30000})
            app.turn(t,'before automatic')
            app.turn(t,'after automatic')
            assert len(bodies)==3 and 'CONTEXT CHECKPOINT COMPACTION' in str(bodies[1]['input'][-1])
            assert 'B_reply' in str(bodies[2]['input']) and 'after automatic' in str(bodies[2]['input'])
    print('PASS six switch-before-compact requests, same ID, resume and automatic usage threshold')

def synthetic_links():
    gate=SimpleNamespace(allowed={'r','other'},children={})
    def node(i,parent,depth):
        picker.observe_child(gate,dict(id=i,modelProvider='crs_local',parentThreadId=parent,
            source={'subAgent':{'thread_spawn':dict(parent_thread_id=parent,depth=depth)}}))
    node('x','r',2)
    node('x','missing',1)
    assert not gate.children
    node('a','r',1)
    node('b','a',2)
    node('c','b',3)
    def headers(parent,session):
        m=Message()
        m['thread-id']='c'
        m['x-codex-parent-thread-id']=parent
        m['x-openai-subagent']='collab_spawn'
        m['session-id']=session
        m['x-codex-turn-metadata']=json.dumps(dict(parent_thread_id=parent,session_id=session,
                                                   thread_id='c',subagent_kind='thread_spawn'))
        return m
    good=headers('b','r')
    assert picker.bound_thread(gate,good)=='r'
    for bad in [headers('b','other'),headers('a','r'),headers('other','other')]:
        assert not picker.bound_thread(gate,bad)
    gate.allowed.remove('r')
    assert not picker.bound_thread(gate,good)
    gate.allowed.add('r')
    picker.forget_children(gate,'a')
    assert gate.children=={'a':'r'} and not picker.bound_thread(gate,good)
    print('PASS missing parents, wrong depth, cross-session headers, revocation and subtree close')

def nested(h,a,b,obs):
    synthetic_links()
    cfg=h/'home/config.toml'
    cfg.write_text(cfg.read_text('utf8')+'\n[agents]\nmax_depth=3\n',encoding='utf8')
    assert tomllib.loads(cfg.read_text('utf8'))['agents']['max_depth']==3
    seen={}
    done=threading.Event()
    def spawn(handler,req,requests):
        last=req['input'][-1]
        if last.get('type')=='function_call_output':
            assert 'task_name' in str(last['output'])
            return False
        key=last.get('recipient','/root')
        depth=key.count('/')-1
        assert key=='/root'+'/kid'*depth and key not in seen
        seen[key]=req['client_metadata']['thread_id']
        if depth==3:
            done.set()
            return False
        reply(handler,[dict(type='function_call',namespace='collaboration',name='spawn_agent',
              call_id='nest'+str(depth),arguments=json.dumps(dict(task_name='kid',message='offline only',fork_turns='none')))])
        return True
    with tt.App(h) as app,endpoint(spawn) as bodies:
        login(app)
        root=app_start(app)
        send(app,root,'offline scenario')
        wait(app,[root])
        assert done.wait(8),seen
        assert len(set(seen.values()))==4 and seen['/root']==root
        assert not a.attempts
        print('PASS native CLI three child levels, four distinct IDs, all on B')

def tools(h,a,b,obs):
    with tt.App(h) as app:
        login(app)
        tid=app_start(app,approvalPolicy='on-request')
        app.turn(tid,'seed tools')
        app.call('thread/settings/update',threadId=tid,approvalPolicy='untrusted',
                 sandboxPolicy={'type':'readOnly'},effort='medium')
        def script(handler,req,requests):
            n=len(requests)
            if n>3:return False
            items=[dict(type='custom_tool_call',namespace='functions',name='exec',call_id=f'echo_{n}_{i}',
                        input=f'text("结果-{n}-{i} " + "q".repeat(2048))') for i in range(4)]
            if n==2:
                items.append(dict(type='custom_tool_call',namespace='functions',name='exec',
                                  call_id='controlled_error',input='throw new Error("test-tool-error")'))
            reply(handler,items)
            return True
        with endpoint(script) as bodies:
            app.turn(tid,'multiple tool requests')
            assert len(bodies)==4
        def verify(req):
            outputs=[x for x in req['input'] if x.get('type')=='custom_tool_call_output']
            mapped={x['call_id']:str(x['output']) for x in outputs}
            assert len(mapped)==len(outputs)==13 and 'test-tool-error' in mapped['controlled_error']
            for n in (1,2,3):
                for i in range(4):
                    assert f'结果-{n}-{i}' in mapped[f'echo_{n}_{i}']
        verify(bodies[-1])
        for route,label in [(official,'A'),(relay,'B')]:
            app.call('thread/settings/update',threadId=tid,model=route)
            app.turn(tid,'check history')
            assert obs[-1][0]==label
            verify(obs[-1][1])
            v=app.call('thread/resume',threadId=tid)
            assert v['approvalPolicy']=='untrusted' and v['sandbox']['type']=='readOnly' and v['reasoningEffort']=='medium'
    print('PASS 12 tool results + 1 error in 3 batches, two switches, approval, sandbox and effort')

def failures(h,a,b,obs):
    with tt.App(h) as app:
        login(app)
        tid=app_start(app)
        for mode in [408,429,500,502,503,504,'drop','empty','partial']*2+[401,403,'bad']:
            hard=mode in (401,403,'bad')
            if hard:tid=app_start(app)
            def disrupt(handler,req,requests):
                if isinstance(mode,int):
                    handler.send_error(mode)
                elif mode!='drop':
                    handler.send_response(200)
                    handler.send_header('Content-Type','text/event-stream')
                    handler.end_headers()
                    if mode=='partial':
                        handler.wfile.write(b'data: {"type":"response.created","response":{"id":"resp_cut"}}\n\n')
                    if mode=='bad':
                        handler.wfile.write(b'data: {"type":"response.failed","response":{"id":"resp_bad","error":{"code":"invalid_request_error","message":"bad"}}}\n\n')
                handler.close_connection=True
                return True
            with endpoint(disrupt) as bodies:
                send(app,tid,'private-fault-marker')
                wait(app,[tid],'failed')
                assert len(bodies)==1,(mode,len(bodies))
                if hard:
                    blocked(lambda:send(app,tid,'must not send'))
                    assert len(bodies)==1
            if not hard:
                app.turn(tid,'resume-marker')
                assert obs[-1][0]=='B' and 'resume-marker' in str(obs[-1][1]['input'][-1])
        assert not a.attempts
        errors=(h/'relay-errors.jsonl').read_text('utf8')
        assert not any(m in errors for m in ('private-fault-marker','demo-B',tid))
    print('PASS 18 transient failures + 3 permanent faults, no replay, same-ID recovery, no fallback')

def interrupt(h,a,b,obs):
    # Instrument only the disposable copy. Pause after connect and before POST.
    src=h/'picker.py'
    code=src.read_text('utf8')
    mark='upstream=connect_for_post(gate,started)'
    assert code.count(mark)==1 and src.resolve().parent==h
    code=code.replace(mark,mark+"""
            if (ROOT/'delay').exists():
                (ROOT/'handshake').touch()
                for _ in range(500):
                    if (ROOT/'resume').exists():break
                    time.sleep(.01)
                else:raise TimeoutError()
""").replace('if upstream:upstream.close()',"""if upstream:upstream.close()
            if (ROOT/'delay').exists():(ROOT/'closed').touch()""")
    compile(code,str(src),'exec')
    src.write_text(code,encoding='utf8')
    with tt.App(h) as app:
        login(app)
        tid=app_start(app)
        app.turn(tid,'initial')
        for cycle in range(4):
            b.hold=True
            b.started,b.release=threading.Event(),threading.Event()
            turn=send(app,tid,'pause-'+str(cycle))
            assert b.started.wait(5)
            try:
                blocked(lambda:app.call('thread/compact/start',threadId=tid))
                app.call('thread/settings/update',threadId=tid,model=official)
                app.call('turn/interrupt',threadId=tid,turnId=turn)
                wait(app,[tid],'interrupted')
                app.turn(tid,'official-after-stop')
                assert obs[-1][0]=='A'
            finally:
                b.release.set()
            deadline=time.monotonic()+5
            while obs[-1][0]!='B' and time.monotonic()<deadline:time.sleep(.01)
            assert obs[-1][0]=='B'
            app.turn(tid,'relay-after-stop',model=relay)
            assert obs[-1][0]=='B' and 'relay-after-stop' in str(obs[-1][1]['input'][-1])
        assert len(lab.files(h))==1
        (h/'delay').touch()
        before=len(obs)
        turn=send(app,tid,'cancel-before-submit')
        def reached(name):
            for _ in range(300):
                if (h/name).exists():return
                time.sleep(.01)
            raise TimeoutError(name)
        reached('handshake')
        app.call('turn/interrupt',threadId=tid,turnId=turn)
        wait(app,[tid],'interrupted')
        (h/'resume').touch()
        reached('closed')
        time.sleep(.15)
        assert len(obs)==before
        print('PASS cancelled during connection, no body submitted')
    print('PASS four cancellation cycles, busy compact rejected, opposite route completes before late response')

def stress(h,a,b,obs):
    with tt.App(h) as app:
        login(app)
        ids=[app_start(app,model=official if n%2 else relay) for n in range(8)]
        assert len(set(ids))==8
        for r in range(10):
            before=len(obs)
            expected={}
            # Hold each upstream until all eight threads have submitted.
            lock=threading.Lock()
            ready=threading.Event()
            entered=[]
            def hold(orig):
                def wrapped(handler,body):
                    with lock:
                        entered.append(handler.server.label)
                        if len(entered)==8:ready.set()
                    assert ready.wait(12)
                    return orig(handler,body)
                return wrapped
            # Both the official handler and the Relay subclass call Checked.serve.
            with patch.object(tt.Checked,'serve',hold(tt.Checked.serve)):
                for j,i in enumerate(ids):
                    dest=official if (r+j)%2 else relay
                    expected[i]=('A' if dest==official else 'B',j)
                    # Thread zero changes its next route during each answer.
                    # Subsequent sends deliberately omit a model override.
                    send(app,i,f'STRESS_{j}_{r}_END',**({} if j==0 and r else dict(model=dest)))
                    if j==0:
                        app.call('thread/settings/update',threadId=i,model=dest)
                        app.call('thread/settings/update',threadId=i,model=relay if dest==official else official)
                        blocked(lambda:send(app,i,'premature'))
                wait(app,ids)
            assert len(entered)==8 and len(obs)==before+8
            for label,req in obs[before:]:
                target,j=expected.pop(req['client_metadata']['thread_id'])
                assert target==label
                markers=re.findall(r'STRESS_(\d+)_(\d+)_END',str(req['input']))
                assert markers==[(str(j),str(k)) for k in range(r+1)],markers
            assert not expected
        assert len(lab.files(h))==8
    print('PASS 8 overlapping threads x 10 rounds, 72 route changes, 80 isolated histories, busy locks')

run=lab.run

if __name__=='__main__':
    cases={fn.__name__:fn for fn in (compact,nested,tools,failures,interrupt,stress)}
    selected=sys.argv[1:] or list(cases)
    for name in selected:
        print('TEST',name,flush=True)
        run(cases[name])
