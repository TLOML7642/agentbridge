"""Synchronous fixed Mac interface. Failed/unknown calls are never spooled or retried."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socketserver
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager

from agent_runtime import AgentError


TRASH_TOOLS = frozenset(('computer_trash_file', 'computer_trash_files'))
NOTICE_TOOLS = TRASH_TOOLS | {'computer_run_project', 'computer_open_project', 'computer_resize_image', 'computer_edit_image'}


def _quoted_literal(value):
    return '(?:' + '|'.join(re.escape(part) for part in (value, '`' + value + '`', '「' + value + '」')) + ')'


def _only_computer_request(text, tool, arguments):
    """Match the concrete request, not a model's claim that its reply is redundant."""
    if tool in TRASH_TOOLS:
        return _only_trash_request(text, tool, arguments)
    if not isinstance(text, str) or len(text) > 2048 or not isinstance(arguments, dict):
        return False
    fields = {'computer_run_project': ('project', 'configuration'), 'computer_open_project': ('project',),
              'computer_resize_image': ('source', 'destination', 'max_pixels'),
              'computer_edit_image': ('source', 'destination', 'operation', 'value')}.get(tool, ())
    values = [arguments.get(key) for key in fields]
    if not fields or any(not isinstance(v, str) or not v or len(v) > 1024 or not v.isprintable() or v != v.strip()
                         for v in values):
        return False
    if tool in ('computer_run_project', 'computer_open_project'):
        subject = _quoted_literal(arguments['project']) + r'[ ]*(?:项目)?'
        location = r'(?:Mac[ ]*上(?:的)?[ ]*|电脑上(?:的)?[ ]*)?'
        if tool == 'computer_run_project':
            action = (r'运行[ ]*' + location + subject + r'[ ]*的?[ ]*PyCharm[ ]*(?:运行)?配置[ ]*'
                      + _quoted_literal(arguments['configuration']))
        else:
            action = r'打开[ ]*' + location + r'(?:PyCharm[ ]*)?' + subject
    else:
        def path(value):
            suffix = value.removeprefix('~/')
            return '(?:' + '|'.join(_quoted_literal(p) for p in ((suffix,) if suffix.startswith('/') else (suffix, '~/' + suffix))) + ')'

        operation, amount = (('resize', arguments['max_pixels']) if tool == 'computer_resize_image'
                             else (arguments['operation'], arguments['value']))
        amount = re.escape(amount)
        transform = {'rotate': r'(?:顺时针)?旋转[ ]*' + amount + r'[ ]*(?:度|°)',
                     'crop': r'居中裁剪(?:为|到)[ ]*' + amount,
                     'resize': r'(?:缩小|缩放)到[ ]*(?:最长边[ ]*)?' + amount + r'[ ]*像素'}.get(operation)
        if transform is None:
            return False
        action = (r'(?:把|将)[ ]*(?:图片[ ]*)?' + path(arguments['source']) + r'[ ]*' + transform
                  + r'[ ]*[，,]?[ ]*(?:另存为|另存到)[ ]*' + path(arguments['destination']))
    return re.fullmatch(r'(?:请[ ]*)?(?:帮我[ ]*)?' + action + r'[。！!.]?', text.strip()) is not None


