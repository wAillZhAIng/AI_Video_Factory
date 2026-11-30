"""Re-arm a provably unsubmitted history-load failure; retain every old receipt."""
import hashlib,json,os,re
from pathlib import Path
ERROR='UNKNOWN_EXTERNAL_REQUEST: 固定对话历史未确认或已有相同提示词；未再次发送'
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def write(p,value):
 p=Path(p);p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_suffix('.pending')
 with tmp.open('w') as f:json.dump(value,f,ensure_ascii=False,sort_keys=True);f.flush();os.fsync(f.fileno())
 os.replace(tmp,p)
def proof(request_path,storage):
 try:
  storage=Path(storage).resolve();p=Path(request_path)
  if p.is_symlink() or not p.resolve().is_relative_to(storage/'rpa/backgrounds'):return None
  r=json.loads(p.read_text());d=p.parent;s=d/'rpa_response.json';response=json.loads(s.read_text());sidecar=json.loads((d/'background_image.json').read_text())
  known={'f8f27559a1ee',sha(Path(__file__).with_name('factory_shadowbot_chatgpt.py'))[:12]}
  if (r.get('action')!='generate' or response.get('handler_fingerprint') not in known or response.get('status')!='failed' or response.get('error')!=ERROR
   or response.get('send_readiness')!={'turn_count':0,'instruction_count':0,'url':r['chatgpt_url']}
   or response.get('conversation_url')!=r['chatgpt_url'] or any(response.get(k)!=r[k] or sidecar.get(k)!=r[k] for k in ['identity','execution_id'])
   or sidecar.get('instruction')!=r['instruction'] or sidecar.get('execution_mode')!='manual_workflow'
   or Path(r.get('response_path','')).resolve()!=s.resolve() or Path(r.get('download_dir','')).resolve()!=d.resolve()):return None
  if not re.fullmatch('[a-f0-9]{32}',r['execution_id']):return None
  expected=hashlib.sha256(json.dumps({'instruction':r['instruction'],'app_id':sidecar['app_id']},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
  if expected!=r['identity']:return None
  if sidecar.get('status')!='failed' or sidecar.get('error')!=ERROR:return None
  if any(f.is_symlink() for f in d.iterdir()):return None
  if {f.name for f in d.iterdir()}!={'background_image.json','background_image_request.json','rpa_response.json'}:return None
  paths=[storage/'rpa/rpa_queue'/(r['execution_id']+suffix) for suffix in ['.json','.claim.json']]
  for f in paths:
   if f.is_symlink():return None
   ticket=json.loads(f.read_text())
   if any(ticket.get(k)!=r[k] for k in ['identity','execution_id']) or Path(ticket.get('request_path','')).resolve()!=p.resolve():return None
  return {'request_path':str(p.resolve()),'identity':r['identity'],'execution_id':r['execution_id'],'source_response_sha256':sha(s),'request_sha256':sha(p),'sidecar_sha256':sha(d/'background_image.json'),'empty_history_rearm':True}
 except (OSError,ValueError,KeyError,TypeError):return None
def journal_path(storage,run_id):
 if not re.fullmatch(r'run-[a-zA-Z0-9-]+',run_id):raise ValueError('INVALID_REARM_RUN')
 return Path(storage)/'rpa/empty-history-rearms'/run_id/'journal.json'
def read(storage,run_id):
 try:
  p=journal_path(storage,run_id)
  if p.is_symlink() or p.parent.is_symlink() or not p.is_file():return None
  j=json.loads(p.read_text());r=Path(j['request_path']);base=p.parent.resolve()
  if j['run_id']!=run_id or j['status'] not in ['PREPARED','REARMED'] or len(j['files'])!=3 or not r.resolve().is_relative_to(Path(storage).resolve()/'rpa/backgrounds'):return None
  if sha(r)!=j['request_sha256'] or sha(r.parent/'background_image.json')!=j['sidecar_sha256']:return None
  for row in j['files']:
   f=base/row['backup']
   if f.parent!=base or f.is_symlink() or sha(f)!=row['sha256']:return None
  if j['status']=='REARMED' and any(Path(row['active']).exists() for row in j['files']):return None
  return j
 except (OSError,ValueError,KeyError,TypeError):return None
def pending(storage,task_id):
 try:
  items=[read(storage,p.parent.name) for p in (Path(storage)/'rpa/empty-history-rearms').glob('*/journal.json')]
  items=[j for j in items if j and j['task_id']==task_id and j['status'] in ['PREPARED','REARMED']]
  return items[-1] if items else None
 except (TypeError,OSError,ValueError):return None
def rearm(storage,task_id,run_id,expected):
 storage=Path(storage).resolve();jp=journal_path(storage,run_id);j=read(storage,run_id)
 if jp.exists() and not j:raise ValueError('REARM_JOURNAL_CHANGED')
 if not j:
  actual=proof(expected['request_path'],storage)
  if not actual or any(actual[k]!=expected.get(k) for k in actual):raise ValueError('REARM_PROOF_CHANGED')
  p=Path(actual['request_path']);execution=actual['execution_id'];originals=[storage/'rpa/rpa_queue'/(execution+'.json'),storage/'rpa/rpa_queue'/(execution+'.claim.json'),p.parent/'rpa_response.json'];jp.parent.mkdir(parents=True,exist_ok=True);rows=[]
  for n,f in enumerate(originals):
   name='receipt-'+str(n)+'.json';backup=jp.parent/name;raw=f.read_bytes()
   if backup.exists():
    if backup.is_symlink() or backup.read_bytes()!=raw:raise ValueError('REARM_BACKUP_CHANGED')
   else:
    with backup.open('xb') as h:h.write(raw);h.flush();os.fsync(h.fileno())
   rows.append({'active':str(f),'backup':name,'sha256':hashlib.sha256(raw).hexdigest()})
  j={**expected,**actual,'task_id':task_id,'run_id':run_id,'status':'PREPARED','files':rows};write(jp,j)
 if j['task_id']!=task_id:raise ValueError('REARM_TASK_CHANGED')
 if j['status']=='REARMED':return j
 request=Path(j['request_path']);execution=j['execution_id'];allowed=[storage/'rpa/rpa_queue'/(execution+'.json'),storage/'rpa/rpa_queue'/(execution+'.claim.json'),request.parent/'rpa_response.json']
 for n,row in enumerate(j['files']):
  active=Path(row['active']);retired=jp.parent/('retired-'+str(n)+'.json')
  if active!=allowed[n] or retired.is_symlink():raise ValueError('REARM_PATH_CHANGED')
  if retired.exists():
   if sha(retired)!=row['sha256']:raise ValueError('REARM_ARCHIVE_CHANGED')
  else:
   if active.is_symlink() or sha(active)!=row['sha256']:raise ValueError('REARM_ACTIVE_CHANGED')
   os.replace(active,retired)
 j['status']='REARMED';write(jp,j);return j
def consumed(storage,run_id):
 p=journal_path(storage,run_id);j=read(storage,run_id)
 if j:j['status']='CONSUMED';write(p,j)
