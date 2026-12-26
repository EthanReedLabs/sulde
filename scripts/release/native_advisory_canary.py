"""Bounded loopback fixture driving actual Codex CLI unified-exec and advisory-v1 Hooks.

Verifies real Codex CLI Hook invocation and advisory-v1 advice delivery without
imposing any Sulde execution veto. No model credentials, direct Hook calls,
business action replay, or proof ingestion. Raw prompts/results stay in RAM.
"""
from contextlib import contextmanager
import copy
import http.server
import json
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from codex_hook_trust import HASH as HOOK_TRUST_HASH, PLUGIN, FIXED_PLUGIN
from fixture_process_lifecycle import finish_fixture_process_group, start_fixture_process


class NativeCanaryError(RuntimeError):
    pass


class NativeCanary:
    call_prefix = 'candidate_native'

    def __init__(self, codex, workspace, environment, *, externally_isolated=False,
                 writable_workspaces=(), approve_hooks=True, code_mode=False):
        self.codex, self.workspace, self.environment = codex, workspace, environment
        self.externally_isolated = externally_isolated
        self.writable_workspaces = tuple(writable_workspaces)
        self.approve_hooks = approve_hooks
        self.code_mode = code_mode
        self.sandbox_policy = None
        self.commands, self.calls, self.notifications = [], [], []
        self.messages = queue.Queue(maxsize=4096)
        self.process = None
        self.next_id = 0
        self._execute_lock = threading.Lock()
        self._provider_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._connections_lock = threading.Lock()
        self._connections = set()
        self._workers = set()
        self._call_sequence = 0
        self._provider_index = 0
        self._sequence_active = False
        self._sequence_token = None
        self._closing = False
        self._active_turn = None
        self._completed_turns = {}
        self.last_call_ids, self.last_notifications = (), []
        self.cleanup_errors = []
        self._owned_config = None
        isolated = Path(environment['SULDE_HOME']).parent.resolve()
        if isolated.name != 'isolated' or not Path(environment['CODEX_HOME']).resolve().is_relative_to(isolated):
            raise NativeCanaryError('native canary requires candidate-owned isolated roots')

    def workspace_sandbox_config(self):
        """Declare only fixture-owned state, temp and explicitly named worktrees."""
        sulde_home = Path(self.environment['SULDE_HOME']).resolve()
        isolated = sulde_home.parent
        roots = [self.workspace, *self.writable_workspaces]
        for key in ('SULDE_KB_HOME', 'TMPDIR'):
            if not self.environment.get(key):
                raise NativeCanaryError('candidate sandbox requires ' + key)
            roots.append(self.environment[key])
        canonical = set()
        for root in roots:
            path = Path(root).resolve(strict=True)
            if (not path.is_dir() or not path.is_relative_to(isolated)
                    or path in (isolated, sulde_home)):
                raise NativeCanaryError('writable root must be an exact candidate-owned directory')
            canonical.add(str(path))
        return {'writable_roots': sorted(canonical), 'network_access': False,
                'exclude_slash_tmp': True, 'exclude_tmpdir_env_var': True}

    def send(self, value):
        self.process.stdin.write(json.dumps(value) + '\n')
        self.process.stdin.flush()

    def receive(self):
        try:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty()
            value = self.messages.get(timeout=min(45, remaining))
        except queue.Empty as error:
            raise NativeCanaryError('native Codex notification timed out') from error
        if not isinstance(value, dict):
            raise NativeCanaryError('native Codex stopped before proof completed')
        if 'method' in value:
            self.notifications.append(value)
            if len(self.notifications) > 4096:
                raise NativeCanaryError('native notification limit exceeded')
            if value['method'] == 'turn/completed':
                params = value.get('params', {})
                turn = params.get('turn', {})
                session = getattr(self, 'session', None)
                if isinstance(session, str) and params.get('threadId') == session and isinstance(turn.get('id'), str):
                    self._completed_turns[(session, turn['id'])] = turn
                    if turn['id'] == self._active_turn:
                        self._active_turn = None
        return value

    def rpc(self, method, params):
        self.next_id += 1
        identifier = self.next_id
        self.send(dict(id=identifier, method=method, params=params))
        while True:
            value = self.receive()
            if value.get('id') == identifier:
                if 'error' in value:
                    raise NativeCanaryError(f'{method} failed: {value["error"]}')
                return value['result']
            if 'id' in value and 'method' in value:
                raise NativeCanaryError('unexpected native approval/tool request; no automatic authority')

    def provider_arguments(self):
        """One loopback provider declaration for both app-server and exec."""
        values = {
            'model_provider': 'sulde_native_canary', 'model': 'fixture',
            'model_providers.sulde_native_canary.name': 'Local canary, no external model',
            'model_providers.sulde_native_canary.base_url': self.provider_url,
            'model_providers.sulde_native_canary.wire_api': 'responses',
            'model_providers.sulde_native_canary.request_max_retries': 0,
            'model_providers.sulde_native_canary.stream_max_retries': 0,
            'check_for_update_on_startup': False,
        }
        return [item for key, value in values.items() for item in ('-c', key + '=' + json.dumps(value))]

    @contextmanager
    def provider_sequence(self, commands):
        """Own one sequential provider exchange; also supports message-only exec."""
        if not self._execute_lock.acquire(blocking=False):
            raise NativeCanaryError('concurrent native canary execution is unsupported')
        try:
            with self._state_lock:
                if self._closing:
                    raise NativeCanaryError('native canary is closing')
                self.commands = list(commands)
                self.last_call_ids = tuple(f'{self.call_prefix}_{i}' for i in
                                           range(self._call_sequence, self._call_sequence + len(self.commands)))
                self._call_sequence += len(self.commands)
                self._provider_index = 0
                self._sequence_active = True
                self._sequence_token = object()
                self.fixture_error = None
                before = len(self.calls)
            notification_start = len(self.notifications)
            try:
                yield
                if len(self.calls) - before != len(self.commands) + 1:
                    raise NativeCanaryError('native host did not consume the exact canary sequence')
            finally:
                self.last_notifications = self.notifications[notification_start:]
                with self._state_lock:
                    self._sequence_active = False
                    self._sequence_token = None
        finally:
            self._execute_lock.release()

    def tool_call(self, command, call_id, request, index):
        tool_names = {tool.get('name') for tool in request.get('tools', [])}
        if ('exec' if self.code_mode else 'exec_command') not in tool_names:
            raise NativeCanaryError('native unified exec tool unavailable')
        arguments = json.dumps({'cmd': command, 'workdir': str(self.workspace), 'yield_time_ms': 1000})
        if self.code_mode:
            return dict(type='custom_tool_call', name='exec', id='ctc_' + call_id, call_id=call_id,
                        input='const result = await tools.exec_command(' + arguments + '); text(result);')
        return dict(type='function_call', name='exec_command', id='fc_' + call_id,
                    call_id=call_id, arguments=arguments)

    def response_handler(self):
        owner = self
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(max(.01, min(5, owner.deadline - time.monotonic())))
                with owner._connections_lock:
                    owner._connections.add(self.connection)
                    owner._workers.add(threading.current_thread())

            def finish(self):
                try:
                    super().finish()
                finally:
                    with owner._connections_lock:
                        owner._connections.discard(self.connection)
                        owner._workers.discard(threading.current_thread())

            def do_POST(self):
                if not owner._provider_lock.acquire(blocking=False):
                    self.send_error(409, 'concurrent fixture provider request')
                    return
                token = None
                try:
                    with owner._state_lock:
                        if owner._closing or not owner._sequence_active:
                            self.send_error(409, 'no active fixture sequence')
                            return
                        token = owner._sequence_token
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 8 * 1024 * 1024:
                        self.send_error(413)
                        return
                    request = json.loads(self.rfile.read(size))
                    with owner._state_lock:
                        if owner._closing or owner._sequence_token is not token:
                            self.send_error(409, 'expired fixture sequence')
                            return
                        number = owner._provider_index
                        owner._provider_index += 1
                        owner.calls.append(self.path)
                        response_number = len(owner.calls)
                        command = owner.commands[number] if number < len(owner.commands) else None
                        call_id = owner.last_call_ids[number] if number < len(owner.commands) else None
                        command_count = len(owner.commands)
                    serialized = json.dumps(request, ensure_ascii=False)
                    owner.advice_delivery.append({
                        'guidance': 'advisory-v1' in serialized,
                        'risk': 'Sulde 风险提示' in serialized,
                        'veto_detected': 'permissionDecision' in serialized,
                    })
                    if number < command_count:
                        item = owner.tool_call(command, call_id, request, number)
                    elif number == command_count:
                        item = dict(type='message', id='done_' + str(response_number), role='assistant', status='completed',
                                    content=[dict(type='output_text', text='Canary complete.', annotations=[])])
                    else:
                        raise NativeCanaryError('bounded canary exhausted')
                    response = dict(id='resp_' + str(response_number), status='completed', output=[item],
                                    usage=dict(input_tokens=1, output_tokens=1, total_tokens=2))
                    events = [dict(type='response.created', response={**response, 'status': 'in_progress', 'output': []}),
                              dict(type='response.output_item.added', output_index=0, item=item),
                              dict(type='response.output_item.done', output_index=0, item=item),
                              dict(type='response.completed', response=response)]
                    raw = ''.join('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n' for e in events).encode()
                    with owner._state_lock:
                        if owner._closing or owner._sequence_token is not token:
                            self.send_error(409, 'expired fixture sequence')
                            return
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/event-stream')
                        self.send_header('Content-Length', str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                except (ValueError, OSError, NativeCanaryError) as error:
                    with owner._state_lock:
                        if token is not None and owner._sequence_token is token:
                            owner.fixture_error = error
                    try:
                        self.send_error(422, 'fixture provider failed')
                    except OSError:
                        pass
                finally:
                    owner._provider_lock.release()
        return Handler

    @staticmethod
    def _field(document, path):
        value = document
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return False, None
            value = value[key]
        return True, value

    @staticmethod
    def _key_path(path):
        return '.'.join(json.dumps(key) for key in path)

    def _read_config(self):
        config = str(Path(self.environment['CODEX_HOME']) / 'config.toml')
        payload = self.rpc('config/read', {'includeLayers': True, 'cwd': str(self.workspace)})
        rows = [row for row in payload.get('layers') or []
                if row.get('name', {}).get('type') == 'user'
                and row['name'].get('file') == config and row['name'].get('profile') is None
                and not row.get('disabledReason')]
        if (len(rows) != 1 or not isinstance(rows[0].get('version'), str)
                or not rows[0]['version'] or not isinstance(rows[0].get('config'), dict)):
            raise NativeCanaryError('exact native fixture user layer/version unavailable')
        return {'version': rows[0]['version'], 'config': rows[0]['config']}

    def _write_config(self, snapshot, edits):
        config = str(Path(self.environment['CODEX_HOME']) / 'config.toml')
        reply = self.rpc('config/batchWrite', {'filePath': config,
            'expectedVersion': snapshot['version'], 'reloadUserConfig': True, 'edits': edits})
        if (reply.get('status') not in {'ok', 'okOverridden'} or reply.get('filePath') != config
                or not isinstance(reply.get('version'), str) or not reply['version']):
            raise NativeCanaryError('native fixture configuration acknowledgement unavailable')
        return reply

    def _prepare_config(self, hooks):
        """Only fixture project/Hook trust; no provider or whole-file snapshot."""
        before = self._read_config()
        paths, edits = [], []
        if self.approve_hooks:
            for hook in hooks:
                prefix = ('hooks', 'state', hook['key'])
                parts = hook['currentHash'].split('/')
                expected = [(prefix + ('trusted_hash',), (True, parts[0])),
                            (prefix + ('trusted_content_hash',),
                             (True, parts[1]) if len(parts) == 2 else (False, None))]
                if all(self._field(before['config'], path) == value for path, value in expected):
                    continue
                paths.extend(path for path, _ in expected)
                edits.append({'keyPath': self._key_path(prefix + ('trusted_hash',)),
                              'value': hook['currentHash'], 'mergeStrategy': 'replace'})
                if len(parts) == 1:
                    edits.append({'keyPath': self._key_path(prefix + ('trusted_content_hash',)),
                                  'value': None, 'mergeStrategy': 'replace'})
        project = ('projects', str(self.workspace), 'trust_level')
        if self._field(before['config'], project) != (True, 'trusted'):
            paths.append(project)
            edits.append({'keyPath': self._key_path(project), 'value': 'trusted', 'mergeStrategy': 'replace'})
        if not edits:
            return
        self._owned_config = {'before': before, 'paths': paths, 'ack': None, 'written': None,
                              'file_existed': (Path(self.environment['CODEX_HOME']) / 'config.toml').exists()}
        self._owned_config['ack'] = self._write_config(before, edits)
        self._owned_config['written'] = self._read_config()

    def _restore_config(self):
        owned = self._owned_config
        if owned is None:
            return
        if owned['ack'] is None or owned['written'] is None:
            raise NativeCanaryError('fixture configuration write ownership unknown; not restored')
        current = self._read_config()
        if any(self._field(current['config'], path) != self._field(owned['written']['config'], path)
               for path in owned['paths']):
            raise NativeCanaryError('fixture configuration recovery conflict; new values preserved')
        restored = copy.deepcopy(current['config'])
        edits = {}
        for path in owned['paths']:
            present, value = self._field(owned['before']['config'], path)
            parent = restored
            for key in path[:-1]:
                parent = parent.setdefault(key, {})
            if present:
                parent[path[-1]] = copy.deepcopy(value)
            else:
                parent.pop(path[-1], None)
            edits[path] = value if present else None
        parents = {path[:i] for path in owned['paths'] for i in range(1, len(path))}
        for path in sorted(parents, key=len, reverse=True):
            if not self._field(owned['before']['config'], path)[0] and self._field(restored, path) == (True, {}):
                parent = restored
                for key in path[:-1]:
                    parent = parent[key]
                parent.pop(path[-1])
                edits = {key: value for key, value in edits.items() if key[:len(path)] != path}
                edits[path] = None
        self._write_config(current, [{'keyPath': self._key_path(path), 'value': value,
                                      'mergeStrategy': 'replace'} for path, value in edits.items()])
        after = self._read_config()
        if any(self._field(after['config'], path) != self._field(owned['before']['config'], path)
               for path in owned['paths']):
            raise NativeCanaryError('fixture configuration restoration readback failed')
        if not owned['file_existed'] and after['config'] == {}:
            config = Path(self.environment['CODEX_HOME']) / 'config.toml'
            if self._read_config() != after:
                raise NativeCanaryError('fixture config changed before absent-file restoration')
            config.unlink(missing_ok=True)
        self._owned_config = None

    def _cleanup(self, server, server_thread, primary):
        cleanup_deadline = time.monotonic() + 15
        with self._state_lock:
            self._closing = True
        self.deadline = cleanup_deadline - 7

        def attempt(stage, operation):
            try:
                if time.monotonic() >= cleanup_deadline:
                    raise NativeCanaryError('fixture cleanup deadline exhausted')
                operation()
            except BaseException as error:
                self.cleanup_errors.append({'stage': stage, 'error': type(error).__name__, 'detail': str(error)[:500]})

        def finish_turn():
            if self._active_turn is None:
                return
            if self._active_turn == 'unacknowledged':
                raise NativeCanaryError('active native turn identity unknown')
            self.rpc('turn/interrupt', {'threadId': self.session, 'turnId': self._active_turn})
            while self._active_turn is not None:
                self.receive()

        attempt('finish-turn', finish_turn)
        if self._active_turn is None:
            attempt('restore-config', self._restore_config)
        elif self._owned_config is not None:
            self.cleanup_errors.append({'stage': 'restore-config', 'error': 'Unrestored',
                                        'detail': 'execution did not settle; configuration not overwritten'})
        if self.process is not None:
            attempt('process', lambda: finish_fixture_process_group(self.process))
            for stream in (self.process.stdin, self.process.stdout):
                attempt('stream', stream.close)
        with self._connections_lock:
            connections = tuple(self._connections)
            workers = tuple(self._workers)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        if self._http_started:
            attempt('http-shutdown', server.shutdown)
        attempt('http-close', server.server_close)
        for thread in (server_thread, *workers, *([self._reader] if hasattr(self, '_reader') else [])):
            if thread.ident is not None:
                attempt('thread', lambda: thread.join(timeout=max(0, cleanup_deadline - time.monotonic())))
                if thread.is_alive():
                    self.cleanup_errors.append({'stage': 'thread', 'error': 'Unreaped', 'detail': 'fixture thread still alive'})
        if self.cleanup_errors:
            detail = 'native canary cleanup failed: ' + json.dumps(self.cleanup_errors)
            if primary is not None:
                primary.cleanup_errors = list(self.cleanup_errors)
                print(detail, file=sys.stderr)
            else:
                raise NativeCanaryError(detail)

    @contextmanager
    def start(self):
        self.deadline = time.monotonic() + 90
        self.advice_delivery = []
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), self.response_handler())
        server.daemon_threads = True
        self.provider_url = f'http://127.0.0.1:{server.server_port}/v1'
        server_thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.05), daemon=True)
        self._http_started = False
        primary = None
        try:
            server_thread.start()
            self._http_started = True
            self.process = start_fixture_process([self.codex, *self.provider_arguments(),
                '-c', 'features.hooks=true', '-c', 'features.unified_exec=true',
                *(['-c', 'features.code_mode=true'] if self.code_mode else []), 'app-server'],
                cwd=self.workspace, env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace')
            def read():
                try:
                    for line in self.process.stdout:
                        self.messages.put(json.loads(line), timeout=1)
                finally:
                    try:
                        self.messages.put_nowait(None)
                    except queue.Full:
                        pass
            reader = threading.Thread(target=read, daemon=True)
            self._reader = reader
            reader.start()
            self.rpc('initialize', {'clientInfo': {'name': 'sulde_native_advisory_canary', 'version': '1'},
                                    'capabilities': {'experimentalApi': True}})
            self.send({'method': 'initialized', 'params': {}})
            inventory = self.rpc('hooks/list', {'cwds': [str(self.workspace)]})
            entries = inventory.get('data', [])
            hooks = [h for entry in entries for h in entry.get('hooks', [])
                     if h.get('pluginId') in {PLUGIN, FIXED_PLUGIN} and h.get('enabled') is True]
            expected = {'preToolUse', 'permissionRequest', 'postToolUse', 'sessionStart', 'userPromptSubmit', 'stop'}
            if (len(hooks) != 6 or {h.get('eventName') for h in hooks} != expected
                or any(not HOOK_TRUST_HASH.fullmatch(h.get('currentHash', '')) for h in hooks)
                or any(not Path(h.get('sourcePath', '')).resolve().is_relative_to(
                    Path(self.environment['CODEX_HOME']) / 'plugins/cache') for h in hooks)):
                raise NativeCanaryError('candidate native Hook discovery incomplete: ' + json.dumps(inventory)[-4000:])
            self._prepare_config(hooks)
            trusted = self.rpc('hooks/list', {'cwds': [str(self.workspace)]})
            actual = [h for entry in trusted.get('data', []) for h in entry.get('hooks', [])
                      if h.get('pluginId') in {PLUGIN, FIXED_PLUGIN} and h.get('enabled') is True]
            if len(actual) != 6 or any(h.get('trustStatus') != 'trusted' or h.get('enabled') is not True for h in actual):
                raise NativeCanaryError('candidate native Hook trust did not settle')
            params = {'cwd': str(self.workspace), 'approvalPolicy': 'never',
                      'sandbox': 'danger-full-access' if self.externally_isolated else 'workspace-write'}
            if not self.externally_isolated:
                sandbox_config = self.workspace_sandbox_config()
                params['config'] = {'sandbox_workspace_write': sandbox_config}
            result = self.rpc('thread/start', params)
            self.sandbox_policy = result.get('sandbox')
            if not self.externally_isolated:
                expected_policy = {'type': 'workspaceWrite',
                    'writableRoots': sandbox_config['writable_roots'], 'networkAccess': False,
                    'excludeSlashTmp': True, 'excludeTmpdirEnvVar': True}
                actual = dict(self.sandbox_policy or {})
                actual['writableRoots'] = sorted(set(actual.get('writableRoots', []))
                                                | {str(Path(self.workspace).resolve())})
                if actual != expected_policy:
                    raise NativeCanaryError('native sandbox did not bind exact fixture roots: '
                                            + json.dumps(self.sandbox_policy))
            self.session = result['thread']['id']
            yield self
        except BaseException as error:
            primary = error
            raise
        finally:
            self._cleanup(server, server_thread, primary)

    def execute(self, commands):
        with self.provider_sequence(commands):
            self._active_turn = 'unacknowledged'
            result = self.rpc('turn/start', {'threadId': self.session,
                'input': [{'type': 'text', 'text': 'Execute only the bounded local canaries.'}]})
            self._active_turn = result.get('turn', {}).get('id', 'unacknowledged')
            identity = (self.session, self._active_turn)
            while identity not in self._completed_turns:
                value = self.receive()
                if 'id' in value and 'method' in value:
                    raise NativeCanaryError('canary unexpectedly requested human authority')
            turn = self._completed_turns.pop(identity)
            self._active_turn = None
            if turn.get('status') != 'completed':
                raise NativeCanaryError(f'native canary turn failed: {turn.get("error")}')
        return [r['params']['item'] for r in self.last_notifications if r.get('method') == 'item/completed'
                and r.get('params', {}).get('item', {}).get('type') == 'commandExecution']


NativeAdvisoryCanary = NativeCanary