def _only_trash_request(text, tool, arguments):
    """Recognize only exact, standalone requests. Ambiguity keeps the DS reply."""
    if not isinstance(text, str) or len(text) > 2048 or not isinstance(arguments, dict):
        return False
    try:
        paths = [arguments['path']] if tool == 'computer_trash_file' else json.loads(arguments['paths'])
    except (KeyError, ValueError, TypeError):
        return False
    if (not isinstance(paths, list) or not 1 <= len(paths) <= 20
            or any(not isinstance(p, str) or not p or not p.isprintable() or p != p.strip() for p in paths)):
        return False

    def literal(values):
        return '(?:' + '|'.join(re.escape(value) for value in values) + ')'

    paths = [p.removeprefix('~/') for p in paths]
    target = []
    for index, path in enumerate(paths):
        full = {path} if path.startswith('/') else {path, '~/' + path}
        forms = [literal(sorted({value for p in full for value in (p, '`' + p + '`')}))]
        parent, sep, leaf = path.rpartition('/')
        if index and sep and leaf and parent == paths[0].rpartition('/')[0]:
            forms.append('同目录(?:里|下)?的?[ ]*' + literal([leaf, '`' + leaf + '`']))
        target.append('(?:' + '|'.join(forms) + ')')
    return re.fullmatch(r'(?:请[ ]*)?(?:帮我[ ]*)?(?:把|将)[ ]*(?:电脑(?:上|里)?(?:的)?[ ]*)?'
                        + r'[ ]*(?:、|和|以及|与)[ ]*'.join(target)
                        + r'[ ]*(?:一起[ ]*)?(?:移入|移到|放进)废纸篓[。！!.]?', text.strip()) is not None


