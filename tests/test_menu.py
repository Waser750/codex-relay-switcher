"""Test the source-built bridge with a private profile and fake A/B credentials."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
import stress as st


def menu(h,a,b,obs):
    with st.lab.App(h) as app:
        st.login(app)
        assert (h/'handshake.txt').read_text('ascii')=='offline-test'
        rows=app.call('model/list',modelProvider='crs_local',includeHidden=True)['data']
        assert [r for r in rows if r['isDefault']][0]['model'].startswith('crs@openai@')
        ids={r['model']:r['displayName'] for r in rows}
        assert st.official in ids and ids[st.relay].startswith('Relay / Local test')
        assert {k for k in ids if k.startswith('crs@relay@')}=={st.relay,'crs@relay@gpt-6.2-astra'}
        t=app.call('thread/start')['thread']['id']
        app.turn(t,'first')
        assert obs[-1][0]=='A' and b.attempts==0
        st.blocked(lambda:st.send(app,t,'not allowed',model='crs@relay@not-configured'))
        assert len(obs)==1
        for i in range(10):
            dest,label=(st.relay,'B') if i%2==0 else (st.official,'A')
            app.call('thread/settings/update',threadId=t,model=dest)
            app.turn(t,'round-'+str(i))
            assert obs[-1][0]==label and obs[-1][1]['model']==st.lab.model
            assert 'first' in str(obs[-1][1]['input'])
            read=app.call('thread/read',threadId=t,includeTurns=False)['thread']
            assert read['id']==t and read['model']==dest
        assert len(st.lab.files(h))==1
        app.call('thread/settings/update',threadId=t,model=st.relay)
        app.turn(t,'persist')
    with st.lab.App(h) as app:
        assert app.call('thread/resume',threadId=t)['model']==st.relay
        app.turn(t,'resumed')
        assert obs[-1][0]=='B' and 'persist' in str(obs[-1][1]['input'])
        assert len(st.lab.files(h))==1 and len(obs)==13
    print('PASS isolated home, official default, same-slug aliases, ten switches, one history and restart')


if __name__=='__main__':
    st.run(menu)
