"""Installed native CLI, synthetic turns, two loopback providers, disposable home."""
import sys, threading, sqlite3, json
from pathlib import Path
from contextlib import closing, contextmanager
sys.path.insert(0,str(Path(__file__).resolve().parent))
import stress as st

other='gpt-6.2-astra'
original=st.relay.split('@')[-1]
official2='crs@openai@'+other
relay2='crs@relay@'+other

def profile(req):
    return req['model'],req['reasoning']['effort']

def mode(model,effort):
    return dict(mode='default',settings=dict(model=model,reasoning_effort=effort,developer_instructions=None))

def update(app,t,**opts):
    assert app.call('thread/settings/update',threadId=t,**opts)=={}

def add(app,t):
    return app.call('thread/queue/add',threadId=t,clientUserMessageId='q1',input=[dict(type='text',text='queued')])

def state(db,t):
    return db.execute('SELECT desired,actual,phase FROM routes WHERE id=?',(t,)).fetchone()

@contextmanager
def pause(app,t,label='B',tool=True,fail=False,steer=False,**kw):
    entered,release=threading.Event(),threading.Event()
    seen=[]
    orig=st.tt.Checked.serve
    def hold(handler,body):
        req=json.loads(body)
        if req['client_metadata']['thread_id']==t:
            seen.append((handler.server.label,req))
            if len(seen)==1:
                entered.set()
                assert release.wait(12)
                if fail:return handler.send_error(503)
                if tool:
                    return st.reply(handler,[dict(type='custom_tool_call',namespace='functions',
                        name='exec',call_id='probe',input='text("result-marker")')])
        return orig(handler,body)
    with st.patch.object(st.tt.Checked,'serve',hold):
        turn=st.send(app,t,'current-'+label,**kw)
        try:
            assert entered.wait(8) and seen[0][0]==label
            yield turn
        finally:release.set()
        st.wait(app,[t],'failed' if fail else 'completed')
    if tool and not fail:
        assert len(seen)==2 and seen[1][0]==label and profile(seen[0][1])==profile(seen[1][1])
        # Native steer cancels the outstanding request and continues with
        # the additional message before processing its response.
        assert ('same-turn' if steer else 'result-marker') in str(seen[1][1]['input'])

def both(h,a,b,obs):
    with st.tt.App(h) as app,closing(sqlite3.connect(h/'choices.sqlite')) as db:
        st.login(app)
        t=st.app_start(app)
        u=st.app_start(app,model=st.official)
        with pause(app,t,steer=True,model=st.relay,effort='high') as turn:
            update(app,t,model=st.official,effort='medium')
            update(app,t,model=st.relay,effort='high')
            update(app,t,collaborationMode=mode(official2,'high'))
            update(app,t,effort='medium')
            st.blocked(lambda:add(app,t))
            st.blocked(lambda:st.send(app,t,'early',model=official2))
            st.blocked(lambda:update(app,t,model=st.relay,collaborationMode=mode(official2,'high')))
            assert app.call('turn/steer',threadId=t,expectedTurnId=turn,
                input=[dict(type='text',text='same-turn')])['turnId']==turn
            while True:
                m=st.event(app)
                if m.get('method')=='thread/settings/updated' and m['params']['threadId']==t:
                    settings=m['params']['threadSettings']
                    if settings['model']==official2 and settings['effort']=='medium':break
            assert state(db,t)==('relay','relay','sending')
            app.turn(u,'separate-7281',model=st.official,effort='high')
            assert obs[-1][0]=='A' and profile(obs[-1][1])==(original,'high')
        assert profile(obs[-1][1])==(original,'high') and 'same-turn' in str(obs[-1])
        st.blocked(lambda:st.send(app,t,'stale',model=st.relay))
        app.turn(t,'next-A')
        assert obs[-1][0]=='A' and profile(obs[-1][1])==(other,'medium'),profile(obs[-1][1])
        assert state(db,t)==('openai','openai','ready')
        assert 'same-turn' in str(obs[-1]) and 'separate-7281' not in str(obs[-1])
        with pause(app,t,'A'):
            update(app,t,model=st.relay,effort='high',multiAgentMode='explicitRequestOnly')
            if state(db,t)!=('openai','openai','sending'):raise AssertionError(state(db,t))
        assert profile(obs[-1][1])==(other,'medium')
        app.turn(t,'next-B')
        assert obs[-1][0]=='B' and profile(obs[-1][1])==(original,'high'),profile(obs[-1][1])
        assert state(db,t)==('relay','relay','ready') and len(st.lab.files(h))==2
        with pause(app,u,'A',model=st.official,effort='high'):
            update(app,u,model=relay2)
            assert app.call('thread/resume',threadId=u)['model']==relay2
            assert state(db,u)==('openai','openai','sending')
        app.turn(u,'model only')
        assert obs[-1][0]=='B' and profile(obs[-1][1])==(other,'high'),profile(obs[-1][1])
        print('PASS both directions, tool continuation, steer, nested settings, undo, stale route, isolation')

