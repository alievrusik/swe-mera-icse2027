"""Git snapshot helper shared with the multi-attempt variant (init/save/restore/apply)."""
SCRIPT = r'''
import hashlib, json, os, pathlib, subprocess, sys, tarfile
S = pathlib.Path(sys.argv[1]); op = sys.argv[2]; S.mkdir(parents=True, exist_ok=True)
def git(*a, check=True):
    return subprocess.run(['git', *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check).stdout
def others():
    return {p for p in git('ls-files', '--others', '--exclude-standard', '-z').decode('utf-8', 'surrogateescape').split('\0') if p}
meta_path = S / 'meta.json'
if op == 'init':
    snap = git('stash', 'create').decode().strip() or git('rev-parse', 'HEAD').decode().strip()
    meta_path.write_text(json.dumps(dict(snap=snap, pre=sorted(others()))))
    print(json.dumps(dict(snap=snap))); sys.exit(0)
meta = json.loads(meta_path.read_text()); snap = meta['snap']; pre = set(meta['pre'])
def new_files():
    added = {p for p in git('diff', '--name-only', '--diff-filter=A', '-z', snap, '--').decode('utf-8', 'surrogateescape').split('\0') if p}
    return sorted(p for p in (others() | added) - pre if os.path.lexists(p))
def restore():
    for p in new_files():
        try: os.remove(p)
        except OSError: pass
    git('reset', '-q', check=False)
    git('checkout', '-q', snap, '--', '.')
    git('reset', '-q', check=False)
def state():
    diff = git('diff', '--binary', snap, '--'); files = new_files(); h = hashlib.sha256(diff)
    for p in files:
        h.update(p.encode('utf-8', 'surrogateescape') + b'\0')
        if os.path.isfile(p) and not os.path.islink(p): h.update(pathlib.Path(p).read_bytes())
    return diff, files, h.hexdigest()
if op == 'save':
    k = sys.argv[3]; git('reset', '-q', check=False); diff, files, fp = state()
    tracked = [p for p in git('diff', '--name-only', snap, '--').decode('utf-8', 'surrogateescape').split('\n') if p and p not in files]
    plain = git('diff', snap, '--', *tracked) if tracked else b''
    (S / (k + '.diff')).write_bytes(git('diff', '--binary', snap, '--', *tracked) if tracked else b'')
    with tarfile.open(S / (k + '.tar'), 'w') as tar:
        for p in files: tar.add(p)
    info = dict(fingerprint=fp, tracked=tracked, new=files, empty=not tracked and not files)
    (S / (k + '.json')).write_text(json.dumps(info))
    print(json.dumps(dict(info, diff=plain.decode('utf-8', 'replace')[:60000])))
elif op == 'restore':
    restore(); print(json.dumps(dict(fingerprint=state()[2])))
elif op == 'apply':
    k = sys.argv[3]; restore()
    d = S / (k + '.diff')
    if d.stat().st_size:
        subprocess.run(['git', 'apply', '--binary', '--whitespace=nowarn', str(d)], check=True)
    with tarfile.open(S / (k + '.tar')) as tar: tar.extractall('.')
    fp = state()[2]
    for aux in sys.argv[4:]:
        with tarfile.open(S / (aux + '.tar')) as tar:
            for m in tar.getmembers():
                if not os.path.lexists(m.name): tar.extract(m, '.')
    print(json.dumps(dict(fingerprint=fp, expected=json.loads((S / (k + '.json')).read_text())['fingerprint'])))
'''
