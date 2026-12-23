"""Surface completed inline image_generation_call responses missing from native history."""
import base64, json, pathlib, re

LIMIT=24*1024*1024
def image(item):
    if not isinstance(item,dict) or item.get('type')!='image_generation_call' or item.get('status')!='completed':return
    code=item.get('result')
    ident=item.get('id')
    if not isinstance(ident,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,192}',ident):return
    if not isinstance(code,str) or not 0<len(code)<=LIMIT:return
    try:raw=base64.b64decode(code,validate=True)
    except ValueError:return
    if not (raw.startswith((b'\x89PNG\r\n\x1a\n',b'\xff\xd8\xff')) or
            raw[:4]==b'RIFF' and raw[8:12]==b'WEBP'):return
    return dict(type='imageGeneration',id=ident,status='completed',result=code)

class Observer:
    def __init__(self,gate,pair):
        self.buf=bytearray()
        self.gate=gate
        self.pair=pair
        self.total=0
    def feed(self,chunk):
        if self.total>=LIMIT:return
        self.buf.extend(chunk)
        if b'\n' not in chunk:
            if len(self.buf)>LIMIT:self.buf.clear()
            return
        rows=self.buf.split(b'\n')
        self.buf=rows.pop()
        if len(self.buf)>LIMIT:self.buf.clear()
        for line in rows:
            if not line.startswith(b'data:') or b'image_generation_call' not in line:continue
            try:event=json.loads(line[5:])
            except (ValueError,RecursionError):continue
            if not isinstance(event,dict) or event.get('type')!='response.output_item.done':continue
            entry=image(event.get('item'))
            if entry and self.total+len(entry['result'])<=LIMIT:
                self.total+=len(entry['result'])
                self.gate.images.setdefault(self.pair,{})[entry['id']]=entry

def saved(home,thread,turns):
    # Only read a path supplied by the native server, never a client-provided path.
    found={}
    if not turns or not thread.get('path'):return found
    try:
        path=pathlib.Path(thread['path'].removeprefix('\\\\?\\')).resolve(strict=True)
        if (not path.name.endswith(thread['id']+'.jsonl') or
            not any(path.is_relative_to((home/d).resolve()) for d in ('sessions','archived_sessions'))):return found
        current=None
        total=0
        with path.open('rb') as f:
            if path.stat().st_size>2*LIMIT:
                f.seek(-2*LIMIT,2)
                f.readline()
            for line in f:
                if not any(k in line for k in (b'turn_context',b'task_started',b'image_generation_call',b'task_complete')):continue
                try:obj=json.loads(line)
                except (ValueError,RecursionError):continue
                if not isinstance(obj,dict) or not isinstance(obj.get('payload'),dict):continue
                p=obj['payload']
                if obj.get('type')=='turn_context' or obj.get('type')=='event_msg' and p.get('type')=='task_started':
                    current=p.get('turn_id')
                elif obj.get('type')=='event_msg' and p.get('type')=='task_complete':current=None
                elif obj.get('type')=='response_item' and isinstance(current,str) and current in turns:
                    item=image(p)
                    if item:
                        total+=len(item['result'])
                        if total>LIMIT:break
                        found.setdefault(current,{})[item['id']]=item
    except (OSError,ValueError):pass
    return found

def merge(turn,images):
    items=turn.get('items')
    if not isinstance(items,list) or any(i.get('type')=='imageGeneration' for i in items):return []
    seen={i.get('id') for i in items}
    added=[v for k,v in images.items() if k not in seen]
    items.extend(added)
    return added