def _computer_intent(text, tool, arguments):
    """Require the current user to name the action and target before admission."""
    if _only_computer_request(text, tool, arguments):
        return True
    if tool != 'computer_run_project' or not isinstance(text, str) or len(text) > 2048 or not isinstance(arguments, dict):
        return False
    names = [arguments.get(key) for key in ('project', 'configuration')]
    if any(not isinstance(v, str) or not v or len(v) > 1024 or not v.isprintable() or v != v.strip() for v in names):
        return False
    project, config = map(_quoted_literal, names)
    target = project + r'[ ]*(?:项目)?[ ]*的[ ]*' + config + r'[ ]*(?:运行)?配置'
    verb = r'(?:运行|启动|跑|试跑)(?:一下|一遍|一次)?'
    ide = r'(?i:PyCharm)'
    action = (r'(?:用[ ]*' + ide + r'[ ]*' + verb + '[ ]*' + target
              + '|' + verb + '[ ]*' + target
              + r'|(?:把|将)[ ]*' + target + r'[ ]*(?:在[ ]*' + ide + r'[ ]*(?:里|中)?[ ]*)?' + verb + ')')
    return re.fullmatch(r'(?:请(?:你)?|麻烦(?:你)?)?[ ]*(?:帮我[ ]*)?' + action
                        + r'(?:[ ]*吧)?[。！!.]?', text.strip()) is not None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Executor:
    def __init__(self, root, url, secret, projects, enabled_projects=(), computer_enabled=False):
        parsed = urllib.parse.urlparse(url)
        if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port
                or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/')):
            raise ValueError('executor must use the existing fixed loopback interface')
        self.url, self.secret, self.projects = url.rstrip('/') + '/executor', secret, projects
        self.enabled_projects = frozenset(enabled_projects)
        if type(computer_enabled) is not bool:
            raise ValueError('computer enabled must be explicit boolean')
        self.computer_enabled = computer_enabled
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / 'executor-calls.db'
        self.lock, self.capabilities = threading.RLock(), {}
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY,digest TEXT,state TEXT,response TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS chat_submissions('
                       'message TEXT,sender TEXT,channel TEXT,call_id TEXT UNIQUE,tool TEXT,'
                       'PRIMARY KEY(message,sender,channel,call_id))')
        self.path.chmod(0o600)
        self.socket_path = str(self.root / ('exec-' + secrets.token_hex(4) + '.sock'))
        owner = self

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True
            block_on_close = False

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(6)
                try:
                    raw = self.rfile.readline(32769)
                    if len(raw) > 32768 or not raw.endswith(b'\n'):
                        raise ValueError
                    result = owner.rpc(json.loads(raw))
                except AgentError as exc:
                    result = {'ok': False, 'code': exc.code}
                except Exception:
                    result = {'ok': False, 'code': 'EXECUTOR_UNKNOWN'}
                try:
                    self.wfile.write((json.dumps(result, ensure_ascii=False) + '\n').encode())
                except OSError:
                    pass

        self.server = Server(self.socket_path, Handler)
        os.chmod(self.socket_path, 0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def can_submit(self, project):
        return project in self.enabled_projects and self.projects.target(project) == 'mac'

    def can_computer(self):
        return self.computer_enabled

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def issue(self, kind, subject, ttl=120, cancel=None, direct_text=''):
        if kind != 'chat':
            raise AgentError('AUTH_FAIL', '服务器不签发实际执行授权')
        token = secrets.token_hex(32)
        with self.lock:
            self.capabilities[token] = (dict(subject), time.monotonic() + ttl, cancel or threading.Event(), direct_text)
        return {'socket': self.socket_path, 'capability': token}

    def revoke_capability(self, token):
        with self.lock:
            self.capabilities.pop(token, None)

    def rpc(self, payload):
        with self.lock:
            cap = self.capabilities.get(payload.get('capability'))
        if not cap or cap[1] <= time.monotonic() or cap[2].is_set():
            raise AgentError('AUTH_FAIL', '工具能力已失效')
        subject = cap[0]
        op = payload.get('op')
        allowed = {'submit': {'capability', 'op', 'call_id', 'tool', 'arguments'},
                   'read': {'capability', 'op', 'operation', 'value', 'range'},
                   'computer_inspect': {'capability', 'op', 'operation', 'value'},
                   'tasks': {'capability', 'op', 'task_id'}}
        if op not in allowed or set(payload) != allowed[op]:
            raise AgentError('AUTH_FAIL', '执行接口用途或字段无效')
        from computer_actions import INPUTS
        computer_request = op in ('computer_inspect', 'tasks') or (op == 'submit' and payload.get('tool') in INPUTS)
        if computer_request and not self.can_computer():
            raise AgentError('WRITES_DISABLED', '电脑助手尚未启用')
        if op == 'submit' and computer_request and not _computer_intent(cap[3], payload['tool'], payload['arguments']):
            raise AgentError('COMPUTER_INTENT_REQUIRED', '本轮未明确要求这个电脑动作及目标，未登记或执行')
        if op == 'submit' and not computer_request and not self.can_submit(subject['project']):
            raise AgentError('WRITES_DISABLED', '该项目没有后台动作授权')
        fields = {key: value for key, value in payload.items() if key not in ('capability', 'op')}
        if op != 'tasks':
            return self.call(subject, op, fields)
        identifier = fields['task_id']
        if not isinstance(identifier, str) or not re.fullmatch('[a-f0-9]{32}', identifier):
            raise AgentError('INVALID_MESSAGE', '只接受完整可信电脑任务号，不接受提醒请求号')
        try:
            result = self.call(subject, op, fields)
        except AgentError as exc:
            if exc.code in ('MAC_OFFLINE', 'EXECUTOR_UNKNOWN'):
                return {'ok': True, 'value': {'task_id': identifier, 'state': 'unavailable_or_unknown', 'message': '目前查不实 Mac 任务'}}
            raise
        if result.get('ok') is not True:
            if result.get('code') == 'NOT_FOUND':
                raise AgentError('NOT_FOUND', '当前来源、项目和会话未找到对应任务')
            return {'ok': True, 'value': {'task_id': identifier, 'state': 'unavailable_or_unknown', 'message': '目前查不实 Mac 任务'}}
        if (result.get('task_id') != identifier or result.get('project') != subject['project']
                or result.get('conversation') != subject['conversation']):
            raise AgentError('EXECUTOR_UNKNOWN', '任务证据未匹配当前会话')
        return {'ok': True, 'value': {key: result[key] for key in
                ('task_id', 'state', 'tool', 'project', 'result', 'successor_task_id') if key in result}}

    def call(self, subject, op, fields):
        subject = {key: subject[key] for key in ('sender', 'channel', 'project', 'conversation', 'attempt')}
        payload = dict(subject=subject, sender=subject['sender'], channel=subject['channel'], op=op, **fields)
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        digest = hashlib.sha256(body).hexdigest()
        identifier = hashlib.sha256(json.dumps([subject['sender'], subject['channel'], subject['attempt'], op,
                                    fields.get('call_id', fields.get('delivery_id', digest))]).encode()).hexdigest()
        mutating = op in ('submit', 'approve', 'deny', 'cancel', 'approve_run', 'revoke_permission', 'renew')
        # Commit intent before opening the socket. A crash here is unknown, not
        # evidence of no side effect. No background loop scans this table.
        with self.lock:
            if mutating:
                with self.db() as db:
                    old = db.execute('SELECT digest,state,response FROM calls WHERE id=?', (identifier,)).fetchone()
                    if old:
                        if old[0] != digest:
                            raise AgentError('DELIVERY_CONFLICT', '工具调用ID已绑定其他参数')
                        if old[1] == 'returned':
                            return json.loads(old[2])
                        raise AgentError('EXECUTOR_UNKNOWN', '原电脑动作未确认，须查询原调用，不自动重试')
                    db.execute('INSERT INTO calls VALUES (?,?,?,?)', (identifier, digest, 'calling', ''))
                    if op == 'submit':
                        db.execute('INSERT INTO chat_submissions VALUES (?,?,?,?,?)',
                                   (subject['attempt'], subject['sender'], subject['channel'], identifier, fields['tool']))
            state, result = 'unknown', None
            try:
                request = urllib.request.Request(self.url, data=body,
                    headers={'X-AgentBridge-Secret': self.secret, 'Content-Type': 'application/json'})
                # Ignore ambient proxy variables; never change host networking.
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
                with opener.open(request, timeout=3) as response:
                    raw = response.read(65537)
                    if len(raw) > 65536:
                        raise ValueError('oversized executor response')
                    result = json.loads(raw)
                if not isinstance(result, dict) or not isinstance(result.get('ok'), bool):
                    raise ValueError('invalid executor response')
                state = 'returned'
                return result
            except urllib.error.URLError as exc:
                state = 'not_accepted' if isinstance(exc.reason, ConnectionRefusedError) else 'unknown'
                raise AgentError('MAC_OFFLINE' if state == 'not_accepted' else 'EXECUTOR_UNKNOWN',
                                 'Mac不可达或结果未确认；没有离线积压，不会恢复后重放') from None
            except (OSError, ValueError):
                raise AgentError('EXECUTOR_UNKNOWN', '执行结果未知；没有自动重试') from None
            finally:
                if mutating:
                    with self.db() as db:
                        db.execute('UPDATE calls SET state=?,response=? WHERE id=?',
                                   (state, json.dumps(result, ensure_ascii=False) if result else '', identifier))

    def covered_computer_task(self, message, sender, channel, conversation, project, text):
        if not self.computer_enabled:
            return None
        try:
            with self.db() as db:
                rows = db.execute('SELECT s.tool,c.state,c.response FROM chat_submissions s JOIN calls c ON c.id=s.call_id '
                                  'WHERE s.message=? AND s.sender=? AND s.channel=? LIMIT 2', (message, sender, channel)).fetchall()
            if len(rows) != 1:
                return None
            tool, state, raw = rows[0]
            if tool not in NOTICE_TOOLS or state != 'returned':
                return None
            value = json.loads(raw)
            if (value.get('ok') is not True or value.get('reused') is not False or value.get('state') != 'queued'
                    or value.get('conversation') != conversation or value.get('project') != project or value.get('tool') != tool
                    or not re.fullmatch('[a-f0-9]{32}', value.get('task_id', ''))
                    or not _only_computer_request(text, tool, value.get('arguments'))):
                return None
            return {'task_id': value['task_id'], 'tool': tool}
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            # Failure to obtain evidence must not drop a chat reply.
            return None

    def events(self, sender, channel, conversation='', project='', after=0):
        if not conversation or not project:
            return {'ok': True, 'events': []}
        subject = dict(sender=sender, channel=channel, conversation=conversation, project=project, attempt='events')
        try:
            return self.call(subject, 'events', {'after': str(after)})
        except AgentError:
            return {'ok': True, 'events': [], 'mac_status': 'unavailable_or_unknown'}

    def close(self):
        self.server.shutdown()
        self.thread.join(5)
        self.server.server_close()
        Path(self.socket_path).unlink(missing_ok=True)
