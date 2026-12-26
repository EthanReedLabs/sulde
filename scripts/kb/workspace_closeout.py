"""Recoverable resource observations. The Agent owns all Git/file mutations."""
from __future__ import annotations

import hashlib
import importlib
from itertools import islice
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from file_lock import lock_exclusive_nonblocking, unlock
from guardian_advisory import read_regular_text


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)

SCHEMA = 'sulde-workspace-closeout-v1'
MAX_BYTES = 128 * 1024
IDENTITY = {'source_workspace', 'target_workspace', 'common_dir', 'source_branch',
            'source_head', 'target_branch', 'repo_root'}


def _git(root, *args, missing=False):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE'):
        env.pop(name, None)
    result = subprocess.run(['git', '-C', str(root), *args], env=env,
        capture_output=True, timeout=5)
    if len(result.stdout) > 1024 * 1024:
        raise ValueError('Git observation exceeds byte limit')
    if missing and result.returncode == 1:
        return None
    if result.returncode:
        raise ValueError('Git observation unavailable: ' + os.fsdecode(result.stderr)[:300])
    return os.fsdecode(result.stdout).rstrip('\n')


def _repository(path):
    root = path.expanduser().resolve()
    actual = Path(_git(root, 'rev-parse', '--show-toplevel')).resolve()
    if root != actual:
        raise ValueError('expected an exact worktree root')
    common = Path(_git(root, 'rev-parse', '--git-common-dir'))
    if not common.is_absolute():
        common = root / common
    return {'workspace': str(root), 'common_dir': str(common.resolve()),
            'branch': _git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD', missing=True) or '',
            'head': _git(root, 'rev-parse', 'HEAD')}


def _worktrees(root):
    result, row = [], {}
    for item in _git(root, 'worktree', 'list', '--porcelain', '-z').split('\0'):
        if not item:
            if row:
                result.append(row)
                row = {}
        else:
            key, _, value = item.partition(' ')
            row[key] = value
    if row:
        result.append(row)
    return result