def queue(h,a,b,obs):
    with st.tt.App(h) as app:
        st.login(app)
        t=st.app_start(app)
        with pause(app,t,tool=False,model=st.relay,effort='high'):
            add(app,t)
            st.blocked(lambda:update(app,t,model=official2))
            update(app,t,model=relay2,effort='medium')
        st.wait(app,[t])
        assert [(l,profile(x)) for l,x in obs]==[('B',(original,'high')),('B',(other,'medium'))]
        assert 'queued' in str(obs[-1])
        with pause(app,t):
            update(app,t,effort='high')
        assert profile(obs[-1][1])==(other,'medium')
        app.turn(t,'after effort')
        assert profile(obs[-1][1])==(other,'high') and not a.attempts
        print('PASS native auto-dequeue, same-route edits, effort only, queue cross-route guard')

def fail(h,a,b,obs):
    with st.tt.App(h) as app,closing(sqlite3.connect(h/'choices.sqlite')) as db:
        st.login(app)
        t=st.app_start(app)
        app.turn(t,'seed')
        with pause(app,t,fail=True):
            update(app,t,model=official2,effort='medium')
        st.blocked(lambda:st.send(app,t,'no automatic recovery',model=official2))
        assert state(db,t)[:2]==('relay','relay') and not a.attempts
        update(app,t,model=st.relay,effort='high')
        app.turn(t,'manual retry')
        assert obs[-1][0]=='B' and not a.attempts and len(st.lab.files(h))==1
        print('PASS failure keeps route, no replay, explicit reselection')

def mobile(h,a,b,obs):
    # Intercept remote enable only inside the temp copy. Never pair a device.
    path=h/'picker.py'
    src=path.read_text('utf8')
    hook="                router.prepare_remote()\n                down(msg)"
    assert src.count(hook)==1
    path.write_text(src.replace(hook,"                router.prepare_remote()\n                down(dict(msg,method='thread/loaded/list',params={}))"),'utf8')
    with st.tt.App(h) as app,closing(sqlite3.connect(h/'choices.sqlite')) as db:
        st.login(app)
        app.call('remoteControl/enable')
        t=st.app_start(app,model=st.official)
        with pause(app,t,'A',model=st.official,effort='high'):
            update(app,t,model=relay2,effort='medium')
            assert state(db,t)==('openai','openai','sending')
        app.call('thread/loaded/list')
        assert state(db,t)==('relay','relay','ready'),state(db,t)
        app.turn(t,'after')
        assert obs[-1][0]=='B' and profile(obs[-1][1])==(other,'medium')
        print('PASS simulated remote mode, activated after completion without a desktop send')

def legacy(h,a,b,obs):
    # Route the native fixture to mock A without weakening the profile guard.
    override=f'openai_base_url="http://127.0.0.1:{a.server_port}"'
    script=h/'picker.py'
    source=script.read_text('utf8')
    assert source.count("ARGS=[") == 1
    script.write_text(source.replace("ARGS=[",f"ARGS=['-c',{override!r},"),'utf8')
    with st.lab.Native(h,override) as app:
        st.login(app)
        t=app.call('thread/start',modelProvider='openai')['thread']['id']
        app.turn(t,'seed-legacy')
    with st.tt.App(h) as app:
        app.call('thread/resume',threadId=t)
        with pause(app,t,'A',model=st.official,effort='high'):
            update(app,t,model=relay2,effort='medium')
            assert len(st.lab.files(h))==1
        assert len(st.lab.files(h))==1
        app.turn(t,'continue')
        assert obs[-1][0]=='B' and profile(obs[-1][1])==(other,'medium') and 'seed-legacy' in str(obs[-1])
        with pause_child(app,t,b):
            update(app,t,model=st.official,effort='high')
        app.turn(t,'return')
        assert obs[-1][0]=='A' and profile(obs[-1][1])==(original,'high')
        assert len(st.lab.files(h))==2
        print('PASS busy legacy selection, one continuation at send, return via original alias')

@contextmanager
def pause_child(app,t,b):
    b.hold=True
    b.started,b.release=threading.Event(),threading.Event()
    st.send(app,t,'child')
    try:
        assert b.started.wait(6)
        yield
    finally:b.release.set()
    st.wait(app,[t])

if __name__=='__main__':
    cases={fn.__name__:fn for fn in (both,queue,fail,mobile,legacy)}
    for name in list(sys.argv[1:]) or cases:st.run(cases[name])
