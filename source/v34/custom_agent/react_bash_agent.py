"""Deadline-aware Harbor agent; repository operations use environment.exec only."""
from __future__ import annotations

import asyncio
import copy
import json
import re
import shlex
import time
from datetime import datetime, timezone

import httpx
from .helpers import bootstrap, plan
from .file_tools import READ_TOOL, EDIT_TOOL, file_command
from .observations import excerpt
from .settings import FILE_TOOLS, SMART_OBSERVATIONS
from collections import deque

from harbor.agents.base import BaseAgent
from harbor.agents.model_connection import ModelConnectionSpec
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from .settings import DIRECTION, VARIANT, MEMORY_ENABLED, HISTORY_STEPS, BUDGET_SECONDS, REVIEW_RESERVE_SECONDS
from . import settings as _settings

# Optional knobs; absent names keep the V19-05 behaviour.
STABLE_CONTEXT = getattr(_settings, 'STABLE_CONTEXT', False)
CTX_HIGH_CHARS = getattr(_settings, 'CTX_HIGH_CHARS', 100000)
CTX_LOW_CHARS = getattr(_settings, 'CTX_LOW_CHARS', 60000)
SAMPLING = getattr(_settings, 'SAMPLING', {'temperature': 0})

LOOP_WINDOW = 16
LOOP_WARN = 3
LOOP_NUDGE = 5
LOOP_REFUSE = 7

SUBMIT_COMMAND = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
SYSTEM_PROMPT = """You are an autonomous software-engineering agent.
Solve the issue in /testbed by inspecting code, making minimal implementation
changes and running relevant checks. Use exactly one tool call per turn. Prefer read_file for source ranges and edit_file for targeted edits; use bash for search, new files and other commands, run_check for tests. edit_file batches non-overlapping exact replacements against one original file; exclude read_file line-number labels from old text. If an edit is rejected, reread the relevant range; do not repeatedly guess.
Commands run in separate shells; cd and environment changes do not persist.
Preserve existing tests. Do not access reference fixes or evaluation artifacts.
Use only the task's permitted filesystem and network. Temporary reproductions
must stay inside /testbed; remove only files you created before submitting.
Use run_check with {"command": "python -m pytest tests/test_example.py -q"} for tests.
Never append check=true to a shell command. The older bash check boolean is also supported. This records an attempted
verification, not a claim that the task is solved. Explain environment failures.
Inspect git diff and verify your latest changes before finishing. Submit using
exactly: echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT
The harness may return review findings; address them before submitting again.
Never discard implementation changes merely to satisfy the review checker.
"""
MEMORY_PROMPT = """
Work through: locate relevant implementation -> reproduce -> focused fix
-> rerun reproduction and related existing tests -> inspect final diff.
Use existing project instructions and dependencies; avoid unnecessary installs
or running an expensive full suite before locating the bug.
Use the optional note field on bash to REPLACE your working summary whenever
you learn something important. Include relevant paths, current hypothesis,
changes, checks and their results, unresolved questions, and next action.
Keep the summary under 6000 characters. Notes persist when old turns disappear.
Notes are your own claims; actual tool results are the evidence. Avoid copying
large code blocks or long reasoning into notes. Do not store notes in repo files.
"""