def _files(root):
    raw = _git(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching')
    entries, items = [], iter(raw.split('\0'))
    for item in items:
        if not item:
            continue
        entry = {'status': item[:2], 'path': item[3:]}
        if 'R' in item[:2] or 'C' in item[:2]:
            entry['from'] = next(items)
        entries.append(entry)
    return {'count': len(entries), 'paths': entries[:40], 'omitted': max(0, len(entries) - 40),
            'status_sha256': hashlib.sha256(os.fsencode(raw)).hexdigest()}


def _key(identity):
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _record_location(path, identity):
    if path.is_symlink():
        raise ValueError('resource observation must not be a symlink')
    actual = path.expanduser().resolve()
    for key in ('source_workspace', 'common_dir'):
        excluded = Path(identity[key])
        if actual == excluded or excluded in actual.parents:
            raise ValueError('resource observation must be outside the disposable worktree and Git metadata')
    return actual


def _load(path):
    value = json.loads(read_regular_text(path, limit=MAX_BYTES))
    identity = value['identity']
    if (value.get('schema') != SCHEMA or set(identity) != IDENTITY
            or any(not isinstance(v, str) or not v for v in identity.values())
            or any(not Path(identity[k]).is_absolute() for k in
                   ('source_workspace', 'target_workspace', 'common_dir', 'repo_root'))
            or value.get('status') not in {'pending', 'ready', 'complete'}
            or value.get('authorizing') is not False or value.get('id') != _key(identity)):
        raise ValueError('resource observation identity is invalid')
    return value


def _record(path, identity, *, final=False):
    """Serialize observation/publication, never Git or contract execution."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError('resource observation must not be a symlink')
    fd = os.open(path.with_suffix('.lock'), os.O_RDWR | os.O_CREAT |
                 getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), 0o600)
    temporary = None
    with os.fdopen(fd, 'r+') as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError('resource lock must be regular')
        lock_exclusive_nonblocking(lock)
        try:
            previous = _load(path) if path.exists() else None
            if previous is not None and previous['identity'] != identity:
                raise ValueError('resource observation identity changed')
            if final and previous is None:
                raise ValueError('resource observation disappeared before readback')
            value = observe(identity)
            if final and not value['observed']['source_exists']:
                files = previous['files']
                last_count = files['count'] if files['count'] is not None else files.get('last_observed_count')
                value['files']['last_observed_count'] = last_count
                if last_count != 0:
                    value['remaining'].insert(0, 'verify_file_disposition_from_task_evidence')
                    value['status'] = 'pending'
            raw = json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2).encode() + b'\n'
            if len(raw) > MAX_BYTES:
                raise ValueError('resource observation exceeds byte limit')
            fd, temporary = tempfile.mkstemp(prefix='.observe-', dir=path.parent)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            temporary = None
            return value
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
            unlock(lock)


def observe(identity):
    """Re-read actual resources; recorded success is never a green fallback."""
    source, target = Path(identity['source_workspace']), Path(identity['target_workspace'])
    integration = _repository(target)
    if (integration['common_dir'] != identity['common_dir']
            or integration['branch'] != identity['target_branch']):
        raise ValueError('integration workspace identity changed')
    worktrees = _worktrees(target)
    registered = any(Path(row['worktree']).resolve() == source for row in worktrees)
    exists = os.path.lexists(source)
    branch_head = _git(target, 'rev-parse', '--verify', '--quiet',
                       'refs/heads/' + identity['source_branch'], missing=True)
    merged = _git(target, 'merge-base', '--is-ancestor', identity['source_head'],
                  integration['head'], missing=True) is not None
    files = {'count': None, 'paths': [], 'omitted': None, 'status': 'source_not_observable'}
    remaining = []
    protected = (source == Path(worktrees[0]['worktree']).resolve()
                 or identity['source_branch'] in {'main', 'master', 'dev'}
                 or source == target)
    if protected:
        remaining.append('not_a_disposable_task_workspace')
    if exists:
        current = _repository(source)
        if (current['workspace'] != identity['source_workspace']
                or current['common_dir'] != identity['common_dir'] or current['head'] != identity['source_head']
                or current['branch'] != identity['source_branch']):
            remaining.append('source_identity_changed')
        files = _files(source)
        if files['count']:
            remaining.append('classify_commit_or_preserve_files')
        if _git(source, 'rev-parse', 'HEAD') != current['head']:
            raise ValueError('source changed while observing')
    if branch_head is not None and branch_head != identity['source_head']:
        remaining.append('source_branch_changed')
    elsewhere = [row['worktree'] for row in worktrees
                 if row.get('branch') == 'refs/heads/' + identity['source_branch']
                 and Path(row['worktree']).resolve() != source]
    if elsewhere:
        remaining.append('source_branch_registered_elsewhere')
    if not merged:
        remaining.append('integrate_original_task_head')
    if exists or registered:
        remaining.append('remove_worktree')
    if branch_head is not None:
        remaining.append('remove_branch')
    status = ('complete' if not remaining else 'ready'
              if exists and registered and remaining == ['remove_worktree', 'remove_branch'] else 'pending')
    if _git(target, 'rev-parse', 'HEAD') != integration['head']:
        raise ValueError('integration changed while observing')
    return {'schema': SCHEMA, 'id': _key(identity), 'identity': identity, 'status': status,
        'remaining': remaining, 'files': files,
        'observed': {'source_exists': exists, 'worktree_registered': registered,
            'branch_head': branch_head, 'branch_registered_elsewhere': elsewhere,
            'original_head_integrated': merged, 'target_head': integration['head']},
        'observed_at': datetime.now(timezone.utc).isoformat(), 'authorizing': False,
        'git_mutation_performed': False, 'business_completion': 'not_assessed'}


def prepare(source, target, home):
    task, integration = _repository(source), _repository(target)
    if task['common_dir'] != integration['common_dir']:
        raise ValueError('source and integration are different repositories')
    identity = {'source_workspace': task['workspace'], 'target_workspace': integration['workspace'],
        'common_dir': task['common_dir'], 'source_branch': task['branch'],
        'source_head': task['head'], 'target_branch': integration['branch'],
        'repo_root': str(Path(_worktrees(Path(integration['workspace']))[0]['worktree']).resolve())}
    if not task['branch'] or not integration['branch']:
        raise ValueError('detached worktrees need an explicit Agent disposition')
    path = _record_location(home / 'workspace-cleanup' / (_key(identity) + '.json'), identity)
    value = _record(path, identity)
    return {**value, 'record_path': str(path)}


def finalize(path):
    previous = _load(path)
    path = _record_location(path, previous['identity'])
    value = _record(path, previous['identity'], final=True)
    return {**value, 'record_path': str(path)}


def cli(args, home):
    try:
        if args.action == 'release-completed-workspace':
            source = args.workspace
            if source is None and args.contract:
                # A legacy path is only a location hint; no contract policy is loaded.
                source = Path(json.loads(read_regular_text(args.contract))['workspace_root'])
            result = prepare(source or Path.cwd(), args.target_workspace, home)
        else:
            path = args.record or args.contract
            if path is None:
                raise ValueError('use the resource record_path from release, not a session mapping')
            result = finalize(path.expanduser())
    except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.SubprocessError) as error:
        result = {'schema': SCHEMA, 'status': 'unavailable', 'diagnostic': str(error)[:500],
            'authorizing': False, 'git_mutation_performed': False, 'task_continues': True}
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


def pending_hint(payload, home=None):
    """Known same-repository observations only; no Git, new record, or task binding."""
    if home is None:
        home = _load_sibling("sulde_paths").kb_home()
    folder = home / 'workspace-cleanup'
    if not folder.is_dir() or folder.is_symlink() or not payload.get('cwd'):
        return ''
    cwd, pending, deadline = Path(payload['cwd']).resolve(), [], time.monotonic() + 0.02
    for path in islice(folder.glob('*.json'), 64):
        if len(pending) >= 3 or time.monotonic() >= deadline:
            break
        try:
            value = _load(path)
            identity = value['identity']
            roots = (Path(identity['source_workspace']), Path(identity['target_workspace']),
                     Path(identity['repo_root']))
            # A sibling worktree may live below the main root. Directory
            # ancestry is not task identity; only exact known roots get hints.
            if value['status'] != 'complete' and cwd in roots:
                pending.append(value['id'][:12])
        except (OSError, ValueError, TypeError, KeyError):
            continue
    if not pending:
        return ''
    return ('[Sulde 资源收尾提示；仅记录] 当前仓库有资源观察待回读：' + ', '.join(pending) +
        '。从原任务/报告取得 record_path，核对文件处置、合入和 Git 清理的实际结果；'
        '观察不代表许可或业务完成，不接管其他任务，不要求会话映射或解锁；任务按用户指令处理。')
