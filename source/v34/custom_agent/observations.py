"""Rule-based log excerpts: preserve head, failure evidence and tail under one cap."""
import re
ERROR=re.compile(r'(?i)(traceback|assertionerror|fatal error|panic:|\bfailed\b|\bfail:|\berror:|\bexception\b|^E\s|undefined:|syntax error)')
def excerpt(text,limit):
 text=str(text or '')
 if len(text)<=limit:return text
 if limit<600:
  marker='\n[...omitted...]\n';n=max(0,(limit-len(marker))//2)
  return (text[:n]+marker+text[-n:])[:limit]
 # Keep the same character budget as V6; no LLM calls or invented summaries.
 lines=text.splitlines(keepends=True)
 head=limit//5;tail=limit//4;room=limit-head-tail-220
 windows=[];last=-10
 for i,line in enumerate(lines):
  if ERROR.search(line) and i-last>4:
   block=''.join(lines[max(0,i-2):min(len(lines),i+5)])
   windows.append('[original log lines '+str(max(0,i-2)+1)+'..'+str(min(len(lines),i+5))+']\n'+block)
   last=i
   if len(windows)==3:break
 if not windows:
  marker='\n[...middle omitted; showing original head/tail...]\n'
  n=(limit-len(marker))//2;return text[:n]+marker+text[-n:]
 each=max(1,room//len(windows));evidence='\n'.join(w[:each] for w in windows)
 answer=text[:head]+'\n[...omitted; selected original failure excerpts follow...]\n'+evidence+'\n[...omitted; original tail follows...]\n'+text[-tail:]
 return answer[:limit]
