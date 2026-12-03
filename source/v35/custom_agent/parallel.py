"""Two independent attempts run concurrently, then one patch is selected.

Attempt 1 works in /testbed as usual. Attempt 2 works in a full copy of the
repository at WT2. Every command of attempt 2 is rewritten so that /testbed points
to the copy, and the copy's sources are first on PYTHONPATH (editable installs in
the image point to /testbed); command output is rewritten back, so the model of
attempt 2 sees an ordinary /testbed. Both attempts share the time budget minus a
reserve for selection. The chosen patch always ends up in /testbed; on any error
attempt 1's tree is left as it is.
"""
import asyncio
import copy
import json
import re
import shlex
import types
from collections import deque

from harbor.models.agent.context import AgentContext

from .stagnation_adviser import StagnationAgent
from .multi_attempt_helper import SCRIPT as SNAPSHOT
from . import settings as _settings

ROOT = '/testbed'
WT2 = '/tmp/cc_wt2'
STATE1, STATE2 = '/tmp/.cc_p2a', '/tmp/.cc_p2b'
RESERVE = getattr(_settings, 'P2_RESERVE_SECONDS', 150)
MAX_REPO_MB = getattr(_settings, 'P2_MAX_REPO_MB', 3000)
SECOND_SAMPLING = getattr(_settings, 'P2_SECOND_SAMPLING', {'temperature': 0.7, 'top_p': 0.8, 'top_k': 20, 'presence_penalty': 1.5})

JUDGE = '''You compare two candidate patches for the same issue. Decide which one more
completely and correctly implements the behaviour the issue requires, including edge
cases and other callers of the changed code, without breaking existing behaviour.
A patch that only silences a symptom, special-cases the reported example, or leaves
part of the request undone is worse. Ignore added scratch or reproduction files.
Answer with JSON: "choice" is "A" or "B", "reason" is one short sentence.'''


def _norm(diff):
    return '\n'.join(l.rstrip() for l in diff.splitlines() if not l.startswith(('index ', 'diff --git')))


class _Mirror(StagnationAgent):
    """Attempt 2: same agent, every command redirected to the copy."""
    _p2_root = WT2

    async def _exec(self, environment, command, timeout=None):
        root = self._p2_root
        command = command.replace(ROOT, root)
        command = (f'export PYTHONPATH={root}/src:{root}${{PYTHONPATH:+:$PYTHONPATH}}; ' + command)
        result = await super()._exec(environment, command, timeout)
        out = types.SimpleNamespace(return_code=result.return_code,
                                    stdout=(result.stdout or '').replace(root, ROOT),
                                    stderr=(result.stderr or '').replace(root, ROOT))
        return out