# Only the task repository is inspected, against its initial HEAD even if committed.
PROBE_SCRIPT = r'''
import hashlib, json, pathlib, subprocess, sys
def git(*args):
    return subprocess.run(['git', *args], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True).stdout
base = sys.argv[1] or git('rev-parse', 'HEAD').decode().strip()
diff = git('diff', '--binary', base, '--')
paths = git('diff', '--no-renames', '--name-only', '-z', base, '--').split(b'\0')
extra = git('ls-files', '--others', '--exclude-standard', '-z').split(b'\0')
digest = hashlib.sha256(diff)
untracked = []
for name in sorted(p for p in extra if p):
    text = name.decode('utf-8', 'surrogateescape')
    p = pathlib.Path(text)
    digest.update(name + b'\0')
    if p.is_symlink():
        digest.update(str(p.readlink()).encode())
    elif p.is_file():
        with p.open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(chunk)
    untracked.append(text)
check = subprocess.run(['git', 'diff', '--check', base, '--'],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
print(json.dumps(dict(base=base, fingerprint=digest.hexdigest(),
    changed=[p.decode('utf-8', 'surrogateescape') for p in paths if p],
    untracked=untracked, diff_check=check.returncode,
    diff_check_output=(check.stdout+check.stderr).decode(errors='replace')[:4000])))
'''


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _truncate(text, limit):
    text = str(text or "")
    if len(text) <= limit:
        return text
    marker = f"\n... [output shortened; original {len(text)} characters] ...\n"
    size = max(0, limit - len(marker))
    return text[:size // 2] + marker + text[-(size - size // 2):] if size else marker[:limit]


def _is_test_path(path):
    parts = path.lower().split('/')
    name = parts[-1]
    return (any(p in {'test', 'tests', '__tests__', 'spec', 'specs'} for p in parts[:-1])
            or name.startswith('test_') or name.endswith(('_test.go', '_test.py', 'test.php'))
            or bool(re.search(r'\.(test|spec)\.', name)))


class BudgetExpired(Exception):
    pass


class ReactBashAgent(BaseAgent):
    MODEL_CONNECTION = ModelConnectionSpec(api_key_envs=("REACT_AGENT_API_KEY",),
        base_url_envs=("REACT_AGENT_BASE_URL",), passthrough=True)

    def __init__(self, max_steps=240, max_tokens=16384, command_timeout_sec=180,
                 request_timeout_sec=600, max_tool_output_chars=10000,
                 keep_full_tool_outputs=4, max_history_steps=HISTORY_STEPS,
                 budget_seconds=BUDGET_SECONDS, workdir="/testbed", *args, **kwargs):
        super().__init__(*args, **kwargs)
        for key, value in dict(max_steps=max_steps, max_tokens=max_tokens,
                command_timeout_sec=command_timeout_sec, request_timeout_sec=request_timeout_sec,
                max_tool_output_chars=max_tool_output_chars,
                keep_full_tool_outputs=keep_full_tool_outputs,
                max_history_steps=max_history_steps, budget_seconds=budget_seconds).items():
            value = int(value)
            if value <= 0:
                raise ValueError(f'{key} must be positive')
            setattr(self, key, value)
        self.workdir = workdir
        self._clock = time.monotonic
        self._deadline = self._clock() + self.budget_seconds
        self._note = ''
        self._recent_checks = []
        self._review_issue = None
        self._last_probe_error = None
        self._recent_runs = deque(maxlen=LOOP_WINDOW)
        self._loop_breaks = 0
        self._evidence = []
        self._ctx_start = 0
        self._ctx_compact = 0

    @staticmethod
    def name():
        return f'react-bash-{VARIANT}'

    def version(self):
        return '0.5.0'

    async def setup(self, environment: BaseEnvironment):
        return None

    def _remaining(self):
        return max(0., self._deadline - self._clock())

    def _time_limit(self, requested):
        remaining = self._remaining()
        if remaining <= .05:
            raise BudgetExpired()
        return min(float(requested), remaining)

    def _api_model_name(self):
        if not self.model_name:
            raise ValueError('A model must be supplied')
        return self.model_name.split('/', 1)[1] if '/' in self.model_name else self.model_name

    def _tool(self):
        props = {'command': {'type': 'string', 'description': 'Bash command in /testbed.'},
                 'check': {'type': 'boolean', 'description': 'True for a test or reproduction run.'}}
        if MEMORY_ENABLED:
            props['note'] = {'type': 'string', 'maxLength': 6000,
                'description': 'Replace persistent summary: files, hypothesis, changes, checks, next step.'}
        return {'type': 'function', 'function': {'name': 'bash',
            'description': 'Inspect, edit and verify the repository.',
            'parameters': {'type': 'object', 'properties': props,
                           'required': ['command'], 'additionalProperties': False}}}

    def _tools(self):
        check = copy.deepcopy(self._tool())
        check['function']['name'] = 'run_check'
        check['function']['description'] = (
            'Run a test or reproduction and record verification for this patch. '
            'Use command only; do not append check=true. Pipelines preserve failures.')
        return [self._tool(), check] + ([copy.deepcopy(READ_TOOL), copy.deepcopy(EDIT_TOOL)] if FILE_TOOLS else [])

    def _restart_context(self, messages, state, reason):
        # Keep the issue and complete recent tool pairs; never rewrite execution evidence.
        pairs = [i for i, msg in enumerate(messages[2:], 2) if msg.get('role') == 'assistant']
        tail = copy.deepcopy(messages[pairs[max(0, len(pairs) - 4)]:]) if pairs else []
        status = json.dumps(state or {}, ensure_ascii=False)[:10000]
        messages[:] = messages[:2] + tail + [{'role': 'user', 'content':
            reason + '\nCurrent repository probe (not a correctness verdict): ' + status
            + '\nSaved note (agent claim): ' + self._note
            + '\nRead the current implementation and git diff. Use run_check for verification.'}]

    def _status(self, omitted):
        status = f'\n\nHarness: {int(self._remaining())} seconds remaining.'
        if self._remaining() <= REVIEW_RESERVE_SECONDS:
            status += ' Final verification phase: focus on tests, diff and cleanup; avoid broad exploration.'
        if MEMORY_ENABLED and self._note:
            status += '\nYour saved working note (not independent verification):\n' + self._note
        if self._recent_checks:
            status += '\nRecent verification records:\n' + json.dumps([
                {**r, 'command': _truncate(r['command'], 500)} for r in self._recent_checks[-3:]])
        evidence = []
        for chunk in omitted:
            for msg in chunk:
                if msg.get('role') == 'assistant':
                    for call in msg.get('tool_calls', []):
                        evidence.append('Requested-call history: ' + _truncate(
                            call.get('function', {}).get('arguments', ''), 400))
                elif msg.get('role') == 'tool':
                    evidence.append('Recorded tool result: ' + _truncate(msg.get('content'), 400))
        if evidence:
            status += '\nRecent omitted evidence (may include failed/refused calls):\n' + '\n'.join(evidence[-12:])
        return status

    def _stable_messages(self, messages):
        """Append-only request history so the server prefix cache stays valid.

        Old turns are neither dropped nor shortened one step at a time. When
        the request exceeds CTX_HIGH_CHARS it is compacted once (older tool
        outputs shortened, oldest turns dropped down to CTX_LOW_CHARS) and
        then stays byte-stable again until the next compaction.
        """
        prefix = copy.deepcopy(messages[:2])
        chunks = []
        for message in messages[2:]:
            if message.get('role') == 'assistant':
                chunks.append([])
            (chunks[-1] if chunks else prefix).append(copy.deepcopy(message))
        n = len(chunks)
        shorten = excerpt if SMART_OBSERVATIONS else _truncate

        def render(index, compact):
            out = []
            for msg in chunks[index]:
                if compact and msg.get('role') == 'tool':
                    msg = {**msg, 'content': shorten(msg.get('content'), 1200)}
                out.append(msg)
            return out

        def size(msgs):
            return sum(len(str(m.get('content') or '')) + sum(
                len(str((c.get('function') or {}).get('arguments') or '')) for c in m.get('tool_calls') or [])
                for m in msgs)

        if n and self._ctx_start >= n:  # history was rebuilt shorter; start over
            self._ctx_start = self._ctx_compact = 0
        start, upto = min(self._ctx_start, n), min(self._ctx_compact, n)
        base = size(prefix)
        sizes = [size(render(i, i < upto)) for i in range(n)]
        if base + sum(sizes[start:]) > CTX_HIGH_CHARS:
            upto = max(upto, n - self.keep_full_tool_outputs)
            sizes = [size(render(i, i < upto)) for i in range(n)]
            while n - start > 8 and base + sum(sizes[start:]) > CTX_LOW_CHARS:
                start += 1
        self._ctx_start, self._ctx_compact = start, upto
        output = prefix + [m for i in range(start, n) for m in render(i, i < upto)]
        output.append({'role': 'user', 'content': self._status(chunks[:start])})
        return output

    def _request_messages(self, messages, history_steps=None):
        if STABLE_CONTEXT and history_steps in (None, self.max_history_steps):
            return self._stable_messages(messages)
        prefix = copy.deepcopy(messages[:2])
        chunks = []
        for message in messages[2:]:
            if message.get('role') == 'assistant':
                chunks.append([])
            (chunks[-1] if chunks else prefix).append(copy.deepcopy(message))
        selected = chunks[-(history_steps or self.max_history_steps):]
        if len(selected) < len(chunks) and DIRECTION != 'context':
            prefix[0]['content'] += '\nEarlier complete turns omitted. Continue from current repository state.'
        status = f'\n\nHarness: {int(self._remaining())} seconds remaining.'
        if self._remaining() <= REVIEW_RESERVE_SECONDS:
            status += ' Final verification phase: focus on tests, diff and cleanup; avoid broad exploration.'
        if MEMORY_ENABLED and self._note:
            status += '\nYour saved working note (not independent verification):\n' + self._note
        if self._recent_checks:
            status += '\nRecent verification records:\n' + json.dumps([
                {**r, 'command': _truncate(r['command'], 500)} for r in self._recent_checks[-3:]])
        if DIRECTION == 'context':
            # Keep the original issue/system stable for prefix reuse.
            evidence = []
            for chunk in chunks[:-len(selected)] if selected else chunks:
                for msg in chunk:
                    if msg.get('role') == 'assistant':
                        for call in msg.get('tool_calls', []):
                            evidence.append('Requested-call history: ' + _truncate(
                                call.get('function', {}).get('arguments', ''), 400))
                    elif msg.get('role') == 'tool':
                        evidence.append('Recorded tool result: ' + _truncate(msg.get('content'), 400))
            status += '\nRecent omitted evidence (may include failed/refused calls):\n' + '\n'.join(evidence[-12:])
        else:
            prefix[1]['content'] += status
        output = prefix + [m for chunk in selected for m in chunk]
        old_tools = [m for m in output if m.get('role') == 'tool'][:-self.keep_full_tool_outputs]
        for msg in old_tools:
            msg['content'] = (excerpt if SMART_OBSERVATIONS else _truncate)(msg.get('content'), 1200)
        # Never shorten actual tool arguments or fabricate an executed command.
        if DIRECTION == 'context':
            output.append({'role': 'user', 'content': status})
        return output

    async def _chat_completion(self, client, endpoint, api_key, messages):
        headers = {'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'}
        if self.session_id:
            headers['X-Session-ID'] = self.session_id
        history, last_error = self.max_history_steps, None
        for attempt in range(4):
            payload = {'model': self._api_model_name(),
                'messages': self._request_messages(messages, history), 'tools': self._tools(),
                'tool_choice': 'auto', 'chat_template_kwargs': {'enable_thinking': False}, **(getattr(self, '_sampling', None) or SAMPLING), 'max_tokens': self.max_tokens}
            limit = self._time_limit(self.request_timeout_sec)
            try:
                response = await asyncio.wait_for(client.post(endpoint, headers=headers,
                    json=payload, timeout=httpx.Timeout(limit, connect=min(30., limit))), limit)
                if response.status_code < 400:
                    data = response.json()
                    if not isinstance(data, dict):
                        raise ValueError('API response must be an object')
                    return data
                last_error = RuntimeError(f'LLM HTTP {response.status_code}: {_truncate(response.text, 1000)}')
                if response.status_code == 400 and 'context' in response.text.lower() and history > 2:
                    history = max(2, history // 2)
                    continue
                if response.status_code not in {408, 409, 429} and response.status_code < 500:
                    raise last_error
            except (httpx.TimeoutException, httpx.NetworkError, asyncio.TimeoutError, ValueError) as exc:
                last_error = exc
            if attempt < 3:
                await asyncio.sleep(self._time_limit(2 ** attempt))
        raise RuntimeError(f'LLM failed after 4 attempts: {last_error}')

    async def _exec(self, environment, command, timeout=None):
        limit = self._time_limit(timeout or self.command_timeout_sec)
        return await asyncio.wait_for(environment.exec(command=command, cwd=self.workdir,
                                                       timeout_sec=limit), limit)

    async def _probe(self, environment, base):
        command = 'python3 -c ' + shlex.quote(PROBE_SCRIPT) + ' ' + shlex.quote(base or '')
        try:
            result = await self._exec(environment, command, 15)
            if result.return_code != 0:
                raise RuntimeError(_truncate(result.stderr or result.stdout, 1000))
            data = json.loads(result.stdout)
            if not isinstance(data, dict) or not data.get('fingerprint') or not data.get('base'):
                raise ValueError('Invalid repository probe')
            self._last_probe_error = None
            return data
        except BudgetExpired:
            raise
        except Exception as exc:
            self._last_probe_error = f'{type(exc).__name__}: {_truncate(str(exc), 1000)}'
            return None

    def _review(self, state):
        if state is None:
            return False, ['Repository inspection unavailable: ' + str(self._last_probe_error)]
        hard = [f'Existing test modified: {p}' for p in state['changed'] if _is_test_path(p)]
        issues = list(hard)
        if not state['changed'] and not state['untracked']:
            issues.append('No changes found. Explain if the issue needs no code change.')
        if state['diff_check']:
            issues.append('git diff --check: ' + state['diff_check_output'])
        latest = [r for r in self._recent_checks if r['fingerprint'] == state['fingerprint']]
        if not latest and state['changed']:
            # Code was modified but no check ever ran on this exact state.
            # Hard-block once so the agent verifies before submitting; a failed
            # check later degrades to the soft acknowledged-issue flow.
            message = ('No verification recorded for current repository state. '
                       'Run the relevant test or reproduction using the run_check tool before submitting.')
            hard.append(message)
            issues.append(message)
        elif not latest:
            issues.append('No verification recorded for current repository state. Run a relevant check using run_check.')
        elif latest[-1]['return_code'] != 0:
            issues.append('Latest verification failed or was unavailable. Investigate; distinguish code failure from environment failure.')
        if state['untracked']:
            issues.append('Review untracked files; remove only temporary reproductions, keep required implementation files: '
                          + ', '.join(state['untracked'][:30]))
        return bool(hard), issues

    def _save(self, trajectory):
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        path = self.logs_dir / 'react-bash-trajectory.json'
        tmp = path.with_suffix('.json.tmp')
        trajectory['working_note'] = self._note
        tmp.write_text(json.dumps(trajectory, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(path)

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext):
        self._deadline = self._clock() + self.budget_seconds
        self._note, self._recent_checks, self._review_issue = '', [], None
        self._evidence = []
        self._ctx_start = self._ctx_compact = 0
        self._recent_runs.clear()
        self._loop_breaks = 0
        recoveries = 0
        reviewed = False
        messages = [{'role': 'system', 'content': SYSTEM_PROMPT + (MEMORY_PROMPT if MEMORY_ENABLED else '')},
                    {'role': 'user', 'content': instruction}]
        trajectory = {'agent': self.name(), 'version': self.version(), 'started_at': _utc_now(),
            'messages': messages, 'steps': [], 'checks': [], 'reviews': [],
            'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'cached_tokens': 0}, 'stop_reason': None,
            'loop_breaks': 0}
        try:
            access = self.model_connection
            if not access.base_url or not access.api_key:
                raise ValueError('Model endpoint and API key are required')
            endpoint = access.base_url.rstrip('/') + '/chat/completions'
            state = await self._probe(environment, None)
            base = state['base'] if state else None
            async with httpx.AsyncClient() as client:
                evidence = await bootstrap(self, environment, instruction, trajectory)
                messages[1]['content'] += '\nRead-only repository context (potential leads, not confirmed diagnosis):\n'+evidence
                self._save(trajectory)
                for step in range(1, self.max_steps + 1):
                    self._time_limit(1)
                    response = await self._chat_completion(client, endpoint, access.api_key, messages)
                    usage = response.get('usage') or {}
                    for key in ('prompt_tokens', 'completion_tokens'):
                        trajectory['usage'][key] += int(usage.get(key) or 0)
                    trajectory['usage']['cached_tokens'] += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
                    choices = response.get('choices')
                    raw = choices[0].get('message') if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
                    calls = raw.get('tool_calls') if isinstance(raw, dict) else None
                    record = {'step': step, 'remaining_seconds': self._remaining(), 'finish_reason':choices[0].get('finish_reason') if isinstance(choices,list) and choices else None}
                    if record['finish_reason'] == 'length':
                        trajectory['steps'].append(record)
                        record['format_error']='response_truncated_no_commands_executed'
                        messages.append({'role':'user','content':'Your response hit the output limit. No commands executed. Split the edit into smaller independent changes and send one complete tool call.'})
                        self._save(trajectory)
                        continue
                    trajectory['steps'].append(record)
                    if not isinstance(calls, list) or not calls or any(
                        not isinstance(c, dict) or not isinstance(c.get('id'), str) or not c['id']
                        or not isinstance(c.get('function'), dict)
                        or not isinstance(c['function'].get('name'), str)
                        or not isinstance(c['function'].get('arguments'), str)
                        or c.get('type') != 'function' for c in calls
                    ) or len({c['id'] for c in calls}) != len(calls):
                        record['format_error'] = 'missing_or_invalid_tool_call'
                        record['raw_response'] = response
                        messages.append({'role': 'user', 'content': 'Invalid or missing tool call. Reply concisely with exactly one bash or run_check function call.'})
                        self._save(trajectory)
                        continue
                    assistant = {'role': 'assistant', 'content': raw.get('content'), 'tool_calls': copy.deepcopy(calls)}
                    reasoning = raw.get('reasoning_content') or raw.get('reasoning')
                    if reasoning:
                        assistant['reasoning_content'] = reasoning
                    messages.append(assistant)
                    if len(calls) != 1:
                        for call in calls:
                            messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': 'No commands executed. Send exactly one tool call per turn.'})
                        self._save(trajectory)
                        continue
                    call, stop = calls[0], False
                    fn = call['function']
                    try:
                        args = json.loads(fn['arguments'])
                    except (ValueError, TypeError):
                        args = None
                    if FILE_TOOLS and fn['name'] in {'read_file','edit_file'}:
                        try:
                            command = file_command(fn['name'], args)
                            if MEMORY_ENABLED and isinstance(args,dict) and isinstance(args.get('note'),str):
                                self._note = args['note']
                            args = {'command':command}
                        except (ValueError, TypeError) as exc:
                            record['format_error'] = 'file_tool_arguments'
                            messages.append({'role':'tool','tool_call_id':call['id'],
                                'content':'File tool arguments rejected: '+str(exc)[:1000]+'. Read the schema and retry.'})
                            self._save(trajectory)
                            continue
                    record['action_type'] = fn['name']
                    allowed = {'command', 'check'} | ({'note'} if MEMORY_ENABLED else set())
                    valid = (fn['name'] in ({'bash','run_check','read_file','edit_file'} if FILE_TOOLS else {'bash','run_check'}) and isinstance(args, dict)
                        and isinstance(args.get('command'), str) and args['command'].strip()
                        and set(args) <= allowed and isinstance(args.get('check', False), bool)
                        and ('note' not in args or isinstance(args['note'], str) and len(args['note']) <= 6000))
                    if not valid:
                        output = 'Tool error: expected bash or run_check with non-empty command, optional boolean check, and (memory variant only) note up to 6000 characters.'
                    else:
                        if MEMORY_ENABLED and 'note' in args:
                            self._note = args['note']
                        command = args['command']
                        if fn['name'] == 'run_check':
                            args['check'] = True
                        if command.strip() == SUBMIT_COMMAND:
                            state = await self._probe(environment, base)
                            hard, issues = self._review(state)
                            fingerprint = state['fingerprint'] if state else 'unavailable'
                            issue_key = (fingerprint, tuple(issues))
                            acknowledged = self._review_issue == issue_key
                            trajectory['reviews'].append({'step': step, 'state': state, 'issues': issues, 'hard': hard})
                            if DIRECTION == 'review' and not reviewed and not hard and self._remaining() > 120:
                                reviewed = True
                                messages.append({'role': 'tool', 'tool_call_id': call['id'],
                                    'content': 'Begin one final review of the current patch.'})
                                trajectory['pre_review_messages'] = copy.deepcopy(messages)
                                self._restart_context(messages, state,
                                    'Review your proposed solution with fresh context. Check the issue requirements, '
                                    'boundary conditions, call sites, and compatibility. Inspect the diff and run a focused '
                                    'check. Fix only concrete defects supported by evidence; do not broaden the task. '
                                    'Then submit. This review happens only once.')
                                self._save(trajectory)
                                continue
                            if hard or issues and not acknowledged:
                                self._review_issue = issue_key
                                output = 'Pre-submission review:\n' + '\n'.join(issues)
                                output += '\nFix these issues. If a soft issue is unavoidable, explain why and submit again; existing test modifications must be restored.'
                            else:
                                stop = True
                                trajectory['stop_reason'] = 'submitted_unverified' if issues else 'submitted'
                                output = 'Submission accepted; patch collection is handled by Harbor.'
                        else:
                            before = state
                            current_fp = before['fingerprint'] if before else None
                            # Window-based loop detection: count earlier executions of the
                            # same command against the same repository state (a None
                            # fingerprint matches by command alone). Edits reset the count,
                            # so edit->check cycles stay legitimate while exact repeats and
                            # A/B alternation on an unchanged repository escalate.
                            if current_fp is not None:
                                occurrences = sum(1 for c, fp in self._recent_runs
                                                  if c == command and (fp == current_fp or fp is None))
                            else:
                                occurrences = sum(1 for c, fp in self._recent_runs if c == command)
                            total = occurrences + 1
                            if total >= LOOP_REFUSE:
                                self._loop_breaks += 1
                                record['loop_break'] = total
                                output = (f'Tool refused: this exact command already ran {occurrences} times on the '
                                          f'unchanged repository. Do not repeat it. Update your note, change approach, '
                                          f'or run your relevant test with check=true and submit.')
                                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': output})
                                if DIRECTION == 'escape':
                                    recoveries += 1
                                    trajectory.setdefault('context_recoveries', []).append({
                                        'step': step, 'messages': copy.deepcopy(messages)})
                                    if recoveries >= 3:
                                        trajectory['stop_reason'] = 'stalled_preserve_patch'
                                        self._save(trajectory)
                                        return
                                    self._restart_context(messages, state,
                                        'Repeated commands made no progress. Choose a different concrete hypothesis '
                                        'based on source evidence. Do not repeat the refused command. '
                                        'If a patch exists, verify it and submit.')
                                    self._recent_runs.clear()
                                self._save(trajectory)
                                continue
                            code, timed_out = None, False
                            try:
                                result = await self._exec(environment,
                                    'bash -o pipefail -c ' + shlex.quote(command) if args.get('check') else command)
                                code = result.return_code
                                output = (excerpt if SMART_OBSERVATIONS else _truncate)(f'exit_code: {code}\nstdout:\n{result.stdout or ""}\nstderr:\n{result.stderr or ""}', self.max_tool_output_chars)
                            except BudgetExpired:
                                raise
                            except Exception as exc:
                                timed_out = isinstance(exc, (TimeoutError, httpx.TimeoutException))
                                output = f'Tool execution error: {type(exc).__name__}: {_truncate(str(exc), 2000)}'
                            state = await self._probe(environment, base)
                            if base is None and state:
                                base = state['base']
                            fingerprint = state['fingerprint'] if state else None
                            same = (fingerprint is not None and before is not None and before['fingerprint'] == fingerprint)
                            if not timed_out:
                                self._recent_runs.append((command, current_fp))
                            if total >= LOOP_NUDGE:
                                output += (f'\nSTOP: identical command executed {total} times on an unchanged repository. '
                                           'Record findings in your note, then either change strategy or submit.')
                            elif total >= LOOP_WARN:
                                output += '\nWarning: repeated command with unchanged repository. Use its result or change approach.'
                            if args.get('check'):
                                check = {'step': step, 'command': command, 'return_code': code,
                                         'fingerprint': fingerprint if same else None, 'timed_out': timed_out}
                                trajectory['checks'].append(check)
                                self._recent_checks.append(check)
                                self._recent_checks = self._recent_checks[-20:]
                            record.update(return_code=code, timed_out=timed_out,
                                          repository_state=state, probe_error=self._last_probe_error)
                    messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': output})
                    self._save(trajectory)
                    if stop:
                        return
                trajectory['stop_reason'] = 'max_steps'
        except BudgetExpired:
            trajectory['stop_reason'] = 'time_budget'
        except asyncio.CancelledError:
            trajectory['stop_reason'] = 'cancelled'
            raise
        except Exception as exc:
            trajectory['stop_reason'] = 'error'
            trajectory['error'] = f'{type(exc).__name__}: {exc}'
            raise
        finally:
            trajectory['finished_at'] = _utc_now()
            trajectory['loop_breaks'] = self._loop_breaks
            self._save(trajectory)
            context.n_input_tokens = trajectory['usage']['prompt_tokens']
            context.n_output_tokens = trajectory['usage']['completion_tokens']
            context.n_cache_tokens = trajectory['usage']['cached_tokens']
            context.cost_usd = 0.0
            context.metadata = {'variant': VARIANT, 'steps': len(trajectory['steps']),
                'stop_reason': trajectory['stop_reason'], 'working_note': self._note,
                'verification_attempts': len(trajectory['checks'])}

from .stagnation_adviser import StagnationAgent as ReactBashAgent
if getattr(_settings, 'PARALLEL_ATTEMPTS', False):
    from .parallel import ParallelAgent as ReactBashAgent
