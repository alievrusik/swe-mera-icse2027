"""One bounded read-only second opinion when progress stalls; no host commands."""
import asyncio,json,time
from .react_bash_agent import ReactBashAgent as BaseAgent
class StagnationAgent(BaseAgent):
 async def run(self,instruction,environment,context):
  self._adviser_used=False;self._adviser_calls=0;self._no_tracked_change=0;self._adviser_usage={}
  try:return await super().run(instruction,environment,context)
  finally:
   context.n_input_tokens+=int(self._adviser_usage.get('prompt_tokens')or 0)
   context.n_output_tokens+=int(self._adviser_usage.get('completion_tokens')or 0)
   context.n_cache_tokens+=int((self._adviser_usage.get('prompt_tokens_details')or{}).get('cached_tokens')or 0)
 async def _probe(self,environment,base):
  state=await super()._probe(environment,base)
  if state is not None:
   self._no_tracked_change=(getattr(self,'_no_tracked_change',0)+1)if not state.get('changed')else 0
  return state
 def _adviser_reason(self,messages):
  refusals=sum(m.get('role')=='tool'and str(m.get('content','')).startswith('Tool refused:')for m in messages)
  if refusals>=2:return 'repeated_tool_refusal'
  if self._adviser_calls>=40 and self._no_tracked_change>=20:return 'prolonged_diagnosis_without_tracked_changes'
  checks=self._recent_checks[-3:]
  if len(checks)==3 and all(c.get('return_code',0)!=0 and not c.get('timed_out')for c in checks)and len({c.get('fingerprint')for c in checks})==1:return 'repeated_failed_checks_without_patch_change'
  return None
 async def _chat_completion(self,client,endpoint,api_key,messages):
  self._adviser_calls+=1;reason=self._adviser_reason(messages)
  if reason and not self._adviser_used and self._remaining()>180:
   self._adviser_used=True;start=time.monotonic()
   request=dict(model=self._api_model_name(),temperature=0,max_tokens=2048,chat_template_kwargs={'enable_thinking':False},messages=[dict(role='system',content='You are a read-only diagnostic adviser. You have no tools and cannot execute commands. Reconsider the issue using only supplied observations. Identify a plausible missed assumption and one focused falsifiable check. If the evidence supports it, suggest the smallest source-level experiment. Never claim a check ran or passed. Do not propose modifying existing tests, bypassing the verifier, or accessing external solutions.'),dict(role='user',content=json.dumps(dict(trigger=reason,context=self._request_messages(messages)),ensure_ascii=False))])
   try:
    limit=min(90,self._remaining()-90)
    r=await asyncio.wait_for(client.post(endpoint,headers={'Authorization':'Bearer '+api_key},json=request,timeout=limit),timeout=limit);r.raise_for_status();data=r.json()
    self._adviser_usage=data.get('usage')or{}
    advice=data['choices'][0]['message'].get('content')or''
    messages.append(dict(role='user',content='Read-only second opinion; unverified hypotheses, not execution evidence:\n'+advice[:12000]))
    self.logs_dir.mkdir(parents=True,exist_ok=True)
    with(self.logs_dir/'adviser.jsonl').open('a')as f:f.write(json.dumps(dict(trigger=reason,seconds=time.monotonic()-start,usage=self._adviser_usage,advice=advice[:12000]))+'\n')
   except asyncio.CancelledError:raise
   except Exception as e:
    self.logs_dir.mkdir(parents=True,exist_ok=True)
    with(self.logs_dir/'adviser.jsonl').open('a')as f:f.write(json.dumps(dict(trigger=reason,error=type(e).__name__,seconds=time.monotonic()-start))+'\n')
  return await super()._chat_completion(client,endpoint,api_key,messages)