class ParallelAgent(StagnationAgent):
    async def _sh(self, environment, command, timeout=120, cwd=None):
        old = self.workdir
        if cwd:
            self.workdir = cwd
        try:
            return await StagnationAgent._exec(self, environment, command, timeout)
        finally:
            self.workdir = old

    async def _helper(self, environment, state, cwd, *args, timeout=90):
        r = await self._sh(environment, 'python3 -c ' + shlex.quote(SNAPSHOT) + ' ' +
                           ' '.join(shlex.quote(a) for a in (state,) + args), timeout, cwd)
        if r.return_code != 0:
            raise RuntimeError('snapshot helper: ' + str(r.stderr or r.stdout)[-600:])
        return json.loads((r.stdout or '').strip().splitlines()[-1])

    def _sibling(self):
        other = copy.copy(self)
        other.__class__ = _Mirror
        other.logs_dir = self.logs_dir / 'attempt2'
        other.workdir = WT2
        other._recent_runs = deque(maxlen=self._recent_runs.maxlen)
        other._recent_checks, other._evidence = [], []
        other._sampling = SECOND_SAMPLING
        return other

    @staticmethod
    def _read(path):
        try:
            return json.loads(path.read_text())
        except Exception:
            return {}

    @staticmethod
    def _score(traj):
        stop = traj.get('stop_reason')
        if stop in (None, 'error', 'cancelled'):
            return -1
        score = 2 if stop in ('submitted', 'submitted_unverified') else 0
        checks = [c for c in traj.get('checks', []) if c.get('fingerprint')]
        if checks and checks[-1].get('return_code') == 0:
            score += 1
        return score

    async def _judge(self, instruction, a, b):
        import httpx
        access = self.model_connection
        payload = dict(model=self._api_model_name(), temperature=0, max_tokens=400,
                       response_format={'type': 'json_schema', 'json_schema': {'name': 'verdict', 'schema': {
                           'type': 'object', 'additionalProperties': False, 'required': ['choice', 'reason'],
                           'properties': {'choice': {'type': 'string', 'enum': ['A', 'B']},
                                          'reason': {'type': 'string', 'maxLength': 400}}}}},
                       chat_template_kwargs={'enable_thinking': False},
                       messages=[dict(role='system', content=JUDGE),
                                 dict(role='user', content='ISSUE:\n' + instruction[:12000] + '\n\nPATCH A:\n'
                                      + a[:14000] + '\n\nPATCH B:\n' + b[:14000])])
        limit = max(10, min(120, self._remaining() - 30))
        async with httpx.AsyncClient() as client:
            r = await asyncio.wait_for(client.post(access.base_url.rstrip('/') + '/chat/completions',
                headers={'Authorization': 'Bearer ' + access.api_key}, json=payload, timeout=limit), limit)
        r.raise_for_status()
        text = r.json()['choices'][0]['message'].get('content') or ''
        try:
            choice = json.loads(text).get('choice')
        except ValueError:
            found = re.findall(r'"choice"\s*:\s*"([AB])"', text)
            choice = found[-1] if found else None
        return (choice if choice in ('A', 'B') else None), text[-600:]

    async def run(self, instruction, environment, context):
        log = {'mode': 'single', 'events': []}
        total = self.budget_seconds
        end = self._clock() + total
        self._deadline = end
        second = None
        try:
            size = await self._sh(environment, f'du -sm {ROOT} | cut -f1; df -Pm /tmp | tail -1', 60, ROOT)
            nums = re.findall(r'\d+', size.stdout or '')
            repo_mb = int(nums[0]) if nums else 10 ** 9
            free_mb = int((size.stdout or '').strip().splitlines()[-1].split()[3]) if size.return_code == 0 else 0
            log['repo_mb'], log['free_mb'] = repo_mb, free_mb
            if repo_mb <= MAX_REPO_MB and free_mb > 2 * repo_mb + 500:
                await self._helper(environment, STATE1, ROOT, 'init')
                cp = await self._sh(environment, f'rm -rf {WT2} && cp -a {ROOT} {WT2}', 300, ROOT)
                if cp.return_code == 0:
                    # A copied repository needs its index refreshed before git stash create works.
                    await self._sh(environment, 'git update-index -q --refresh >/dev/null 2>&1; true', 120, WT2)
                    await self._helper(environment, STATE2, WT2, 'init')
                    second = self._sibling()
                    log['mode'] = 'parallel'
                else:
                    log['events'].append('copy_failed: ' + (cp.stderr or '')[-300:])
        except Exception as exc:
            log['events'].append('prepare_failed: ' + repr(exc)[:300])
            second = None

        if second is None:
            try:
                return await super().run(instruction, environment, context)
            finally:
                context.metadata = dict(context.metadata or {}, parallel=log)

        budget = max(60, int(end - self._clock() - RESERVE))
        self.budget_seconds = second.budget_seconds = budget
        ctx2 = AgentContext()
        res = await asyncio.gather(super().run(instruction, environment, context),
                                   StagnationAgent.run(second, instruction, environment, ctx2),
                                   return_exceptions=True)
        self.budget_seconds = total
        self._deadline = max(end, self._clock() + 60)   # selection gets the reserve
        for i, r in enumerate(res, 1):
            if isinstance(r, BaseException):
                log['events'].append(f'attempt{i}_raised: {type(r).__name__}: {str(r)[:200]}')
        try:
            t1 = self._read(self.logs_dir / 'react-bash-trajectory.json')
            t2 = self._read(second.logs_dir / 'react-bash-trajectory.json')
            p1 = await self._helper(environment, STATE1, ROOT, 'save', 'a1')
            p2 = await self._helper(environment, STATE2, WT2, 'save', 'a2')
            s1 = -1 if isinstance(res[0], BaseException) else self._score(t1)
            s2 = -1 if isinstance(res[1], BaseException) else self._score(t2)
            log.update(stop1=t1.get('stop_reason'), stop2=t2.get('stop_reason'), score1=s1, score2=s2,
                       empty1=p1['empty'], empty2=p2['empty'])
            choice, why = 1, 'default'
            if p2['empty'] or s2 < 0:
                why = 'attempt2_unusable'
            elif p1['empty'] or s1 < 0:
                choice, why = 2, 'attempt1_unusable'
            elif _norm(p1['diff']) == _norm(p2['diff']):
                why = 'identical'
            elif s1 != s2:
                choice, why = (1 if s1 > s2 else 2), 'score'
            elif self._remaining() > 40:
                try:
                    verdict, text = await self._judge(instruction, p1['diff'], p2['diff'])
                    log['judge'] = text
                    if verdict:
                        choice, why = (1 if verdict == 'A' else 2), 'judge'
                except Exception as exc:
                    log['events'].append('judge_failed: ' + repr(exc)[:200])
            log['selected'], log['reason'] = choice, why
            if choice == 2:
                mv = await self._sh(environment, f'cp {STATE2}/a2.diff {STATE2}/a2.tar {STATE2}/a2.json {STATE1}/', 60, ROOT)
                if mv.return_code != 0:
                    raise RuntimeError('copy of attempt 2 patch failed')
                applied = await self._helper(environment, STATE1, ROOT, 'apply', 'a2')
                log['applied_ok'] = applied['fingerprint'] == applied['expected']
                if not log['applied_ok']:
                    raise RuntimeError('attempt 2 patch did not reproduce')
                if t2.get('working_note'):
                    context.metadata = dict(context.metadata or {}, working_note=t2['working_note'])
        except Exception as exc:
            log['events'].append('select_failed: ' + repr(exc)[:300])
            if log.get('selected') == 2:
                try:
                    self._deadline = self._clock() + 45
                    await self._helper(environment, STATE1, ROOT, 'apply', 'a1')
                    log['selected'], log['reason'] = 1, 'restored_after_error'
                except Exception as exc2:
                    log['events'].append('restore_failed: ' + repr(exc2)[:300])
        finally:
            for k in ('n_input_tokens', 'n_output_tokens', 'n_cache_tokens'):
                setattr(context, k, (getattr(context, k) or 0) + (getattr(ctx2, k) or 0))
            context.metadata = dict(context.metadata or {}, parallel=log)
            try:
                (self.logs_dir / 'parallel.json').write_text(json.dumps(log, ensure_ascii=False, indent=1))
            except Exception:
                pass
