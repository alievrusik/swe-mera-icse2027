"""Pi-inspired ranged reads and atomic exact multi-edit; all I/O is task-side."""
import json,shlex

READ_TOOL={'type':'function','function':{'name':'read_file',
 'description':'Read a UTF-8 source file with line numbers and pagination. Use start_line/line_count; returned line numbers are labels, not file content.',
 'parameters':{'type':'object','properties':{'path':{'type':'string','description':'Path relative to repository'},'start_line':{'type':'integer','minimum':1},'line_count':{'type':'integer','minimum':1,'maximum':400}},'required':['path'],'additionalProperties':False}}}
EDIT_TOOL={'type':'function','function':{'name':'edit_file',
 'description':'Apply 1-8 exact, unique, non-overlapping replacements to ONE existing file atomically. All old texts match the original file. Read first; omit read_file line-number labels. Run a check afterwards.',
 'parameters':{'type':'object','properties':{'path':{'type':'string'},'edits':{'type':'array','minItems':1,'maxItems':8,'items':{'type':'object','properties':{'old':{'type':'string'},'new':{'type':'string'}},'required':['old','new'],'additionalProperties':False}}},'required':['path','edits'],'additionalProperties':False}}}

SCRIPT=r'''
import json,pathlib,os,sys,tempfile,stat
try:
 a=json.loads(sys.argv[1]);root=pathlib.Path.cwd().resolve();relative=pathlib.Path(a['path'])
 if relative.is_absolute():raise ValueError('Use a repository-relative path')
 p=(root/relative).resolve()
 if not p.is_relative_to(root) or '.git' in p.relative_to(root).parts:raise ValueError('Path must stay inside repository, outside .git')
 if not p.is_file():raise ValueError('Expected an existing regular file; use bash for new files')
 if p.stat().st_size>2097152:raise ValueError('File exceeds 2 MiB; use bounded bash inspection')
 raw=p.read_bytes()
 if b'\0' in raw:raise ValueError('Binary files are unsupported')
 bom=b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
 text=raw[len(bom):].decode('utf-8')
 if a['operation']=='read_file':
  lines=text.splitlines();start=a.get('start_line',1);count=a.get('line_count',200)
  if start>len(lines) and lines:raise ValueError('start_line exceeds file length '+str(len(lines)))
  shown=[];used=0;last=start-1;partial=False
  for n in range(start-1,min(len(lines),start-1+count)):
   item=str(n+1)+': '+lines[n]
   if used+len(item)+1>7600:
    if not shown:
     shown.append(item[:7400]+' [line shortened; use bash for a character slice]');last=n+1;partial=True
    break
   shown.append(item);used+=len(item)+1;last=n+1
  print('FILE '+str(relative)+' | lines '+str(start)+'..'+str(last)+' of '+str(len(lines)))
  print('\n'.join(shown))
  if last<len(lines):print('MORE: call read_file with start_line='+str(last+1))
  if partial:print('WARNING: the displayed long line was shortened; reread it with a bounded bash slice before editing.')
 elif a['operation']=='edit_file':
  spans=[]
  for edit in a['edits']:
   old,new=edit['old'],edit['new']
   crlf='\r\n' in text and '\n' not in text.replace('\r\n','')
   if text.count(old)!=1 and crlf and '\r' not in old:
    old=old.replace('\n','\r\n')
   if crlf:new=new.replace('\r\n','\n').replace('\n','\r\n')
   hits=text.count(old)
   if hits!=1:raise ValueError('old text must match exactly once; found '+str(hits)+'. Reread the relevant file range and include unique surrounding text.')
   start=text.index(old);end=start+len(old)
   if any(start<e and end>s for s,e,_ in spans):raise ValueError('Edits overlap; merge nearby replacements')
   spans.append((start,end,new))
  updated=text
  for start,end,new in sorted(spans,reverse=True):updated=updated[:start]+new+updated[end:]
  if p.suffix=='.py':compile(updated,str(p),'exec')
  fd,name=tempfile.mkstemp(prefix='.swe-edit-',dir=p.parent)
  try:
   with os.fdopen(fd,'wb') as f:f.write(bom+updated.encode('utf-8'))
   os.chmod(name,stat.S_IMODE(p.stat().st_mode));os.replace(name,p)
  finally:
   if os.path.exists(name):os.unlink(name)
  print(json.dumps({'status':'edited','path':str(relative),'replacements':len(spans),'verification':'not run; use run_check'}))
 else:raise ValueError('Unknown operation')
except Exception as e:
 print(json.dumps({'status':'error','error_type':type(e).__name__,'message':str(e)[:2000],'verification':'no successful edit reported'}));sys.exit(2)
'''

def file_command(name,args):
 if name not in ('read_file','edit_file') or not isinstance(args,dict):raise ValueError('Invalid file tool')
 args=json.loads(json.dumps(args))
 if 'note'in args:
  if not isinstance(args['note'],str)or len(args['note'])>6000:raise ValueError('note must be a string of at most 6000 characters')
  args.pop('note')
 if 'check'in args:
  if type(args['check'])is not bool:raise ValueError('check must be boolean')
  args.pop('check')  # Reading/editing is never treated as a successful test.
 if name=='edit_file':
  args=json.loads(json.dumps(args))
  edits=args.get('edits')
  if isinstance(edits,list) and edits and all(isinstance(e,dict) for e in edits):
   paths=[e['path'] for e in edits if 'path' in e]
   if paths:
    if len(paths)!=len(edits) or any(not isinstance(p,str) or p!=paths[0] for p in paths) or ('path' in args and args['path']!=paths[0]):
     raise ValueError('Use one file: top-level path and edits containing only old/new; nested paths must all agree')
    args['path']=paths[0]
    for e in edits:e.pop('path')
 allowed={'path','start_line','line_count'} if name=='read_file' else {'path','edits'}
 if set(args)-allowed:
  raise ValueError('Unexpected keys: '+', '.join(sorted(set(args)-allowed))+'. note is supported only by bash. For edit_file use {path: file, edits: [{old: text, new: text}]}')
 if set(args)-allowed or not isinstance(args.get('path'),str) or not args['path'] or len(args['path'])>500:raise ValueError('Expected top-level path; edit_file shape: {path: file, edits: [{old: text, new: text}]}; read_file: {path: file, start_line: 1, line_count: 200}')
 if name=='read_file':
  for key,default,maximum in [('start_line',1,10000000),('line_count',200,400)]:
   if type(args.get(key,default)) is not int or not 1<=args.get(key,default)<=maximum:raise ValueError('Invalid '+key)
 else:
  edits=args.get('edits')
  if not isinstance(edits,list) or not 1<=len(edits)<=8:raise ValueError('Expected 1-8 edits')
  for e in edits:
   if not isinstance(e,dict) or set(e)!={'old','new'} or not all(isinstance(e[k],str) for k in e) or not e['old']:raise ValueError('Each edit needs nonempty old and string new')
  if sum(len(e['old'])+len(e['new']) for e in edits)>100000:raise ValueError('Edit arguments too large; split the change')
 return 'python3 -c '+shlex.quote(SCRIPT)+' '+shlex.quote(json.dumps(dict(args,operation=name)))
