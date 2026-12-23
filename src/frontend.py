"""Native menu labels, next-turn selection and legacy conversation aliases."""
PREFIX = 'crs@'
LABEL = {'relay': 'Relay', 'openai': 'OpenAI'}


def key(route, slug):
    return f'{PREFIX}{route}@{slug}'


def slots(params):
    for obj in (params, params.get('config'), (params.get('collaborationMode') or {}).get('settings')):
        if isinstance(obj, dict) and isinstance(obj.get('model'), str):
            yield obj


def decorate(obj, route):
    for slot in slots(obj):
        slug = slot['model']
        if slug and not slug.startswith(PREFIX):
            slot['model'] = key(route, slug)


class Menu:
    methods = {'model/list', 'config/read', 'config/value/write', 'config/batchWrite','thread/loaded/list',
               'thread/read', 'thread/list', 'thread/settings/update', 'turn/steer',
               'thread/images/read','thread/items/list','thread/turns/list'}

    def __init__(self, router, stop, provider):
        self.r = router
        self.stop = stop
        self.provider = provider
        label=router.gate.label
        self.labels = dict(LABEL, relay='Relay' if label=='Relay' else 'Relay / '+label)
        self.opening = None
        self.pending = {}
        self.deferred = {}  # thread -> (turn id, original route, selected route)

    def decode(self, value):
        if not isinstance(value, str) or not value.startswith(PREFIX):
            return None, value
        route, sep, slug = value[len(PREFIX):].partition('@')
        if route not in LABEL or not sep or not slug.strip() or '@' in slug:
            raise self.stop('线路标识无效，请重新选择模型')
        if route=='relay' and slug not in self.r.gate.models:
            raise self.stop('Model is not enabled in this relay profile')
        return route, slug

    def unwrap(self, p):
        choices = {self.decode(o['model']) for o in slots(p) if o['model'].startswith(PREFIX)}
        if not choices:
            return None, None
        if len(choices) != 1:
            raise self.stop('模型或线路选择冲突，请在当前聊天重新选择')
        dest, slug = choices.pop()
        for obj in slots(p):
            obj['model'] = slug
        return dest, slug

    def catalog(self, p):
        result = self.r.call('model/list', p)
        source = p.get('modelProvider')
        if source not in (None, self.provider, *LABEL):
            return result
        default = source if source in LABEL else self.r.state('new')
        rows = []
        for item in result['data']:
            slug = item['model']
            name = item.get('displayName') or slug
            for route, label in self.labels.items():
                if route=='relay' and slug not in self.r.gate.models:continue
                alias = key(route, slug)
                rows.append(dict(item, model=alias, id=alias,
                                 displayName=f'{label} · {name}',
                                 isDefault=bool(item.get('isDefault') and route == default),
                                 description=('Responses relay' if route == 'relay' else 'OpenAI 官方')
                                 + (' · 首次切换并发送时接续一次，携带历史' if source in LABEL and route!=source
                                    else ' · 下一条发送将携带当前聊天历史')))
        return dict(result, data=rows)

    def lookup(self, sql, tid):
        row = sql.execute('SELECT desired FROM routes WHERE id=?', (tid,)).fetchone()
        return row[0] if row and row[0] in LABEL else None

    def notify(self, p, tid, sql):
        obj = p.get('threadSettings') or p.get('thread') or {}
        source=obj.get('modelProvider')
        if source not in (self.provider,*LABEL) or obj.get('ephemeral'):
            return
        route = self.pending.get(tid) or (source if source in LABEL else self.lookup(sql,tid) or self.opening)
        if route:
            decorate(obj, route)

    def alias(self, result):
        t=result.get('thread') or {}
        root=self.r.parents.get(result.get('threadId') or t.get('id'))
        if root and root not in self.r.retained:
            if 'threadId' in result:result['threadId']=root
            if t.get('id')==self.r.links[root]:
                if t.get('sessionId')==t['id']:t['sessionId']=root
                t['id']=root
                if t.get('forkedFromId')==root:t['forkedFromId']=None
        return result

    def list_params(self, p):
        # Apply identity mapping before pagination, including sidebar hydration
        # requests restricted to a set of IDs. Never match by display name.
        p=dict(p)
        links={old:new for old,new in self.r.links.items() if new}
        if p.get('modelProviders') is None or p['modelProviders']==[self.provider]:
            p['modelProviders']=[self.provider, *LABEL]
        if not links:return p
        for key in ('includedThreadIds','excludedThreadIds'):
            if p.get(key) is not None:
                p[key]=list(dict.fromkeys(links.get(i,i) for i in p[key]))
        excluded=list(dict.fromkeys([*(p.get('excludedThreadIds') or []),*links]))
        # Native limit is 100. present() also filters after each page.
        if len(excluded)<=100:p['excludedThreadIds']=excluded
        return p

    def present(self, result):
        single = result.get('thread')
        if not single and 'data' in result:
            seen=set()
            rows=[]
            for t in result['data']:
                tid=t.get('id')
                if tid in seen or self.r.links.get(tid):continue
                rows.append(t)
                seen.add(tid)
            result['data']=rows
            if isinstance(result.get('readStates'),dict):
                result['readStates']={self.r.public_id(i):v for i,v in result['readStates'].items() if i in seen}
        for t in [single] if single else result.get('data', []):
            source=t.get('modelProvider')
            if source not in (self.provider,*LABEL):
                continue
            route = self.pending.get(t['id']) or (source if source in LABEL else self.lookup(self.r.sql,t['id']))
            if route:
                decorate(t, route)
                if single:
                    decorate(result, route)
            self.alias({'thread':t})
        return result

    def restore_idle(self, tid, route):
        """Repair a stale offline cache only for a verified same-route send."""
        r=self.r
        def eligible():
            return (r.active.get(tid)==route and route in LABEL
                    and (tid in r.gate.allowed)==(route=='relay')
                    and tid not in r.busy and tid not in r.switching
                    and tid not in r.failed and tid not in r.repair
                    and tid not in r.gate.realtime and tid not in r.legacy
                    and self.pending.get(tid,route)==route)
        if not eligible():return False
        row=r.sql.execute("SELECT stamp FROM routes WHERE id=? AND desired=? AND actual='' AND phase='offline'",
                          (tid,route)).fetchone()
        if not row:return False
        t=r.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
        if (t.get('id')!=tid or t.get('modelProvider')!=self.provider
                or t.get('ephemeral') or t.get('canAcceptDirectInput') is False
                or (t.get('status') or {}).get('type')!='idle'):
            return False
        r.require_empty_queue(tid)
        if not eligible():return False
        return r.sql.execute("UPDATE routes SET actual=?,phase='ready' WHERE id=? AND desired=? "
                             "AND actual='' AND phase='offline' AND stamp=?",
                             (route,tid,route,row[0])).rowcount==1

    def select(self, tid, route):
        r = self.r
        if tid in r.temporary:
            if route!=r.temporary[tid]:raise self.stop('临时聊天没有可恢复的历史，不能中途换线')
            return
        recovery=r.leaving_fault(tid,route)
        if tid in r.busy or (tid in r.failed and not recovery) or tid not in r.active:
            raise self.stop('请等待回答完成，或重新打开选择器聊天')
        if recovery and not r.gate.archive_recovery:
            thread=r.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
            if thread.get('id')!=tid or thread['status']['type']!='idle':
                raise self.stop('当前会话仍被占用。临时归档恢复默认关闭，请重新启动选择器')
        # Do not commit a different destination while native unsubscribe
        # would leave the old provider attached to a systemError thread.
        if tid in r.official_fault and route!=r.active.get(tid):
            thread=r.call('thread/read',dict(threadId=tid,includeTurns=False))['thread']
            if thread.get('id')!=tid or thread['status']['type']!='idle':
                raise self.stop('官方连接中断，请先在原会话用官方模型发一条消息，恢复后再换线')
        if r.state(tid)!=route:r.require_empty_queue(tid)
        changed = r.sql.execute("UPDATE routes SET desired=? WHERE id=? AND (phase='ready' OR (phase='error' AND ?))",
                                (route, tid, recovery))
        if changed.rowcount != 1 and not self.restore_idle(tid,route):
            raise self.stop('聊天还未就绪，请稍后重新选择线路')

    def update_settings(self, tid, p, route, old):
        r=self.r
        turn=r.busy.get(tid)
        legacy=tid in r.legacy
        if route and turn:
            if (tid in r.failed or tid in r.switching or tid in r.repair
                    or tid in r.gate.realtime or r.active.get(tid)!=old):
                raise self.stop('当前聊天线路尚未就绪，请稍后重新选择')
            if route!=old:
                if tid in r.temporary:raise self.stop('临时聊天不能换线')
                r.require_empty_queue(tid)
        elif legacy:
            if tid in r.failed and not r.leaving_fault(tid,route or self.pending.get(tid)):
                raise self.stop('请重新打开旧聊天')
        elif route:
            self.select(tid,route)
        before=self.pending.get(tid)
        # Native settings are defaults for future turns. The in-flight turn
        # retains its own snapshot, including subsequent tool continuations.
        # Publish the correct label even if the notification beats the reply.
        if route:self.pending[tid]=route
        try:
            result=r.handle('thread/settings/update',p)
        except Exception:
            if route:
                if before:self.pending[tid]=before
                else:self.pending.pop(tid,None)
                if not turn and not legacy:
                    r.sql.execute('UPDATE routes SET desired=? WHERE id=? AND desired=?',(old,tid,route))
            raise
        r.remember_settings(tid,p)
        if not route:return result
        if turn and route!=old:
            self.deferred[tid]=(turn,old,route)
        else:
            self.deferred.pop(tid,None)
            if (not turn and not legacy and (r.remote or r.leaving_fault(tid,route))
                    and r.active.get(tid)!=route):
                r.activate(tid,route,explicit=True)
        return result

    def finish_turn(self, tid, turn, status):
        """Called on the serial routing worker, before the next desktop send."""
        entry=self.deferred.get(tid)
        if not entry or entry[0]!=turn:return
        _,old,route=entry
        r=self.r
        # Failed turns require another explicit choice. In particular never
        # trigger archive-based recovery from a pre-failure selection.
        if (status not in ('completed','interrupted') or tid in r.busy or tid in r.failed
                or tid in r.switching or tid in r.repair or r.active.get(tid)!=old
                or self.pending.get(tid)!=route):return
        try:
            if r.state(tid)!=old:return
            if tid not in r.legacy:
                self.select(tid,route)
                if r.remote:r.activate(tid,route)
            # Legacy continuation remains tied to the user's next send.
            self.deferred.pop(tid,None)
        except Exception:
            # Keep the send guard until a fresh manual selection succeeds.
            r.sql.execute('UPDATE routes SET desired=? WHERE id=? AND desired=?',(old,tid,route))

    def handle(self, m, p):
        r = self.r
        tid = p.get('threadId')
        if tid in r.links:
            if not r.links[tid]:raise self.stop('接续状态待核对，已阻止重复创建')
            if p.get('history') is not None:raise self.stop('不能用旧历史覆盖接续聊天')
            tid=r.links[tid]
            p=dict(p,threadId=tid)
            p.pop('path',None)
        if m=='thread/loaded/list':
            result=r.call(m,p)
            result['data']=list(dict.fromkeys(r.public_id(i) for i in result['data'] if not r.links.get(i)))
            return result
        if m == 'model/list':
            return self.catalog(p)
        if m in ('config/value/write', 'config/batchWrite'):
            for edit in p.get('edits', [p]):
                if edit.get('keyPath', '').split('.')[-1] == 'model' and 'value' in edit:
                    edit['value'] = self.decode(edit['value'])[1]
            return r.call(m, p)
        if m == 'config/read':
            v = r.call(m, p)
            cfg = v.get('config') or {}
            if cfg.get('model_provider') == self.provider:
                decorate(cfg, r.state('new'))
            return v
        if m in ('thread/list', 'thread/read'):
            return self.present(r.call(m,self.list_params(p)) if m=='thread/list' else r.handle(m,p))
        route, slug = self.unwrap(p)
        if tid in self.deferred and m in ('turn/start','thread/queue/add','thread/queue/start',
                                          'thread/compact/start','review/start','thread/realtime/start'):
            if tid in r.busy:raise self.stop('已选下一轮线路，请等当前回答结束再发送')
            raise self.stop('上轮出错或换线未完成，请在模型菜单重新选择线路后发送')
        if m in ('thread/compact/start','review/start'):
            if tid in self.pending and self.pending[tid]!=r.state(tid):
                raise self.stop('请先在旧聊天完成首次换线')
            return r.handle(m,p)
        if m=='thread/fork' and not p.get('ephemeral'):
            self.opening=r.branch_route(tid)
            try:
                return self.present(r.handle(m,p))
            finally:self.opening=None
        if m in ('thread/queue/add','thread/queue/start'):
            dest=r.branch_route(tid)
            if self.pending.get(tid,dest)!=dest or (route and route!=dest):
                raise self.stop('排队线路不一致，请先在当前聊天确认线路')
            result=r.handle(m,p)
            self.pending.pop(tid,None)
            return result
        if m=='turn/start' and tid in r.titles:
            return r.handle(m,p)
        if m == 'thread/start':
            if p.get('ephemeral'):
                v=r.handle(m, p, route)
                if route and v['thread']['id'] in r.temporary:
                    decorate(v,route)
                    decorate(v['thread'],route)
                return v
            self.opening = route or r.state('new')
            try:
                result = self.present(r.handle(m, p, self.opening))
                if route:
                    self.pending[result['thread']['id']] = route
                return result
            finally:
                self.opening = None
        if m == 'thread/resume':
            # Resume is not a user selection. Ignore global route hints.
            return self.present(r.handle(m, p))
        if m == 'turn/steer':
            if route and route != r.active.get(tid):
                raise self.stop('回答中不能切换线路')
            return r.handle(m, p)
        if m not in ('turn/start', 'thread/settings/update'):
            return r.handle(m, p)
        if tid and tid not in r.active and (route or m=='turn/start'):
            # A restored desktop tab may send without a preceding resume.
            r.handle('thread/resume',dict(threadId=tid))
        if not route and m == 'thread/settings/update' and tid not in r.active:
            return r.handle(m, p)
        old = r.state(tid)
        if m=='thread/settings/update':
            return self.update_settings(tid,p,route,old)
        if tid in r.legacy:
            if ((tid in r.failed and not r.leaving_fault(tid,route or self.pending.get(tid)))
                    or tid in r.busy or tid not in r.active):
                raise self.stop('请等待回复结束或重新打开旧聊天')
            if route and tid in self.pending and self.pending[tid]!=route:
                raise self.stop('旧聊天的发送线路与选择不一致，请重新选择')
            target=route or self.pending.get(tid) or old
            self.pending.pop(tid,None)
            if target!=old:
                child=r.continue_once(tid,target,slug or p.get('model'))
                p=dict(p,threadId=child)
            return r.handle(m,p)
        if m == 'turn/start' and tid in self.pending:
            if (old != self.pending[tid] or (route and route != old)) and not r.leaving_fault(tid,route):
                raise self.stop('发送线路与刚才选择的线路不一致，请在当前聊天重新选择')
        if route:
            self.select(tid, route)
        # On reloading the same ID, retain the model the user just chose.
        if tid in r.saved and (slug or p.get('model')):
            saved = dict(r.saved[tid])
            saved['model'] = slug or p['model']
            if isinstance(saved.get('config'), dict) and 'model' in saved['config']:
                saved['config'] = dict(saved['config'], model=saved['model'])
        else:
            saved = None
        if saved:
            r.saved[tid] = saved
        if r.leaving_fault(tid,route):
            r.activate(tid,route,explicit=True)
        v = r.handle(m, p)
        self.pending.pop(tid, None)
        return v
