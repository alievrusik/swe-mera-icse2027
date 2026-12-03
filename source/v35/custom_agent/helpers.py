"""Planning and exact edits; all repository access stays in environment.exec."""
import asyncio
import json
import shlex

PLAN_PROMPT = '''Make a grounded plan using the supplied repository observations.
Separate observed facts from unverified hypotheses. Do not invent paths or API behavior.
Return at most 250 words with: requirements; evidence to locate; competing root-cause
hypotheses; smallest reproduction; narrow fix strategy; focused validation and
boundary cases; stopping condition. Read repository instructions first. Prioritize
observations that distinguish hypotheses. No tools, code patch, or final answer yet.'''

async def plan(agent, client, endpoint, key, instruction, trajectory):
    payload = {'model':agent._api_model_name(), 'messages':[
        {'role':'system','content':PLAN_PROMPT}, {'role':'user','content':instruction}],
        'temperature':0, 'max_tokens':1024,
        'chat_template_kwargs':{'enable_thinking':False}}
    try:
        limit=agent._time_limit(60)
        response=await asyncio.wait_for(client.post(endpoint,
            headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},
            json=payload, timeout=limit), limit)
        response.raise_for_status()
        data=response.json()
        usage=data.get('usage') or {}
        for k in ('prompt_tokens','completion_tokens'):
            trajectory['usage'][k]+=int(usage.get(k) or 0)
        trajectory['usage']['cached_tokens']+=int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
        text=data['choices'][0]['message'].get('content')
        if not isinstance(text,str) or not text.strip(): raise ValueError('Empty plan')
        trajectory['initial_plan']=text[:5000]
        return 'Provisional plan (unverified hypotheses, revise from tool evidence):\n'+text[:5000]
    except Exception as exc:
        trajectory['planning_error']=type(exc).__name__
        return 'Planning unavailable. Inspect repository instructions, locate the bug, reproduce, fix, and verify.'

EDIT_SCRIPT = r'''
import os, pathlib, sys, json, tempfile, stat
a=json.loads(sys.argv[1]); root=pathlib.Path.cwd().resolve(); p=(root/a['path']).resolve()
if not p.is_relative_to(root) or '.git' in p.relative_to(root).parts: raise ValueError('Path must stay in repository, outside .git')
raw=p.read_bytes(); text=raw.decode('utf-8'); old=a['old']; new=a['new']
if not old or text.count(old)!=1: raise ValueError('old must match exactly once; inspect current file and retry')
updated=text.replace(old,new,1)
if p.suffix=='.py': compile(updated,str(p),'exec')
fd,name=tempfile.mkstemp(prefix='.swe-edit-',dir=p.parent)
try:
 with os.fdopen(fd,'wb') as f: f.write(updated.encode('utf-8'))
 os.chmod(name,stat.S_IMODE(p.stat().st_mode)); os.replace(name,p)
finally:
 if os.path.exists(name): os.unlink(name)
print('Exact replacement applied. Python syntax checked when applicable; behavior NOT verified. Run a focused check.')
'''

def edit_command(args):
    if not isinstance(args,dict) or set(args)!={'path','old','new'}: raise ValueError('Expected path, old, new')
    if not all(isinstance(v,str) for v in args.values()) or any(len(v)>64000 for v in args.values()): raise ValueError('Invalid edit arguments')
    if not args['old']: raise ValueError('Empty old')
    return 'python3 -c '+shlex.quote(EDIT_SCRIPT)+' '+shlex.quote(json.dumps(args))

EDIT_TOOL = {'type':'function','function':{'name':'edit_exact',
    'description':'Replace one unique exact text occurrence in an existing UTF-8 repository file. Read file first. Rejects ambiguous matches and invalid Python syntax without writing. Then verify behavior with run_check.',
    'parameters':{'type':'object','properties':{k:{'type':'string'} for k in ('path','old','new')},
                  'required':['path','old','new'],'additionalProperties':False}}}

BOOTSTRAP_SCRIPT = r'''
import pathlib,subprocess,re,json,sys
root=pathlib.Path.cwd().resolve(); issue=json.loads(sys.argv[1])
files=subprocess.run(['git','ls-files','-z'],capture_output=True,check=True,timeout=10).stdout.decode(errors='replace').split('\0')
paths=[p for p in files if p and len(p)<300]
words=set(re.findall(r'[A-Za-z_][A-Za-z_0-9]{4,}',issue))
mentioned=set(re.findall(r'[\w./-]+\.(?:py|go|php|js|ts|rs|java|cpp)',issue))
def score(p):
 return 100*any(p.endswith(m.lstrip('/')) or pathlib.PurePosixPath(p).name==pathlib.PurePosixPath(m).name for m in mentioned)+sum(w.lower() in p.lower() for w in words)
selected=[p for p in sorted(paths,key=lambda p:(-score(p),p)) if score(p)>0][:5]
for p in ['AGENTS.md','README.md','pyproject.toml','go.mod','composer.json','phpunit.xml']:
 if p in paths and p not in selected:selected.insert(0,p)
print('Repository file map (bounded):\n'+'\n'.join(paths[:180]))
for name in selected[:9]:
 p=(root/name).resolve()
 if not p.is_relative_to(root) or not p.is_file() or p.stat().st_size>200000:continue
 try:text=p.read_text()
 except (UnicodeError,OSError):continue
 lines=text.splitlines();print('\nFILE '+name+' (bounded excerpt, reread relevant region):')
 hit=next((i for i,l in enumerate(lines) if any(w in l for w in words if len(w)>7)),0)
 start=max(0,hit-15)
 print('\n'.join(str(i+1)+': '+lines[i] for i in range(start,min(len(lines),start+75)))[:3000])
'''

async def bootstrap(agent, environment, instruction, trajectory):
    command='python3 -c '+shlex.quote(BOOTSTRAP_SCRIPT)+' '+shlex.quote(json.dumps(instruction[:20000]))
    try:
        result=await agent._exec(environment,command,45)
        text=('exit_code: '+str(result.return_code)+'\n'+(result.stdout or '')+'\n'+(result.stderr or ''))[:22000]
        trajectory['bootstrap_context']=text
        return text
    except Exception as exc:
        trajectory['bootstrap_error']=type(exc).__name__
        return 'Automatic context collection failed; inspect repository manually.'
