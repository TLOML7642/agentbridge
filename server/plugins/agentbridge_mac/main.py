"""Deterministic delivery IDs and authenticated control routing."""
import asyncio
import fcntl
import hashlib
from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import sqlite3
import re
import threading
import time
import uuid

import aiohttp
from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.star.filter.command import GreedyStr

try:
    from .reminders import Reminders, ReminderError
except ImportError:
    # Source-only synthetic tests import this file without an AstrBot package.
    from server.plugins.agentbridge_mac.reminders import Reminders, ReminderError

SHIM_URL = os.environ.get("AGENTBRIDGE_SHIM_URL", "http://127.0.0.1:8787/v1/chat/completions")
CONTROL_URL = SHIM_URL.rsplit("/v1/", 1)[0] + "/v1/agentbridge/control"
MESSAGES_URL = SHIM_URL.rsplit('/v1/', 1)[0] + '/v1/agentbridge/messages'
AGENT_ENABLED = os.environ.get('AGENTBRIDGE_AGENT_MESSAGES', '0') == '1'
AGENT_TASKS = os.environ.get('AGENTBRIDGE_AGENT_TASKS', '0') == '1'
PERSONAL_SERVICES = os.environ.get('AGENTBRIDGE_PERSONAL_SERVICES', '0') == '1'
WORKFILES = os.environ.get('AGENTBRIDGE_WORKFILES', '0') == '1'
AGENT_CHANNELS = {s.strip() for s in os.environ.get('AGENTBRIDGE_AGENT_CHANNELS', '').split(',') if s.strip()}
TOKEN = os.environ.get("SHIM_TOKEN", "")
TIMEOUT = int(os.environ.get("AGENTBRIDGE_MAC_TIMEOUT", "300"))
NOTIFICATIONS_ENABLED = os.environ.get("AGENTBRIDGE_NOTIFICATIONS", "0") == "1"
DATA_DIR = None
USAGE = ("用法：/mac [@项目] <任务>；new <编号> [@项目] <任务>\n"
         "/mac help；diag；jobs；pending；deny <ID>；cancel <ID>\n"
         "/mac status [任务ID]；confirm <令牌>；force <任务ID>\n"
         "/mac project add <名称> <绝对目录>；project ls；project rm <名称>；use <名称>")


def _fingerprint(parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class Main(star.Star):
    def __init__(self, context: star.Context):
        self.context = context
        self._sender_task = None
        self._sender_stop = None
        self._sender_lease = None
        self._agent_task = None
        self._agent_stop = None
        self._reminder_task = None
        self._reminder_stop = None
        self._reminder_store = None
        self._reminder_sends = set()

    def _reminders(self):
        if not PERSONAL_SERVICES or not AGENT_ENABLED:
            raise ReminderError('个人提醒服务尚未启用。')
        if self._reminder_store is None:
            self._reminder_store = Reminders(self._data_root())
        return self._reminder_store

    def _data_root(self):
        root = Path(DATA_DIR) if DATA_DIR is not None else Path(star.StarTools.get_data_dir("agentbridge_mac"))
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        return root

    @contextmanager
    def _notification_db(self):
        path = self._data_root() / "notifications.db"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        path.chmod(0o600)
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.executescript('''
                CREATE TABLE IF NOT EXISTS subscriptions (
                    sender TEXT NOT NULL, channel TEXT NOT NULL, job_id TEXT NOT NULL,
                    subscribed_at REAL NOT NULL, finished_at REAL, state TEXT NOT NULL DEFAULT 'active',
                    after_seq INTEGER,
                    PRIMARY KEY(sender,channel,job_id));
                CREATE TABLE IF NOT EXISTS notifications (
                    event_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                    sender TEXT NOT NULL, channel TEXT NOT NULL, status TEXT NOT NULL,
                    created_at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                    first_seen_at REAL,
                    tries INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
                    claimed_at REAL, api_returned_at REAL, reason TEXT);
            ''')
            columns = {r[1] for r in db.execute('PRAGMA table_info(subscriptions)')}
            if 'after_seq' not in columns:
                db.execute('ALTER TABLE subscriptions ADD COLUMN after_seq INTEGER')
                db.execute("UPDATE subscriptions SET state='blocked' WHERE after_seq IS NULL")
            columns = {r[1] for r in db.execute('PRAGMA table_info(notifications)')}
            if 'first_seen_at' not in columns:
                db.execute('ALTER TABLE notifications ADD COLUMN first_seen_at REAL')
                db.execute('UPDATE notifications SET first_seen_at=? WHERE first_seen_at IS NULL', (time.time(),))
            yield db

    def _subscribe(self, event, job_id, after_seq=0):
        sender, channel = str(event.get_sender_id()), event.unified_msg_origin
        if not sender or not channel or not job_id:
            raise ValueError("通知订阅缺少可信来源，未下发执行。")
        with self._notification_db() as db:
            db.execute("INSERT INTO subscriptions(sender,channel,job_id,subscribed_at,after_seq) VALUES (?,?,?,?,?) "
                       "ON CONFLICT(sender,channel,job_id) DO UPDATE SET finished_at=NULL,state='active',"
                       "after_seq=COALESCE(subscriptions.after_seq,excluded.after_seq)",
                       (sender, channel, job_id, time.time(), after_seq))

    async def _prepare_subscription(self, event, job_id):
        status, data = await self._control(event, {'op': 'diag'})
        seq = data.get('event_seq')
        if status != 200 or not data.get('ok') or type(seq) is not int or seq < 0:
            raise ValueError('通知订阅对账失败，未下发执行；请稍后重试。')
        self._subscribe(event, job_id, after_seq=seq)

    def _recover_notifications(self):
        with self._notification_db() as db:
            db.execute("UPDATE notifications SET state='unknown',reason='sender_restarted' WHERE state='sending'")

    async def initialize(self):
        if AGENT_ENABLED and PERSONAL_SERVICES and self._reminder_task is None:
            self._reminders().start_sender()
            self._reminder_stop = asyncio.Event()
            self._reminder_task = asyncio.create_task(self._reminder_loop())
        if AGENT_ENABLED and self._agent_task is None:
            self._agent_stop = asyncio.Event()
            with self._agent_db() as db:
                db.execute("UPDATE agent_outbox SET state='unknown' WHERE state='sending'")
                db.execute("UPDATE agent_task_outbox SET state='unknown' WHERE state='sending'")
                self._recover_agent_evidence(db)
            self._agent_task = asyncio.create_task(self._agent_loop())
        if not NOTIFICATIONS_ENABLED or self._sender_task is not None:
            return
        lease = open(self._data_root() / "notification-sender.lock", "a")
        os.chmod(lease.name, 0o600)
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._recover_notifications()
        except BaseException:
            lease.close()
            raise
        self._sender_lease = lease
        self._sender_stop = asyncio.Event()
        self._sender_task = asyncio.create_task(self._notification_loop())

    async def terminate(self):
        try:
            if self._reminder_task is not None:
                self._reminder_stop.set()
                await self._reminder_task
                await asyncio.gather(*self._reminder_sends)
                self._reminder_task = None
            if self._agent_task is not None:
                self._agent_stop.set()
                await self._agent_task
                self._agent_task = None
            if self._sender_task is not None:
                self._sender_stop.set()
                await self._sender_task
        finally:
            if self._reminder_store is not None:
                self._reminder_store.close()
            self._sender_task = None
            if self._sender_lease is not None:
                self._sender_lease.close()
                self._sender_lease = None

    def _notification_allowed(self, sender, channel):
        # Re-read both policies before every API call. Missing context fails closed.
        allowed = {v.strip() for v in os.environ.get("AGENTBRIDGE_ALLOWED_SENDERS", "").split(",") if v.strip()}
        if not sender or sender not in allowed or not channel or not TOKEN or self.context is None:
            return False
        try:
            config = self.context.get_config(umo=channel)
            whitelist = config.get("platform_settings", {}).get("id_whitelist", [])
            return channel in whitelist and callable(getattr(self.context, "send_message", None))
        except Exception:
            return False

    @contextmanager
    def _agent_db(self):
        path = self._data_root() / 'agent-outbox.db'
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        path.chmod(0o600)
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TABLE IF NOT EXISTS agent_outbox('
                       'sender TEXT,channel TEXT,delivery TEXT,message_id TEXT,state TEXT,created REAL,'
                       'PRIMARY KEY(sender,channel,delivery))')
            db.execute('CREATE TABLE IF NOT EXISTS agent_task_sources(sender TEXT,channel TEXT,cursor INTEGER,'
                       'PRIMARY KEY(sender,channel))')
            db.execute('CREATE TABLE IF NOT EXISTS agent_task_outbox(id TEXT PRIMARY KEY,sender TEXT,channel TEXT,'
                       'payload TEXT,state TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS agent_service_sources(sender TEXT,channel TEXT,PRIMARY KEY(sender,channel))')
            db.execute('CREATE TABLE IF NOT EXISTS agent_delivery_evidence('
                       'seq INTEGER PRIMARY KEY AUTOINCREMENT,sender TEXT,channel TEXT,delivery TEXT,'
                       'state TEXT,code TEXT,message_id TEXT,created REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS agent_confirmation_context('
                       'sender TEXT,channel TEXT,epoch INTEGER,shown_event TEXT,delivery TEXT,'
                       'PRIMARY KEY(sender,channel))')
            yield db

    def _advance_confirmation(self, sender, channel):
        with self._agent_db() as db:
            db.execute("INSERT INTO agent_confirmation_context VALUES (?,?,1,'','') ON CONFLICT(sender,channel) "
                       "DO UPDATE SET epoch=epoch+1,shown_event='',delivery=''", (sender, channel))

    def _agent_evidence(self, sender, channel, delivery, state, code, message_id=''):
        # Only host state/codes, never chat text, exception strings or secrets.
        if state not in ('calling', 'accepted', 'not_accepted', 'accept_unknown', 'rejected',
                         'queued', 'running', 'done', 'failed', 'cancelled', 'uncertain'):
            raise ValueError('invalid delivery evidence state')
        code = code if isinstance(code, str) and re.fullmatch('[A-Z_]{1,64}', code) else 'UNCLASSIFIED'
        with self._agent_db() as db:
            old = db.execute('SELECT state,code,message_id FROM agent_delivery_evidence '
                             'WHERE sender=? AND channel=? AND delivery=? ORDER BY seq DESC LIMIT 1',
                             (sender, channel, delivery)).fetchone()
            if old and tuple(old) == (state, code, message_id):
                return
            db.execute('INSERT INTO agent_delivery_evidence(sender,channel,delivery,state,code,message_id,created) '
                       'VALUES (?,?,?,?,?,?,?)', (sender, channel, delivery, state, code, message_id, time.time()))

    @staticmethod
    def _recover_agent_evidence(db):
        db.execute('INSERT INTO agent_delivery_evidence(sender,channel,delivery,state,code,message_id,created) '
                   "SELECT e.sender,e.channel,e.delivery,'accept_unknown','SENDER_RESTARTED',e.message_id,? "
                   "FROM agent_delivery_evidence e WHERE e.state='calling' AND e.seq=("
                   'SELECT max(latest.seq) FROM agent_delivery_evidence latest WHERE latest.sender=e.sender '
                   'AND latest.channel=e.channel AND latest.delivery=e.delivery)', (time.time(),))

    async def _send_reminder(self, row):
        state, category = 'blocked', 'source_blocked'
        elapsed, ret, errcode = None, None, None
        try:
            if self._agent_allowed(row['sender'], row['channel']):
                started = time.monotonic()
                state, category = 'unknown', 'unknown'
                try:
                    state, category, ret, errcode = await asyncio.wait_for(
                        self._reminder_adapter_result(row['channel'], Reminders.notification(row)), timeout=15)
                except (TimeoutError, asyncio.TimeoutError):
                    category = 'timeout'
                finally:
                    elapsed = round((time.monotonic() - started) * 1000)
        finally:
            self._reminders().finish(row['id'], state, elapsed, ret, errcode, category)

    async def _reminder_adapter_result(self, channel, content):
        # AstrBot Context's bool normally only proves platform dispatch.
        # The audited Weixin OC implementation raises on a failed plain-text
        # segment. Keep other bool results unknown; never log raw responses.
        adapter_module = 'astrbot.core.platform.sources.weixin_oc.weixin_oc_adapter'
        platforms = getattr(getattr(self.context, 'platform_manager', None), 'platform_insts', ())
        platform = next((item for item in platforms if item.meta().id == channel.split(':', 1)[0]), None)
        known = platform is not None and type(platform).__module__ == adapter_module and type(platform).__name__ == 'WeixinOCAdapter'
        codes = []
        release_sink = None
        if known:
            try:
                from astrbot import logger
                task = asyncio.current_task()
                thread = threading.get_ident()

                def this_send():
                    return threading.get_ident() == thread and asyncio.current_task() is task

                def capture(message):
                    parsed = re.fullmatch(r'weixin_oc\([^\n]*\): sendmessage failed for [^\n]*: ret=(-?\d{1,10}), '
                                          r'errcode=(-?\d{1,10}), errmsg=[\s\S]*', message)
                    if parsed:
                        codes.append(tuple(map(int, parsed.groups())))

                if isinstance(logger, logging.Logger):
                    code = getattr(platform._send_items_to_session, '__code__', None)
                    if code is not None:
                        class Evidence(logging.Handler):
                            def emit(self, record):
                                if (record.pathname == code.co_filename and record.funcName == code.co_name and this_send()):
                                    capture(record.getMessage())

                        sink = Evidence(logging.WARNING)
                        logger.addHandler(sink)
                        release_sink = lambda: logger.removeHandler(sink)
                else:
                    def exact_record(record):
                        return (record['name'] == adapter_module and record['function'] == '_send_items_to_session'
                                and this_send())

                    sink = logger.add(lambda event: capture(event.record['message']), filter=exact_record,
                                      level='WARNING', format='', enqueue=False)
                    release_sink = lambda: logger.remove(sink)
            except (ImportError, AttributeError, TypeError, ValueError):
                pass
        try:
            returned = await self._send_notification(channel, content)
        except (TimeoutError, asyncio.TimeoutError):
            raise
        except Exception:
            returned = None
        finally:
            if release_sink is not None:
                release_sink()
        if isinstance(returned, dict):
            ret, errcode = returned.get('ret'), returned.get('errcode')
            if all(type(value) is int and -(2 ** 31) <= value < 2 ** 31 for value in (ret, errcode)):
                return ('api_error', 'interface_error', ret, errcode) if ret or errcode else ('api_returned', 'api_success', 0, 0)
        if len(codes) == 1 and any(codes[0]):
            return 'api_error', 'interface_error', *codes[0]
        if known and not codes and returned is True:
            return 'api_returned', 'api_success', None, None
        return 'unknown', 'unstructured', None, None

    async def _workfile_preview(self, event, identifier):
        sender, channel = str(event.get_sender_id()), event.unified_msg_origin
        if not WORKFILES or not self._agent_allowed(sender, channel):
            return False
        status, data = await self._control(event, {'op': 'agent.workfiles.preview', 'operation_id': identifier})
        preview = data.get('preview')
        if status != 200 or not isinstance(preview, str) or not 0 < len(preview.encode()) <= 2400:
            return False
        proof = hashlib.sha256(preview.encode()).hexdigest()
        if proof != data.get('proof') or not self._agent_allowed(sender, channel):
            return False
        state, _, _, _ = await asyncio.wait_for(self._reminder_adapter_result(channel, preview), timeout=15)
        if state != 'api_returned':
            return False
        status, marked = await self._control(event, {'op': 'agent.workfiles.shown', 'operation_id': identifier, 'proof': proof})
        return status == 200 and marked.get('ok') is True

    @staticmethod
    def _workfile_status(data):
        state = data.get('state')
        labels = {'saved': '已保存，内容摘要已核对', 'pending': '等待用户查看完整预览并单独确认', 'expired': '审批已过期，未更新',
                  'version_conflict': '原版本或文件区条件已变化，未更新', 'name_conflict': '同名文件已存在，未覆盖',
                  'unknown': '结果未知，不重试', 'writing': '结果尚无法核实，不重试'}
        if state not in labels:
            return data.get('message') or '当前无法核实文件操作，未自动重试。'
        return f"{data['name']}：{labels[state]}。" + (f"\nSHA-256：{data['version']}" if state == 'saved' else '')

    async def _reminder_tick(self):
        store = self._reminders()
        for _ in range(20 - len(self._reminder_sends)):
            row = store.claim_due()
            if row is None:
                break
            task = asyncio.create_task(self._send_reminder(row))
            self._reminder_sends.add(task)
            task.add_done_callback(self._reminder_sends.discard)
            # Retrieve failures so an API exception cannot become an unhandled
            # task exception. The durable send state was set in finally.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    async def _reminder_loop(self):
        while not self._reminder_stop.is_set():
            try:
                await self._reminder_tick()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._reminder_stop.wait(), timeout=2)
            except TimeoutError:
                pass

    async def _service_tick(self):
        with self._agent_db() as db:
            sources = [dict(row) for row in db.execute('SELECT * FROM agent_service_sources')]
        for source in sources:
            sender, channel = source['sender'], source['channel']
            if not self._agent_allowed(sender, channel):
                continue
            event = type('ServiceSource', (), {'get_sender_id': lambda self, value=sender: value,
                                             'unified_msg_origin': channel})()
            try:
                status, data = await self._control(event, {'op': 'agent.service.requests'})
                if status != 200 or data.get('ok') is not True:
                    continue
                for request in data.get('requests', []):
                    if (not isinstance(request, dict) or set(request) != {'id', 'tool', 'arguments', 'expires'}
                            or not isinstance(request['expires'], (int, float))
                            or request['tool'] not in ('reminder_set', 'reminder_draft', 'reminder_list', 'reminder_get', 'reminder_cancel')):
                        continue
                    if request['expires'] <= time.time():
                        result = {'ok': False, 'error': '服务请求过期，不自动执行或重建。'}
                    else:
                        result = self._reminders().request(sender, channel, request['id'], request['tool'], request['arguments'])
                    await self._control(event, {'op': 'agent.service.resolve', 'request_id': request['id'],
                                                'result': json.dumps(result, ensure_ascii=False)})
            except Exception:
                continue

    def _agent_allowed(self, sender, channel):
        return AGENT_ENABLED and channel in AGENT_CHANNELS and self._notification_allowed(sender, channel)

    def _agent_delivery(self, event, text, project):
        raw = getattr(event.message_obj, 'raw_message', None)
        if not isinstance(raw, dict) or not (raw.get('message_id') or raw.get('msg_id')):
            raise ValueError('stable adapter delivery id is required')
        return self._delivery(event, text, project)

    @staticmethod
    def _agent_diagnostic_text(data, code=None, delivery=None):
        details = data.get('diagnostic') if isinstance(data.get('diagnostic'), dict) else {}
        evidence = data.get('evidence') if isinstance(data.get('evidence'), dict) else {}
        code = code or evidence.get('code') or details.get('code')
        allowed = {'MODEL_FAILED', 'DRIVER_UNKNOWN', 'CALL_UNKNOWN', 'RESTART_UNKNOWN', 'CANCELLED',
                   'PROJECT_CHANGED', 'NOT_STARTED', 'EMPTY_REPLY', 'SESSION_UNCERTAIN', 'NOT_ACCEPTED',
                   'TRANSPORT_UNKNOWN', 'ACCEPT_UNKNOWN', 'RESULT_UNKNOWN', 'BUSY', 'UNAVAILABLE',
                   'AUTH_FAIL', 'INVALID_MESSAGE', 'DELIVERY_CONFLICT', 'ENTRY_ERROR'}
        parts = [code if isinstance(code, str) and code in allowed else 'UNKNOWN']
        model = details.get('model_code')
        if isinstance(model, str) and model in {'SERVER', 'AUTH', 'RATE_LIMIT', 'INVALID_REQUEST', 'TIMEOUT',
                                              'TRANSPORT', 'ABORTED', 'STREAM_CLOSED', 'EMPTY_RESPONSE',
                                              'MALFORMED_RESPONSE', 'UNKNOWN'}:
            parts.append(model)
        if type(details.get('http_status')) is int and 400 <= details['http_status'] <= 599:
            parts.append('HTTP ' + str(details['http_status']))
        stage = details.get('stage')
        if isinstance(stage, str) and stage in {'request', 'credentials', 'provider', 'session', 'turn',
                                              'flush', 'dispose', 'receipt', 'executor', 'host'}:
            parts.append('stage=' + stage)
        text = '\n排查：' + ' / '.join(parts)
        reference = data.get('message_id')
        if isinstance(reference, str) and re.fullmatch('[a-f0-9]{32}', reference):
            text += '\n诊断编号：' + reference + '\n查询：/agent status ' + reference
        elif isinstance(delivery, str) and re.fullmatch('[a-f0-9]{32,64}', delivery):
            text += '\n投递编号：' + delivery
        return text

    @classmethod
    def _agent_failure_text(cls, data):
        suffix = cls._agent_diagnostic_text(data)
        if data.get('state') == 'failed' and (data.get('evidence') or {}).get('code') == 'MODEL_FAILED':
            blocked = (data.get('diagnostic') or {}).get('session_blocked') is True
            return ('刚才模型服务出了点问题，那条没完成。当前会话仍需核对最新状态。' if blocked else
                    '刚才模型服务出了点问题，那条没完成，你可以继续说。') + suffix
        if data.get('state') == 'uncertain':
            return ('上一条是否完成还不能确认，我不会自动重发。可用 /agent status 查询、'
                    '/agent cancel <消息ID> 取消，或 /agent new 明确开启新会话。') + suffix
        if data.get('state') == 'cancelled':
            return '这轮已停止，不会自动重发。可用 /agent status 查询，或 /agent new 开新会话。' + suffix
        return '这条消息没有完成。可用 /agent status 查看原因。' + suffix

    @classmethod
    def _task_notice_delivery(cls, db, row, data):
        task = data.get('computer_task_notice', data.get('approval_card_task'))
        if (not AGENT_TASKS or data.get('state') != 'done' or not isinstance(task, dict)
                or task.get('tool') not in ('computer_trash_file', 'computer_trash_files', 'computer_run_project',
                                            'computer_open_project', 'computer_resize_image', 'computer_edit_image')
                or not isinstance(task.get('task_id'), str) or not re.fullmatch('[a-f0-9]{32}', task['task_id'])
                or (row['message_id'] and row['message_id'] != data.get('message_id'))):
            return None
        rows = db.execute("SELECT payload,state FROM agent_task_outbox WHERE sender=? AND channel=? AND "
                          "json_extract(payload,'$.task')=? AND json_extract(payload,'$.kind') IN ('approval','terminal') LIMIT 5",
                          (row['sender'], row['channel'], task['task_id'])).fetchall()
        matched = {}
        for notice in rows:
            event = json.loads(notice['payload'])
            if (event.get('sender') != row['sender'] or event.get('channel') != row['channel']
                    or event.get('conversation') != data.get('session_id') or event.get('project') != data.get('project')):
                continue
            kind, body = event['kind'], event['body']
            if kind == 'approval' and (body.get('tool') != task['tool'] or body.get('state') != 'pending'):
                continue
            if kind == 'terminal' and body.get('state') not in ('verified', 'process-ended', 'denied', 'cancelled', 'uncertain', 'failed'):
                continue
            delivery_state = notice['state']
            if delivery_state == 'coalesced' and kind == 'terminal':
                key = cls._task_terminal_key(event)
                shared = db.execute('SELECT state FROM agent_outbox WHERE sender=? AND channel=? AND delivery=?',
                                    (row['sender'], row['channel'], key)).fetchone() if key else None
                delivery_state = shared['state'] if shared else delivery_state
            matched.setdefault(kind, []).append(delivery_state)
        for kind in ('terminal', 'approval'):
            if matched.get(kind) == ['api_returned']:
                return 'covered_by_' + kind
        if any('unknown' in states for states in matched.values()):
            return 'notice_unconfirmed'
        created = (data.get('evidence') or {}).get('created')
        return 'wait_for_notice' if type(created) in (int, float) and 0 <= time.time() - created < 12 else 'notice_unconfirmed'

    async def _agent_tick(self):
        with self._agent_db() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM agent_outbox WHERE state='watch' ORDER BY created LIMIT 50")]
        for row in rows:
            if not self._agent_allowed(row['sender'], row['channel']):
                with self._agent_db() as db:
                    db.execute("UPDATE agent_outbox SET state='blocked' WHERE sender=? AND channel=? AND delivery=?", (row['sender'], row['channel'], row['delivery']))
                continue
            source = type('AgentSource', (), {'get_sender_id': lambda self, value=row['sender']: value,
                                            'unified_msg_origin': row['channel']})()
            payload = ({'op': 'agent.status', 'message_id': row['message_id']} if row['message_id']
                       else {'op': 'agent.lookup', 'delivery_id': row['delivery']})
            try:
                status, data = await self._control(source, payload)
            except Exception:
                continue
            if status != 200 or not data.get('ok'):
                continue
            if data.get('state') in ('queued', 'running', 'done', 'failed', 'cancelled', 'uncertain'):
                self._agent_evidence(row['sender'], row['channel'], row['delivery'], data['state'],
                                     (data.get('evidence') or {}).get('code', 'HOST_STATUS'), data.get('message_id', ''))
            if data.get('state') not in ('done', 'failed', 'cancelled', 'uncertain'):
                continue
            text = data.get('reply') if data['state'] == 'done' else self._agent_failure_text(data)
            key = (row['sender'], row['channel'], row['delivery'])
            with self._agent_db() as db:
                try:
                    notice_delivery = self._task_notice_delivery(db, row, data)
                except (sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
                    notice_delivery = None
                if notice_delivery == 'wait_for_notice':
                    continue
                if notice_delivery in ('covered_by_approval', 'covered_by_terminal'):
                    db.execute("UPDATE agent_outbox SET state=?,message_id=? WHERE sender=? AND channel=? AND delivery=? AND state='watch'",
                               (notice_delivery, data['message_id'], *key))
                    continue
                if notice_delivery == 'notice_unconfirmed':
                    task = data.get('computer_task_notice', data.get('approval_card_task'))
                    if task['tool'] in ('computer_trash_file', 'computer_trash_files'):
                        text = '操作已登记，但还不能确认审批卡是否送达。请先发「/agent approvals」查看，不要重复提交。'
                    else:
                        text = '操作已登记，但还不能确认通知是否送达。请查询原任务，不要重复提交。\n/agent tasks ' + task['task_id']
                claim = db.execute("UPDATE agent_outbox SET state='sending',message_id=? "
                                   "WHERE sender=? AND channel=? AND delivery=? AND state='watch'", (data['message_id'], *key))
                if claim.rowcount != 1:
                    continue
            state = 'blocked'
            if self._agent_allowed(row['sender'], row['channel']):
                try:
                    workfile = data.get('workfile_notice') if WORKFILES else None
                    preview = workfile.get('operation_id') if workfile and workfile.get('state') == 'pending' else None
                    if isinstance(preview, str) and re.fullmatch('[a-f0-9]{32}', preview):
                        state = 'api_returned' if await self._workfile_preview(source, preview) else 'unknown'
                    else:
                        if workfile:
                            text = self._workfile_status(workfile)
                        result = await asyncio.wait_for(self._send_notification(row['channel'], str(text)), timeout=15)
                        state = 'api_returned' if result else 'unknown'
                except BaseException as exc:
                    with self._agent_db() as db:
                        db.execute("UPDATE agent_outbox SET state='unknown' WHERE sender=? AND channel=? AND delivery=?", key)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    continue
            with self._agent_db() as db:
                db.execute('UPDATE agent_outbox SET state=? WHERE sender=? AND channel=? AND delivery=?', (state, *key))

    async def _agent_loop(self):
        while not self._agent_stop.is_set():
            try:
                if PERSONAL_SERVICES:
                    await self._service_tick()
                await self._agent_tick()
                if AGENT_TASKS:
                    await self._agent_task_tick()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._agent_stop.wait(), timeout=2)
            except TimeoutError:
                pass

    @staticmethod
    def _trash_display_path(path):
        # Keep invisible controls from making a filename look like another line.
        return path if path.isprintable() and path == path.strip() else ascii(path)

    @staticmethod
    def _task_terminal_key(event):
        body = event['body']
        result = body.get('result') or {}
        if body.get('state') == 'cancelled':
            outcome = 'cancelled'
        elif body.get('state') == 'denied' and result.get('reason') == 'user_denied' and result.get('evidence') == 'tool_body_not_entered':
            outcome = 'user_denied_before_execution'
        else:
            return None
        identity = [event.get(field) for field in ('conversation', 'project', 'task')]
        if not all(isinstance(value, str) and value for value in identity) or not re.fullmatch('[a-f0-9]{32}', identity[-1]):
            return None
        # Sender and channel are additional columns of the outbox primary key.
        return 'terminal-' + _fingerprint([*identity, outcome])

    @staticmethod
    def _claim_terminal(db, key):
        return db.execute("INSERT OR IGNORE INTO agent_outbox VALUES (?,?,?,NULL,'sending',?)", (*key, time.time())).rowcount == 1

    @classmethod
    def _denial_notice_key(cls, result, sender, channel, approval_id):
        subject = result.get('subject') or {}
        if (result.get('approval_id') != approval_id or result.get('state') != 'denied' or result.get('reason') != 'user_denied'
                or result.get('ok') is not True or subject.get('sender') != sender or subject.get('channel') != channel
                or result.get('tool') not in ('computer_run_project', 'computer_trash_file', 'computer_trash_files')):
            return None
        return cls._task_terminal_key(dict(task=subject.get('attempt'), conversation=subject.get('conversation'),
            project=subject.get('project'), body=dict(state='denied', result=dict(reason='user_denied', evidence='tool_body_not_entered'))))

    @classmethod
    def _task_event_text(cls, event, details=False):
        body = event['body']
        origin = event['conversation'][:8]
        prefix = f"后台任务 {event['task']} @{event['project']}，原会话 {origin}。\n"
        if event['kind'] == 'approval':
            arguments = body['arguments']
            if not details and body['tool'] == 'computer_run_project':
                return ('运行 PyCharm：' + cls._trash_display_path(arguments['project']) + ' / '
                        + cls._trash_display_path(arguments['configuration']) + '。\n回复「同意」仅授权本次，或回复「拒绝」。四分钟内有效。'
                        + '\n查看本次审批详情：'
                        + '\n/agent approvals ' + body['approval_id'])
            if not details and body['tool'] in ('computer_trash_file', 'computer_trash_files'):
                paths = ([arguments['path']] if body['tool'] == 'computer_trash_file'
                         else json.loads(arguments['paths']))
                parts = [path.rpartition('/') for path in paths]
                parent = parts[0][0]
                if len(paths) > 1 and parent and all(part[0] == parent and part[2] for part in parts):
                    location = '\n目录：' + cls._trash_display_path(parent)
                    names = [part[2] for part in parts]
                else:
                    location, names = '', paths
                return (f'移入废纸篓：{len(paths)} 个文件' + location
                        + ''.join('\n· ' + cls._trash_display_path(name) for name in names)
                        + '\n回复「同意」或「拒绝」。')
            visible = {key: value for key, value in arguments.items() if key not in ('text', 'binding')}
            if 'text' in arguments:
                visible['text_bytes'] = len(arguments['text'].encode())
                visible['text_sha256'] = hashlib.sha256(arguments['text'].encode()).hexdigest()
                visible['text_preview'] = arguments['text'][:300]
            risk = {'computer_trash_file': '将这个文件移入废纸篓，不永久删除。',
                    'computer_trash_files': '将清单中这些文件一起移入废纸篓，本次只确认一次，不永久删除。',
                    'computer_run_project': '运行已有PyCharm配置；项目代码可能写文件或访问网络。'}.get(body['tool'], '')
            if body['tool'] in ('computer_trash_file', 'computer_trash_files'):
                binding = json.loads(arguments['binding'])
                items = binding.get('items', [arguments])
                total = sum(json.loads(item['binding'])['source']['stat'][2] for item in items)
                risk += '\n本批 ' + str(len(items)) + ' 个普通文件，共 ' + str(total) + ' 字节；超限不自动拆批。'
                risk += '\n如需恢复，请从废纸篓手动移回原位置。'
            if body['tool'] == 'computer_run_project':
                risk += ('\n如明确选择“以后允许此配置运行”：后续代码继承当前Mac账号权限，可能写文件或访问网络，'
                         '不是沙箱；日常代码修改不撤销授权，配置或解释器变化需重新确认。'
                         '\n核对以上风险后，可单独回复“以后允许此配置运行”，或单独发送：\n/agent computer allow ' + body['approval_id']
                         + '\n取消这项任务：\n/agent task-cancel ' + event['task'])
            return (prefix + risk + '\n实际动作需要确认，四分钟内仅授权本次调用。\n工具：' + body['tool']
                    + '\n参数：' + json.dumps(visible, ensure_ascii=False)
                    + '\n动作摘要：' + body['digest'] + '\n审批ID：' + body['approval_id']
                    + '\n当前只有这一项待确认时，直接回复“同意”或“拒绝”即可。'
                    + '\n多项待确认时，同意请单独发送下一行：\n/agent approve ' + body['approval_id']
                    + '\n拒绝请单独发送下一行：\n/agent deny ' + body['approval_id'])
        state = body.get('state', 'uncertain')
        if event['kind'] == 'cancel-request' and state == 'running':
            return '取消请求已受理，尚未确认停止。\n查询：/agent tasks ' + event['task']
        descriptions = {'verified': '已完成并有检查证据', 'process-ended': '执行进程已结束，尚不等于目标已验证',
                        'denied': '工具未获授权，未进入实际动作', 'cancelled': '执行器已停止，不撤销已发生的副作用',
                        'uncertain': '结果未知，不会自动重跑，执行通道已隔离', 'failed': '执行前检查未通过',
                        'queued': '任务已排队，尚未进入实际动作',
                        'awaiting_confirmation': '等待微信确认，尚未启动任何执行工具',
                        'running': '执行器运行中，可能仍在等待审批，不代表动作体已进入'}
        result = body.get('result') or {}
        if state == 'cancelled' and result.get('evidence') == 'cancelled_before_execution':
            return (prefix if details else '') + '已取消，未启动执行。'
        if state == 'denied' and result.get('reason') == 'user_denied' and result.get('evidence') == 'tool_body_not_entered':
            return (prefix if details else '') + '用户主动拒绝，本次操作未执行。'
        if result.get('evidence') == 'application_open_request_only':
            return '已向 PyCharm 请求打开项目“' + result.get('project', '') + '”，尚未运行项目。'
        if result.get('evidence') == 'pycharm_exact_run_menu_requested':
            return ((prefix if details else '') + '已向 PyCharm 的“' + result.get('project', '') + '”项目发起运行“'
                    + result.get('configuration', '') + '”；尚未验证程序运行结果。')
        if result.get('evidence') == 'pycharm_run_not_confirmed':
            if result.get('ui_code') == 'UI_BLOCKED':
                return 'PyCharm 配置编辑器或其他弹窗阻挡，未点击运行。没有自动重试。'
            return '未能确认 PyCharm 已发起运行，请检查项目窗口、当前运行配置及 macOS 自动化/辅助功能权限。没有自动重试。'
        if result.get('evidence') == 'new_image_copy_original_unchanged':
            return '图片副本已生成，原图保持不变。\n' + str(result.get('path', ''))
        if state == 'process-ended' and result.get('evidence') == 'trash_no_move_host_reconciled':
            return '已核对：那次操作没有移动文件，也没有自动重试。'
        if state == 'uncertain' and result.get('evidence') == 'trash_stopped_with_progress':
            def show(paths):
                return '\n' + '\n'.join('· ' + cls._trash_display_path(path) for path in paths) if paths else '无'
            return ((prefix if details else '') + '操作已停止，不会自动重试；暂不能执行新的电脑动作。'
                    + '\n已核对移入废纸篓：' + show(result['moved'])
                    + '\n需要核查：' + cls._trash_display_path(result['needs_check'])
                    + '\n本次未尝试：' + show(result['not_attempted']))
        if state == 'verified' and result.get('evidence') in ('moved_to_trash_content_verified', 'batch_moved_to_trash_content_verified'):
            count = result.get('count') if result['evidence'] == 'batch_moved_to_trash_content_verified' else 1
            text = f'已移入废纸篓：{count} 个文件。'
            if details:
                files = result.get('files', [result])
                text += ''.join('\n· ' + cls._trash_display_path(item['path']) for item in files if item.get('path'))
                if result.get('staged_for_system_trash') is True:
                    text += '\n如需恢复，请从废纸篓手动移回原位置。'
            return text
        description = descriptions.get(state, state)
        if state == 'denied':
            description = {'user_denied': '用户主动拒绝，未进入实际动作',
                           'approval_expired': '审批已过期，未进入实际动作',
                           'approval_revoked': '审批已撤销，未进入实际动作',
                           'approval_unavailable': '审批通道不可用，未进入实际动作',
                           'approval_not_consumed': '授权未消费，未进入实际动作',
                           'boundary_denied': '执行边界未放行，未进入实际动作'}.get(result.get('reason'), description)
        evidence = {key: result[key] for key in ('evidence', 'path', 'sha256', 'exit_code') if key in result}
        successor = body.get('successor_task_id')
        renewal = ''
        if details and isinstance(successor, str) and re.fullmatch('[a-f0-9]{32}', successor):
            renewal = '\n续办任务：/agent tasks ' + successor
        elif (details and body.get('tool') == 'computer_run_project' and state == 'denied'
              and result.get('reason') == 'approval_expired' and result.get('evidence') == 'tool_body_not_entered'):
            renewal = '\n如需重新申请审批，单独发送：\n/agent task-renew ' + event['task']
        return prefix + description + ('\n' + json.dumps(evidence, ensure_ascii=False) if evidence else '') + renewal

    async def _agent_short_decision(self, event, text):
        if not AGENT_TASKS or text not in ('同意', '确认', '确定', '拒绝', '以后允许此配置运行'):
            return False
        status, data = await self._control(event, {'op': 'agent.approvals'})
        if status != 200 or data.get('ok') is not True:
            await self._agent_local(event, '暂时无法核对待确认操作，没有执行。请稍后查询。')
            return True
        pending = [item for item in data.get('approvals', []) if item.get('state') == 'pending']
        sender, channel = str(event.get_sender_id()), event.unified_msg_origin
        with self._agent_db() as db:
            prompts = [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM agent_task_outbox WHERE sender=? AND channel=? AND state='api_returned'",
                (sender, channel))]
        shown = {item['body']['approval_id']: item for item in prompts if item.get('kind') == 'approval'}
        if not pending:
            if any(item['body'].get('expires', 0) > time.time() - 600 for item in shown.values()):
                await self._agent_local(event, '刚才的确认已处理或过期，没有重复执行。请查询原任务。')
                return True
            return False
        if len(pending) != 1:
            await self._agent_local(event, '有多项操作待确认，这次没有执行。发「/agent approvals」查看并选择。')
            return True
        approval = pending[0]
        prompt = shown.get(approval.get('approval_id'))
        subject = approval.get('subject') or {}
        remember = text == '以后允许此配置运行'
        with self._agent_db() as db:
            context = db.execute('SELECT shown_event FROM agent_confirmation_context WHERE sender=? AND channel=?',
                                 (sender, channel)).fetchone()
        detail_key = 'detail:' + approval.get('approval_id', '')
        shown_detail = bool(context and context['shown_event'] == detail_key
                            and approval.get('tool') == 'computer_run_project' and approval.get('details_shown') is True)
        if remember and not shown_detail:
            await self._agent_local(event, '请先查看本次审批详情与完整长期授权风险，再单独决定。没有执行。\n/agent approvals '
                                    + approval.get('approval_id', ''))
            return True
        shown_short = bool(prompt and prompt.get('conversation') == subject.get('conversation')
                and context and context['shown_event'] == prompt.get('id')
                and prompt.get('project') == subject.get('project') and prompt.get('sender') == sender
                and prompt.get('task') == subject.get('attempt') and prompt.get('channel') == channel
                and prompt['body'].get('digest') == approval.get('digest')
                and prompt['body'].get('arguments') == approval.get('arguments'))
        if (not (shown_detail or shown_short) or subject.get('sender') != sender or subject.get('channel') != channel
                or type(approval.get('expires')) not in (int, float) or approval['expires'] <= time.time()):
            await self._agent_local(event, '没有匹配到已发送且仍有效的操作确认，没有执行。请先查看原操作详情。')
            return True
        delivery, _ = self._agent_delivery(event, text, 'agent-control')
        with self._agent_db() as db:
            claim = db.execute("UPDATE agent_confirmation_context SET delivery=? WHERE sender=? AND channel=? "
                               "AND shown_event=? AND delivery IN ('',?)",
                               (delivery, sender, channel, detail_key if shown_detail else prompt['id'], delivery))
            claimed = claim.rowcount == 1
        if not claimed:
            await self._agent_local(event, '这项操作已有确认正在处理，没有重复提交。')
            return True
        allow = text != '拒绝'
        status, result = await self._control(event, {'op': 'agent.computer.allow' if remember else 'agent.approve' if allow else 'agent.deny',
            'approval_id': approval['approval_id'], 'delivery_id': delivery})
        if status == 200 and result.get('ok') is True:
            terminal = self._denial_notice_key(result, sender, channel, approval['approval_id']) if not allow else None
            if terminal:
                await self._agent_local(event, '已拒绝，本次操作未执行。', terminal=terminal)
            elif remember and result.get('state') == 'approved':
                await self._agent_local(event, '已记录此配置的长期运行授权。可发「查看电脑运行授权」核对；本次运行结果另行通知。')
            elif approval.get('tool') in ('computer_trash_file', 'computer_trash_files'):
                await self._agent_local(event, '确认已收到，结果以完成通知为准。' if allow else '已拒绝，本次操作未执行。')
            else:
                await self._agent_local(event, '已同意本次操作，等待执行结果。' if allow else '已拒绝本次操作。')
        else:
            await self._agent_local(event, '确认未成功，操作可能已处理或过期；没有新增或重试任务。')
        return True

    async def _agent_task_tick(self):
        with self._agent_db() as db:
            sources = [dict(row) for row in db.execute('SELECT * FROM agent_task_sources LIMIT 50')]
        for source in sources:
            sender, channel = source['sender'], source['channel']
            if not self._agent_allowed(sender, channel):
                continue
            event_source = type('AgentSource', (), {'get_sender_id': lambda self, value=sender: value,
                                                   'unified_msg_origin': channel})()
            try:
                status, data = await self._control(event_source, {'op': 'agent.events', 'after': str(source['cursor'])})
            except Exception:
                continue
            if status != 200 or data.get('ok') is not True or not isinstance(data.get('events'), list):
                continue
            events = data['events']
            if any(event.get('sender') != sender or event.get('channel') != channel
                   or type(event.get('seq')) is not int or event['seq'] <= source['cursor'] for event in events):
                continue
            with self._agent_db() as db:
                for event in events:
                    state = 'pending' if event['kind'] in ('approval', 'terminal') else 'skipped'
                    db.execute('INSERT OR IGNORE INTO agent_task_outbox VALUES (?,?,?,?,?)',
                               (event['id'], sender, channel, json.dumps(event, ensure_ascii=False), state))
                if events:
                    db.execute('UPDATE agent_task_sources SET cursor=max(cursor,?) WHERE sender=? AND channel=?',
                               (max(event['seq'] for event in events), sender, channel))
        with self._agent_db() as db:
            pending = [dict(row) for row in db.execute("SELECT * FROM agent_task_outbox WHERE state='pending' LIMIT 50")]
        for row in pending:
            if not self._agent_allowed(row['sender'], row['channel']):
                continue
            event = json.loads(row['payload'])
            terminal = self._task_terminal_key(event) if event['kind'] == 'terminal' else None
            key = (row['sender'], row['channel'], terminal)
            with self._agent_db() as db:
                db.execute("INSERT OR IGNORE INTO agent_confirmation_context VALUES (?,?,0,'','')", (row['sender'], row['channel']))
                epoch = db.execute('SELECT epoch FROM agent_confirmation_context WHERE sender=? AND channel=?',
                                   (row['sender'], row['channel'])).fetchone()[0]
                claim = db.execute("UPDATE agent_task_outbox SET state='sending' WHERE id=? AND state='pending'", (row['id'],))
                if claim.rowcount != 1:
                    continue
                if event['kind'] == 'approval':
                    expires = event['body'].get('expires')
                    closed = db.execute("SELECT 1 FROM agent_task_outbox WHERE sender=? AND channel=? "
                                        "AND json_extract(payload,'$.task')=? AND json_extract(payload,'$.conversation')=? "
                                        "AND json_extract(payload,'$.project')=? AND json_extract(payload,'$.kind')='terminal' LIMIT 1",
                                        (*key[:2], event['task'], event['conversation'], event['project'])).fetchone()
                    if closed or type(expires) in (int, float) and expires <= time.time():
                        db.execute("UPDATE agent_task_outbox SET state='obsolete' WHERE id=?", (row['id'],))
                        continue
                if terminal and not self._claim_terminal(db, key):
                    db.execute("UPDATE agent_task_outbox SET state='coalesced' WHERE id=?", (row['id'],))
                    continue
            state = 'unknown'
            try:
                if self._agent_allowed(row['sender'], row['channel']):
                    returned = await asyncio.wait_for(self._send_notification(row['channel'], self._task_event_text(event)), timeout=15)
                    state = 'api_returned' if returned else 'unknown'
            except BaseException as error:
                with self._agent_db() as db:
                    db.execute("UPDATE agent_task_outbox SET state='unknown' WHERE id=?", (row['id'],))
                    if terminal:
                        db.execute("UPDATE agent_outbox SET state='unknown' WHERE sender=? AND channel=? AND delivery=?", key)
                if isinstance(error, asyncio.CancelledError):
                    raise
                continue
            with self._agent_db() as db:
                db.execute('UPDATE agent_task_outbox SET state=? WHERE id=?', (state, row['id']))
                if terminal:
                    db.execute('UPDATE agent_outbox SET state=? WHERE sender=? AND channel=? AND delivery=?', (state, *key))
                if state == 'api_returned':
                    db.execute("UPDATE agent_confirmation_context SET shown_event=?,delivery='' "
                               "WHERE sender=? AND channel=? AND epoch=?",
                               (event['id'] if event['kind'] == 'approval' else '', row['sender'], row['channel'], epoch))

    async def _agent_local(self, event, text, terminal=None, strict_api=False):
        sender, channel = str(event.get_sender_id()), event.unified_msg_origin
        if not self._agent_allowed(sender, channel):
            return
        raw = getattr(event.message_obj, 'raw_message', None)
        mid = (raw.get('message_id') or raw.get('msg_id')) if isinstance(raw, dict) else None
        mid = mid or getattr(event.message_obj, 'message_id', '')
        delivery = terminal or 'local-' + _fingerprint([sender, channel, str(mid)])[:32]
        key = (sender, channel, delivery)
        with self._agent_db() as db:
            if terminal:
                if not self._claim_terminal(db, key):
                    return
            else:
                db.execute("INSERT OR IGNORE INTO agent_outbox VALUES (?,?,?,NULL,'pending',?)", (*key, time.time()))
                claim = db.execute("UPDATE agent_outbox SET state='sending' WHERE sender=? AND channel=? AND delivery=? AND state='pending'", key)
                if claim.rowcount != 1:
                    return
        state = 'blocked'
        if self._agent_allowed(sender, channel):
            try:
                if strict_api:
                    state, _, _, _ = await asyncio.wait_for(self._reminder_adapter_result(channel, str(text)), timeout=15)
                else:
                    returned = await asyncio.wait_for(self._send_notification(channel, str(text)), timeout=15)
                    state = 'api_returned' if returned else 'unknown'
            except BaseException as exc:
                with self._agent_db() as db:
                    db.execute("UPDATE agent_outbox SET state='unknown' WHERE sender=? AND channel=? AND delivery=?", key)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return
        with self._agent_db() as db:
            db.execute('UPDATE agent_outbox SET state=? WHERE sender=? AND channel=? AND delivery=?', (state, *key))
        return state

    async def _send_run_risk_details(self, event, data, text):
        sender, channel = str(event.get_sender_id()), event.unified_msg_origin
        subject = data['subject']
        if (subject.get('sender') != sender or subject.get('channel') != channel or len(text.encode()) > 2400
                or type(data.get('expires')) not in (int, float) or data['expires'] <= time.time()):
            await self._agent_local(event, '无法完整核对或展示长期风险，不接受长期授权。')
            return
        with self._agent_db() as db:
            found = db.execute('SELECT epoch FROM agent_confirmation_context WHERE sender=? AND channel=?', (sender, channel)).fetchone()
        if not found or await self._agent_local(event, text, strict_api=True) != 'api_returned':
            return
        status, result = await self._control(event, {'op': 'agent.approval.details-shown', 'approval_id': data['approval_id'],
                                                    'digest': data['digest']})
        if status == 200 and result.get('ok') is True:
            with self._agent_db() as db:
                db.execute("UPDATE agent_confirmation_context SET shown_event=?,delivery='' WHERE sender=? AND channel=? AND epoch=?",
                           ('detail:' + data['approval_id'], sender, channel, found['epoch']))

    @filter.regex(r'(?s)^.*$', priority=100)
    async def agent_message(self, event: AstrMessageEvent):
        sender, channel = str(event.get_sender_id()), event.unified_msg_origin
        if not self._agent_allowed(sender, channel):
            return
        if not callable(getattr(event, 'is_private_chat', None)) or not event.is_private_chat():
            return
        text = event.get_message_str().strip()
        # Accept an exact copy of the old notification's labelled command,
        # never a command embedded in prose, a quote or a conflicting label.
        copied = re.fullmatch(r'(同意|拒绝)[：:]\s*(/agent\s+(approve|deny)\s+[0-9a-f]{32})', text)
        if copied and {'同意': 'approve', '拒绝': 'deny'}[copied[1]] == copied[3]:
            text = copied[2]
        # AstrBot's waking stage removes the configured '/' prefix before
        # filters run. Both forms must stay out of the ordinary model lane.
        if re.match(r'^/?mac(?:\s|$)', text) or re.fullmatch(r'确认\s+[0-9a-zA-Z]{6,}', text):
            return
        if re.match(r'^agent(?:\s|$)', text):
            text = '/' + text
        # Stop AstrBot's ordinary model path BEFORE network calls, including failures.
        event.stop_event()
        delivery = None
        try:
            if text not in ('同意', '确认', '确定', '拒绝', '以后允许此配置运行'):
                self._advance_confirmation(sender, channel)
            components = getattr(event.message_obj, 'message', [])
            if not text or not components or any(type(part).__name__ != 'Plain' for part in components):
                await self._agent_local(event, '当前统一入口仅支持文字，图片和语音暂不处理。')
                return
            if await self._agent_short_decision(event, text):
                return
            if text in ('查看电脑运行授权', '查看电脑长期授权', '查看运行权限'):
                text = '/agent computer permissions'
            revoke = re.fullmatch(r'撤销(?:电脑运行授权|电脑长期授权|运行权限)\s*([0-9a-f]{32})', text)
            if revoke:
                text = '/agent computer revoke ' + revoke[1]
            if text.startswith('/agent'):
                parts = text.split()
                terminal = None
                if parts == ['/agent', 'computer', 'permissions']:
                    status, data = await self._control(event, {'op': 'agent.computer.permissions'})
                elif parts[:3] in (['/agent', 'computer', 'revoke'], ['/agent', 'computer', 'allow']) and len(parts) == 4:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    operation = parts[2]
                    status, data = await self._control(event, {'op': 'agent.computer.' + operation,
                        'permission_id' if operation == 'revoke' else 'approval_id': parts[3], 'delivery_id': delivery})
                elif parts[:2] == ['/agent', 'reminders'] and len(parts) <= 3:
                    result = self._reminders().request(sender, channel, uuid.uuid4().hex,
                        'reminder_get' if len(parts) == 3 else 'reminder_list',
                        {'reminder_id': parts[2]} if len(parts) == 3 else {})
                    await self._agent_local(event, self._reminder_reply(result))
                    return
                elif parts[:2] == ['/agent', 'workfiles']:
                    if not WORKFILES:
                        await self._agent_local(event, '服务器文件区未启用。')
                        return
                    match = re.fullmatch(r'/agent workfiles (preview|confirm|status) ([a-f0-9]{32})', text)
                    if not match:
                        await self._agent_local(event, '查询：/agent workfiles status <ID>；完整预览：/agent workfiles preview <ID>。')
                        return
                    op, identifier = match.groups()
                    if op == 'preview':
                        if not await self._workfile_preview(event, identifier):
                            await self._agent_local(event, '完整预览未能核实，不更新文件。')
                        return
                    payload = {'op': 'agent.workfiles.' + op, 'operation_id': identifier}
                    if op == 'confirm':
                        delivery, _ = self._agent_delivery(event, text, 'workfiles-control')
                        payload['proof'] = delivery
                    _, data = await self._control(event, payload)
                    await self._agent_local(event, self._workfile_status(data))
                    return
                elif parts[:2] == ['/agent', 'remind'] and len(parts) == 4 and parts[2] in ('confirm', 'cancel'):
                    delivery, _ = self._agent_delivery(event, text, 'reminder-control')
                    result = self._reminders().request(sender, channel, 'control-' + delivery,
                                                       'reminder_' + parts[2], {'reminder_id': parts[3]})
                    await self._agent_local(event, self._reminder_reply(result))
                    return
                elif parts == ['/agent', 'projects']:
                    status, data = await self._control(event, {'op': 'agent.projects'})
                elif parts[:2] == ['/agent', 'use'] and len(parts) == 3:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.use', 'project': parts[2], 'delivery_id': delivery})
                elif parts == ['/agent', 'new']:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.new', 'delivery_id': delivery})
                elif parts in (['/agent', 'memory'], ['/agent', 'persona']):
                    status, data = await self._control(event, {'op': 'agent.' + parts[1]})
                elif parts == ['/agent', 'preference']:
                    status, data = await self._control(event, {'op': 'agent.memory'})
                elif parts == ['/agent', 'personality']:
                    status, data = await self._control(event, {'op': 'agent.personality'})
                elif parts[:2] == ['/agent', 'personality'] and len(parts) == 3 and parts[2] in ('on', 'off'):
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.personality.' + parts[2], 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'personality', 'autonomy'] and len(parts) == 4 and parts[3] in ('on', 'off'):
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.personality.autonomy.' + parts[3], 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'personality', 'set'] and len(parts) >= 4:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.personality.set', 'value': ' '.join(parts[3:]), 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'personality', 'edit'] and len(parts) >= 5:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.personality.set', 'memory_id': parts[3],
                                                            'value': ' '.join(parts[4:]), 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'personality', 'forget'] and len(parts) == 4:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.personality.forget', 'memory_id': parts[3], 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'personality', 'undo'] and len(parts) == 4:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.personality.undo', 'memory_id': parts[3], 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'preference', 'set'] and len(parts) >= 5:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.preference.set', 'category': parts[3],
                                                            'value': ' '.join(parts[4:]), 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'preference', 'confirm'] and len(parts) == 4:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.preference.confirm', 'draft_id': parts[3], 'delivery_id': delivery})
                elif parts == ['/agent', 'persona', 'reset']:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.persona.reset', 'delivery_id': delivery})
                elif parts[:3] == ['/agent', 'persona', 'name'] and len(parts) >= 4:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.persona.set', 'name': ' '.join(parts[3:]), 'delivery_id': delivery})
                elif parts[:2] == ['/agent', 'memory'] and len(parts) == 3 and parts[2] in ('on', 'off'):
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.memory.' + parts[2], 'delivery_id': delivery})
                elif parts[:2] == ['/agent', 'forget'] and len(parts) == 3:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.forget', 'memory_id': parts[2], 'delivery_id': delivery})
                elif parts[:2] == ['/agent', 'status'] and len(parts) <= 3:
                    status, data = await self._control(event, {'op': 'agent.status', **({'message_id': parts[2]} if len(parts) == 3 else {})})
                elif parts[:2] == ['/agent', 'cancel'] and len(parts) == 3:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.cancel', 'message_id': parts[2], 'delivery_id': delivery})
                elif parts[:2] in (['/agent', 'tasks'], ['/agent', 'approvals']) and len(parts) <= 3:
                    field = 'task_id' if parts[1] == 'tasks' else 'approval_id'
                    if field == 'task_id' and len(parts) == 3 and not re.fullmatch('[a-f0-9]{32}', parts[2]):
                        await self._agent_local(event, '请使用完整后台任务号，不使用提醒的请求编号。')
                        return
                    status, data = await self._control(event, {'op': 'agent.' + parts[1], **({field: parts[2]} if len(parts) == 3 else {})})
                elif parts[:2] == ['/agent', 'task-renew']:
                    match = re.fullmatch(r'/agent task-renew ([a-f0-9]{32})', text)
                    if not AGENT_TASKS or not match:
                        await self._agent_local(event, '续办须单独发送 /agent task-renew <完整后台任务号>；仅限已核实过期且未执行的 PyCharm 请求。')
                        return
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    status, data = await self._control(event, {'op': 'agent.task.renew', 'task_id': match[1], 'delivery_id': delivery})
                    if status == 200 and data.get('ok') is True and data.get('renewed_from') == match[1]:
                        await self._agent_local(event, '续办任务已登记；不会复活旧审批，须通过新任务的独立审批。\n/agent tasks ' + data['task_id'])
                    elif data.get('code') == 'PROJECT_CHANGED':
                        await self._agent_local(event, '项目或运行配置已变化。请先核对目标和配置；这次没有重新申请。')
                    elif data.get('code') in ('APPROVAL_DENIED', 'NOT_FOUND', 'WRITES_DISABLED'):
                        await self._agent_local(event, '未核实为当前会话内已过期且从未启动的 PyCharm 请求，没有重新申请。')
                    else:
                        await self._agent_local(event, '目前查不实续办结果，不会自动重试。请查询原任务。\n/agent tasks ' + match[1])
                    return
                elif parts[:2] == ['/agent', 'task-cancel'] and (len(parts) != 3 or re.search('[<>《》〈〉＠@]', parts[2])):
                    await self._agent_local(event, '取消请只复制确认卡上的完整命令，不要加尖括号、项目名或审批编号。')
                    return
                elif parts[:2] in (['/agent', 'approve'], ['/agent', 'deny'], ['/agent', 'task-cancel']) and len(parts) == 3:
                    delivery, _ = self._agent_delivery(event, text, 'agent-control')
                    cancel_task = parts[1] == 'task-cancel'
                    status, data = await self._control(event, {'op': 'agent.task.cancel' if cancel_task else 'agent.' + parts[1],
                                                              'task_id' if cancel_task else 'approval_id': parts[2], 'delivery_id': delivery})
                else:
                    await self._agent_local(event, '用法：/agent new；/agent status [消息ID]；/agent cancel <消息ID>；/agent memory [on|off]；/agent forget <偏好ID>；/agent persona。'
                                            + '\n显式偏好：/agent preference；/agent preference set <类别> <值>；/agent preference confirm <ID>；/agent persona reset。'
                                            + '\n性格：/agent personality [on|off]；/agent personality set <描述>；/agent personality edit <ID> <描述>；/agent personality forget <ID>。'
                                            + '\n自主命名/调整性格：/agent personality autonomy on|off；用户指定名字会冻结自主改名。'
                                            + '\n撤销自主变化：/agent personality undo <变化编号>；有后续纠正时拒绝覆盖。'
                                            + ('\n提醒：/agent reminders [ID]；/agent remind confirm <ID>；/agent remind cancel <ID>。' if PERSONAL_SERVICES else '')
                                            + ('后台：/agent tasks [ID]；/agent task-cancel <ID>；/agent approvals [ID]；/agent approve <ID>；/agent deny <ID>。'
                                               if AGENT_TASKS else '当前后台动作未启用。'))
                    return
                if parts[:2] == ['/agent', 'tasks'] and (status != 200 or data.get('ok') is not True):
                    if data.get('code') == 'NOT_FOUND':
                        reply = '当前来源、项目或会话中没有找到对应任务。'
                    else:
                        reply = '目前查不实 Mac 的任务状态；没有据此判断是否存在或执行。'
                elif parts[:3] == ['/agent', 'computer', 'allow'] and data.get('code') == 'APPROVAL_DENIED':
                    reply = '长期授权未受理。请先查看本次待审批任务的完整风险，再单独决定；没有执行。'
                elif data.get('permissions') is not None:
                    reply = '\n'.join(item['permission_id'] + ' ' + item['project_path'] + ' / ' + item['configuration']
                                      for item in data['permissions']) or '当前来源没有长期运行授权。'
                    reply += '\n' + data.get('warning', '')
                elif data.get('permission_id'):
                    reply = '长期运行授权已撤销：' + data['permission_id']
                elif data.get('projects') is not None:
                    reply = '当前项目：' + data['current'] + '\n' + '\n'.join(
                        item['name'] + ' 工具目标：' + item['tool_target'] for item in data['projects'])
                elif data.get('current'):
                    reply = '当前项目：' + data['current']
                elif data.get('tasks') is not None:
                    reply = '\n'.join(f"{item['task_id']} {item['state']} @{item['project']}" for item in data['tasks']) or '当前会话没有后台任务。'
                elif data.get('approvals') is not None:
                    reply = '\n'.join(f"{item['approval_id']} {item['state']} {item['tool']}" for item in data['approvals']) or '当前会话没有工具审批。'
                    if data['approvals']:
                        reply += '\n查看某项清单：/agent approvals <审批编号>'
                elif data.get('approval_id'):
                    reply = self._task_event_text({'task': data['subject']['attempt'], 'project': data['subject']['project'],
                                                  'conversation': data['subject']['conversation'], 'kind': 'approval', 'body': data}, details=True)
                    if data['state'] != 'pending':
                        reply = f"审批 {data['approval_id']}：{data['state']}，仅限该动作；执行结果请查 /agent tasks {data['subject']['attempt']}。"
                    elif (status == 200 and data.get('ok') is True and len(parts) == 3 and parts[:2] == ['/agent', 'approvals']
                          and parts[2] == data['approval_id'] and data['tool'] == 'computer_run_project'):
                        await self._send_run_risk_details(event, data, reply)
                        return
                    if status == 200 and parts[:2] == ['/agent', 'deny']:
                        terminal = self._denial_notice_key(data, sender, channel, parts[2])
                        if terminal:
                            reply = '已拒绝，本次操作未执行。'
                    if status == 200 and data.get('ok') is True and data['state'] == 'approved' and parts[:3] == ['/agent', 'computer', 'allow']:
                        reply = '已记录此配置的长期运行授权。可发「查看电脑运行授权」核对；本次运行结果另行通知。'
                elif data.get('task_id'):
                    kind = ('cancel-request' if parts[:2] == ['/agent', 'task-cancel']
                            and status == 200 and data.get('ok') is True else 'snapshot')
                    task_event = {'task': data['task_id'], 'project': data['project'],
                                  'conversation': data['conversation'], 'kind': kind, 'body': data}
                    if kind == 'cancel-request' and data['task_id'] == parts[2]:
                        terminal = self._task_terminal_key(task_event)
                    reply = self._task_event_text(task_event, details=not terminal)
                elif data.get('personality') is not None and data.get('preferences') is None:
                    reply = data.get('display') or data['personality']['display']
                    if data.get('message'):
                        reply += '\n' + data['message']
                elif data.get('preferences') is not None:
                    reply = data.get('display') or (data['core']['name'] + '；自动学习：' + ('开' if data['learning'] else '关')
                             + '\n' + ('\n'.join(f"{item['id']} {item['category']}={item['value']}" for item in data['preferences']) or '暂无有效长期偏好。'))
                    if data.get('message'):
                        reply += '\n' + data['message']
                elif data.get('messages') is not None:
                    reply = '\n'.join(f"{item['message_id']} {item['state']} @{item['project']}" for item in data['messages']) or '暂无对话记录。'
                elif data.get('state') in ('failed', 'uncertain', 'cancelled') and data.get('message_id'):
                    reply = self._agent_failure_text(data)
                else:
                    reply = data.get('reply') or data.get('message') or data.get('state') or str(data.get('error', {}).get('message', status))
                if terminal:
                    await self._agent_local(event, reply, terminal=terminal)
                else:
                    await self._agent_local(event, reply)
                return
            raw = getattr(event.message_obj, 'raw_message', None)
            if not isinstance(raw, dict) or not (raw.get('message_id') or raw.get('msg_id')):
                await self._agent_local(event, '缺少稳定消息编号，本次未调用模型；请检查适配器消息标识。')
                return
            delivery, _ = self._agent_delivery(event, text, 'agent-chat')
            with self._agent_db() as db:
                db.execute("INSERT OR IGNORE INTO agent_outbox VALUES (?,?,?,NULL,'watch',?)", (sender, channel, delivery, time.time()))
                if AGENT_TASKS:
                    db.execute('INSERT OR IGNORE INTO agent_task_sources VALUES (?,?,0)', (sender, channel))
                if PERSONAL_SERVICES:
                    db.execute('INSERT OR IGNORE INTO agent_service_sources VALUES (?,?)', (sender, channel))
            self._agent_evidence(sender, channel, delivery, 'calling', 'CALL_INTENT')
            try:
                status, data = await self._request(event, MESSAGES_URL, {'delivery_id': delivery, 'text': text})
            except Exception:
                self._agent_evidence(sender, channel, delivery, 'accept_unknown', 'TRANSPORT_UNKNOWN')
                await self._agent_local(event, '连接中断，消息是否受理还不能确认，我不会自动重发。'
                                        + self._agent_diagnostic_text({}, code='TRANSPORT_UNKNOWN', delivery=delivery))
                return
            if data.get('message_id'):
                self._agent_evidence(sender, channel, delivery, 'accepted', 'ACCEPTED', data['message_id'])
                with self._agent_db() as db:
                    db.execute('UPDATE agent_outbox SET message_id=? WHERE sender=? AND channel=? AND delivery=?', (data['message_id'], sender, channel, delivery))
                await self._agent_tick()
            else:
                error = data.get('error')
                code = error.get('code') if isinstance(error, dict) else data.get('code')
                state = ('not_accepted' if code == 'NOT_ACCEPTED' else
                         'accept_unknown' if code in (None, 'ACCEPT_UNKNOWN', 'RESULT_UNKNOWN') else 'rejected')
                self._agent_evidence(sender, channel, delivery, state, code)
                if code == 'SESSION_UNCERTAIN':
                    reply = ('这条消息没有受理，因为上一条是否完成还不能确认。不会自动重发；'
                             '可用 /agent status 查询、/agent cancel <消息ID> 取消，或 /agent new 明确开启新会话。')
                elif state == 'not_accepted':
                    reply = '连接未建立，这条消息没有受理，也没有调用模型。'
                elif state == 'rejected':
                    reply = '这条消息被入口拒绝，没有交给模型。可用 /agent status 查询。'
                else:
                    reply = '消息是否受理还不能确认，我不会自动重发。可用 /agent status 查询，或 /agent new 明确开启新会话。'
                await self._agent_local(event, reply + self._agent_diagnostic_text(data, code=code, delivery=delivery))
        except ReminderError as exc:
            await self._agent_local(event, str(exc))
        except Exception:
            await self._agent_local(event, 'DSH 对话入口暂不可用，不会自动切换模型或新建任务。请查询原消息状态。'
                                    + self._agent_diagnostic_text({}, code='ENTRY_ERROR', delivery=delivery))

    @staticmethod
    def _reminder_reply(result):
        if not result.get('ok'):
            return str(result.get('error', '提醒操作未确认。'))
        rows = result.get('reminders', [result['reminder']] if 'reminder' in result else [])
        states = {'active': '已设置，尚未发送', 'sending': '已到点认领，正在尝试发送',
                  'api_returned': '微信发送 API 返回成功', 'api_error': '已到点尝试，微信接口报错',
                  'unknown': '已到点认领，发送结果未知', 'blocked': '已到点认领，来源授权或通道不可用，未调用发送',
                  'expired': '已过期', 'draft': '草稿，尚未设置', 'applied': '草稿已应用', 'cancelled': '已取消'}
        text = '\n'.join(f"{row['id']} {states.get(row['state'], row['state'])}\n{row['absolute_time']} [{row['timezone']}]\n{row['content']}"
                         + (' [内容预览截断，完整内容请查详情]' if row.get('content_truncated') else '') for row in rows)
        if len(rows) == 1 and rows[0].get('dispatch'):
            dispatch = rows[0]['dispatch']
            if type(dispatch.get('ret')) is int and type(dispatch.get('errcode')) is int:
                text += f"\nret={dispatch['ret']}，errcode={dispatch['errcode']}（不据此猜测原因）"
            if dispatch.get('category') == 'timeout':
                text += '\n发送等待超时。'
        return (result.get('message', '') + '\n' + (text or '当前来源没有提醒。')
                + ('\n列表已截断，可用 /agent reminders <完整ID> 查详情。' if result.get('truncated') else '')
                + ('\n原操作收据，当前状态可重新查询。' if result.get('evidence') else '')
                + ('\n发送 API 返回不等于手机收到。' if any(row['state'] in ('sending', 'unknown', 'api_returned', 'api_error') for row in rows) else '')).strip()
    @staticmethod
    def _excerpt(text):
        text = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----", "[密钥已隐藏]", str(text))
        text = re.sub(r"```[\s\S]*?(?:```|$)", "[代码已省略]", text)
        text = re.sub(r"(?i)((?:password|passwd|token|secret|api[_-]?key)\s*[=:]\s*)\S+", r"\1[已隐藏]", text)
        text = re.sub(r"(?i)\bBearer\s+\S+|sk-[A-Za-z0-9_-]{12,}", "[凭据已隐藏]", text)
        text = re.sub(r"(?<!\w)/(?:[^\s，。；<>]+)", "[路径已隐藏]", text)
        lines = [line for line in text.splitlines() if not re.search(
            r"(?i)(?:^\s*[$>#]|\b(?:sudo|ssh|scp|curl|wget|rm|mv|cp|chmod|chown|git|python\d*|node|bash|sh|launchctl|docker|npm|pip)\s|[|;&`])", line)]
        return "\n".join(lines).strip()[:300] or "结果摘要已省略，请查询详情。"

    @staticmethod
    def _record_event(db, event):
        db.execute("INSERT OR IGNORE INTO notifications(event_id,job_id,attempt_id,sender,channel,status,created_at,first_seen_at) "
                   "VALUES (?,?,?,?,?,?,?,?)", tuple(event[k] for k in (
                       "event_id", "job_id", "attempt_id", "sender", "channel", "status", "created_at")) + (time.time(),))

    async def _send_notification(self, channel, text):
        from astrbot.core.message.message_event_result import MessageChain
        from astrbot.api.message_components import Plain
        return await self.context.send_message(channel, MessageChain(chain=[Plain(text)]))

    async def _deliver_event(self, event, result):
        with self._notification_db() as db:
            self._record_event(db, event)
            row = db.execute("SELECT * FROM notifications WHERE event_id=?", (event['event_id'],)).fetchone()
        if row['state'] not in ('pending', 'retry') or row['next_at'] > time.time():
            return
        if time.time() - row['first_seen_at'] >= 86400:
            with self._notification_db() as db:
                db.execute("UPDATE notifications SET state='expired',reason='retry_budget_expired' WHERE event_id=? AND state IN ('pending','retry')", (event['event_id'],))
            return
        if not self._notification_allowed(event['sender'], event['channel']):
            with self._notification_db() as db:
                db.execute("UPDATE notifications SET state='blocked',reason='source_or_context_unavailable' WHERE event_id=? AND state IN ('pending','retry')", (event['event_id'],))
            return
        try:
            text = (f"事件：{event['event_id']}\n任务：{event['job_id']} 状态：{event['status']}\n"
                    f"耗时：{event.get('elapsed_seconds') or 0:.1f} 秒\n{self._excerpt(result)}\n"
                    "发送 API 状态不代表手机已收到；详情用 /mac status 查询。")
        except Exception:
            # This path is provably before the send API, so delayed retry is safe.
            tries = row['tries'] + 1
            delay = (5, 15, 60)[tries - 1] if tries <= 3 else 300
            with self._notification_db() as db:
                db.execute("UPDATE notifications SET state=?,tries=?,next_at=?,reason='pre_api_failure' WHERE event_id=?",
                           ('expired' if time.time() - row['first_seen_at'] >= 86400 else 'retry', tries, time.time() + delay, event['event_id']))
            return
        # A committed claim precedes any potentially sending call. A crash fails closed.
        with self._notification_db() as db:
            cur = db.execute("UPDATE notifications SET state='sending',claimed_at=? WHERE event_id=? AND state IN ('pending','retry') AND next_at<=?",
                             (time.time(), event['event_id'], time.time()))
            if cur.rowcount != 1:
                return
        if not self._notification_allowed(event['sender'], event['channel']):
            state, reason = 'blocked', 'source_revoked_before_api'
        else:
            try:
                returned = await asyncio.wait_for(self._send_notification(event['channel'], text), timeout=15)
                state, reason = 'api_returned', 'platform_matched' if returned else 'platform_not_found'
            except BaseException as exc:
                with self._notification_db() as db:
                    db.execute("UPDATE notifications SET state='unknown',reason='send_api_exception' WHERE event_id=?", (event['event_id'],))
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return
        with self._notification_db() as db:
            db.execute("UPDATE notifications SET state=?,reason=?,api_returned_at=? WHERE event_id=?",
                       (state, reason, time.time() if state == 'api_returned' else None, event['event_id']))

    async def _notification_tick(self):
        with self._notification_db() as db:
            subscriptions = [dict(r) for r in db.execute("SELECT * FROM subscriptions WHERE state='active'")]
        groups = {}
        for sub in subscriptions:
            groups.setdefault((sub['sender'], sub['channel']), []).append(sub)
        for (sender, channel), subs in groups.items():
            if self._sender_stop is not None and self._sender_stop.is_set():
                return
            if not self._notification_allowed(sender, channel):
                with self._notification_db() as db:
                    db.execute("UPDATE subscriptions SET state='blocked' WHERE sender=? AND channel=?", (sender, channel))
                continue
            class Source:
                unified_msg_origin = channel

                def get_sender_id(self):
                    return sender
            for offset in range(0, len(subs), 50):
                batch = subs[offset:offset + 50]
                status, data = await self._control(Source(), {'op': 'status.batch', 'job_ids': [s['job_id'] for s in batch]})
                jobs = data.get('jobs', []) if status == 200 and data.get('ok') else []
                if data.get('code') == 'NOT_FOUND':
                    # A not-yet-accepted subscription must not hide other accepted jobs.
                    for sub in batch:
                        status, item = await self._control(Source(), {'op': 'status', 'job_id': sub['job_id']})
                        if status == 200 and item.get('job_id'):
                            jobs.append({**item, 'requested_id': sub['job_id']})
                        elif time.time() - sub['subscribed_at'] >= 86400 and item.get('code') == 'NOT_FOUND':
                            with self._notification_db() as db:
                                db.execute("UPDATE subscriptions SET state='unresolved',finished_at=? WHERE sender=? AND channel=? AND job_id=?",
                                           (time.time(), sender, channel, sub['job_id']))
                for job in jobs:
                    sub = next((s for s in batch if s['job_id'] == job.get('requested_id')), None)
                    if sub is None:
                        continue
                    for event in job.get('events', []):
                        if (event.get('sender') != sender or event.get('channel') != channel
                                or event.get('job_id') != job.get('job_id') or sub.get('after_seq') is None
                                or type(event.get('seq')) is not int or event['seq'] <= sub['after_seq']):
                            continue
                        current = (event['attempt_id'] == job.get('attempt_id') or
                                   job.get('attempt_id') is None and event['attempt_id'] == 'pending:' + job['job_id'])
                        result = job.get('message', '') if current else '此尝试结果已由后续执行更新，请本机核查。'
                        await self._deliver_event(event, result)
                    if job.get('status') in ('done', 'failed', 'uncertain', 'cancelled'):
                        with self._notification_db() as db:
                            db.execute("UPDATE subscriptions SET finished_at=COALESCE(finished_at,?) WHERE sender=? AND channel=? AND job_id=?",
                                       (time.time(), sender, channel, sub['job_id']))
        with self._notification_db() as db:
            cutoff = time.time() - 7 * 86400
            db.execute("DELETE FROM notifications WHERE first_seen_at<? AND state NOT IN ('pending','retry','sending')", (cutoff,))
            db.execute("DELETE FROM subscriptions WHERE finished_at<?", (cutoff,))

    async def _notification_loop(self):
        while not self._sender_stop.is_set():
            try:
                await self._notification_tick()
            except Exception:
                # No raw exception/config/result logging. Claimed events remain fail-closed.
                pass
            try:
                await asyncio.wait_for(self._sender_stop.wait(), timeout=5)
            except TimeoutError:
                pass

    def _delivery(self, event, text, project="", new_number=""):
        source = [event.unified_msg_origin, str(event.get_sender_id()),
                  str(getattr(event.message_obj, "self_id", ""))]
        if not source[0] or not source[1]:
            raise ValueError("缺少发送者或会话身份，未下发任务。")
        if new_number:
            return _fingerprint(["new", *source, new_number])[:32], False
        raw = getattr(event.message_obj, "raw_message", None)
        # The adapter's message_obj.message_id can be a random fallback UUID.
        mid = (raw.get("message_id") or raw.get("msg_id")) if isinstance(raw, dict) else None
        if mid:
            return _fingerprint(["delivery", *source, str(mid)])[:32], False
        fingerprint = _fingerprint(["fallback", *source, project, text])
        root = Path(DATA_DIR) if DATA_DIR is not None else Path(star.StarTools.get_data_dir("agentbridge_mac"))
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        path = root / "deliveries.db"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        path.chmod(0o600)
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("CREATE TABLE IF NOT EXISTS deliveries "
                       "(fingerprint TEXT PRIMARY KEY, job_id TEXT NOT NULL, created_at REAL NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            hit = db.execute("SELECT job_id,created_at FROM deliveries WHERE fingerprint=?", (fingerprint,)).fetchone()
            if hit and 0 <= now - hit[1] < 60:
                return hit[0], True
            jid = uuid.uuid4().hex
            db.execute("DELETE FROM deliveries WHERE created_at <= ?", (now - 60,))
            db.execute("INSERT OR REPLACE INTO deliveries VALUES (?,?,?)", (fingerprint, jid, now))
            # Commit before dispatch; persistence failure must never send an execution request.
        return jid, False

    def _headers(self, event, job_id=None, confirm=None, project=None):
        headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                   "X-AgentBridge-Sender": str(event.get_sender_id()),
                   "X-AgentBridge-Channel": event.unified_msg_origin}
        if job_id:
            headers.update({"X-AgentBridge-Job-Id": job_id, "X-AgentBridge-Id-Stable": "1"})
            headers["Prefer"] = "respond-async"
        if confirm:
            headers["X-AgentBridge-Confirm"] = confirm
        if project:
            headers["X-AgentBridge-Project"] = project
        return headers

    async def _request(self, event, url, payload, **headers):
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=self._headers(event, **headers),
                                    timeout=aiohttp.ClientTimeout(total=10 if payload.get('op') in ('status', 'diag', 'jobs', 'pending', 'project.list', 'status.batch') else TIMEOUT)) as resp:
                try:
                    return resp.status, await resp.json()
                except Exception:
                    return resp.status, {"error": {"message": "网关响应格式异常，请查询原任务。"}}

    async def _call(self, event, text, job_id=None, project=None):
        if NOTIFICATIONS_ENABLED:
            await self._prepare_subscription(event, job_id)
        return await self._request(event, SHIM_URL, {"model": "bridge",
            "messages": [{"role": "user", "content": text}]}, job_id=job_id, project=project)

    async def _control(self, event, payload):
        return await self._request(event, CONTROL_URL, payload)

    def _render(self, status, data):
        if data.get("choices"):
            return str(data["choices"][0]["message"]["content"])
        if data.get("error"):
            return "调用本机执行器失败：" + str(data["error"].get("message", status))
        if data.get("job_id"):
            notify = "未订阅或未启用"
            if (self._data_root() / 'notifications.db').exists():
                with self._notification_db() as db:
                    rows = db.execute("SELECT state FROM notifications WHERE job_id=? ORDER BY created_at DESC LIMIT 3", (data['job_id'],)).fetchall()
                    labels = {'pending': '待尝试', 'retry': '待重试', 'sending': '发送中', 'api_returned': 'API 返回', 'unknown': '结果未知', 'blocked': '来源或上下文失效', 'expired': '重试已到期'}
                    notify = '、'.join(labels.get(r['state'], r['state']) for r in rows) or "尚无完成通知"
            return (str(data.get('message') or '') + f"\n任务ID：{data['job_id']} 状态：{data.get('phase', data.get('status', 'unknown'))}"
                    f"\n耗时：{data.get('elapsed_seconds', 0):.1f} 秒；通知：{notify}（不代表手机收到）")
        if data.get("message"):
            return str(data["message"]) + (f"\n最近 worker 健康时间：{data.get('last_worker_healthy_at', data.get('healthy_at'))}" if 'healthy_at' in data or 'last_worker_healthy_at' in data else '')
        if "pending" in data:
            return "待确认：\n" + ("\n".join(f"{r['job_id']} @{r['project']} 剩余 {r['remaining_seconds']} 秒" for r in data["pending"]) or "暂无")
        if data.get("recent") is not None:
            rows = [f"{r['job_id']} {r['status']} @{r['project']}" for r in data["recent"]]
            return "当前项目：" + str(data.get("current")) + "\n" + ("\n".join(rows) or "暂无任务")
        if "projects" in data:
            return "项目：" + ", ".join(p["name"] for p in data["projects"])
        return "当前项目：" + str(data.get("current", data.get("project", "操作完成")))

    async def _confirm(self, event, token):
        if AGENT_ENABLED:
            return '旧/mac确认入口已停用，请直接在微信描述电脑任务。'
        jid, reused = self._delivery(event, "confirm " + token, "control")
        if NOTIFICATIONS_ENABLED:
            await self._prepare_subscription(event, jid)
        status, data = await self._control(event, {"op": "confirm", "token": token, "delivery_id": jid})
        return ("60 秒内相同指令，正在复用任务。\n" if reused else "") + self._render(status, data)

    @filter.regex(r"^\s*确认\s+[0-9a-zA-Z]{6,}\s*$")
    async def confirm_by_text(self, event: AstrMessageEvent):
        try:
            if hasattr(event, "is_private_chat") and not event.is_private_chat():
                raise ValueError("仅支持私聊。")
            yield event.plain_result(await self._confirm(event, event.get_message_str().split()[1]))
        except Exception:
            yield event.plain_result("确认结果未知，令牌未在本地清除；请重试同一确认或查询原任务。")

    @filter.command("mac")
    async def mac(self, event: AstrMessageEvent, task: GreedyStr):
        if AGENT_ENABLED:
            event.stop_event()
            yield event.plain_result('旧/mac执行入口已停用，请直接在微信描述电脑任务；历史记录保留。')
            return
        text = str(task or "").strip()
        if not text:
            yield event.plain_result(USAGE)
            return
        jid = ""
        try:
            if hasattr(event, "is_private_chat") and not event.is_private_chat():
                raise ValueError("仅支持私聊。")
            parts = text.split()
            command = parts[0]
            if command == "help":
                yield event.plain_result(USAGE)
                return
            payload = None
            if command == "confirm":
                if len(parts) != 2:
                    raise ValueError("格式：/mac confirm <令牌>")
                yield event.plain_result(await self._confirm(event, parts[1]))
                return
            if command in ("diag", "jobs", "pending"):
                if len(parts) != 1:
                    raise ValueError("格式：/mac " + command)
                payload = {"op": command}
            elif command == "status":
                if len(parts) > 2:
                    raise ValueError("格式：/mac status [任务ID]")
                payload = {"op": "status", "job_id": parts[1] if len(parts) == 2 else ""}
            elif command in ("force", "use", "deny", "cancel"):
                if len(parts) != 2:
                    raise ValueError("格式：/mac " + command + " <任务ID或项目名称>")
                payload = {"op": command, "project" if command == "use" else "job_id": parts[1]}
            elif command == "project":
                if parts[1:] == ["ls"]:
                    payload = {"op": "project.list"}
                elif len(parts) == 3 and parts[1] == "rm":
                    payload = {"op": "project.rm", "name": parts[2]}
                elif len(parts) >= 4 and parts[1] == "add":
                    payload = {"op": "project.add", "name": parts[2], "dir": text.split(None, 3)[3]}
                else:
                    raise ValueError(USAGE)
            if payload is not None:
                if payload["op"] not in ("status", "project.list", "diag", "jobs", "pending"):
                    jid, _ = self._delivery(event, text, "control")
                    payload["delivery_id"] = jid
                    if payload['op'] == 'force' and NOTIFICATIONS_ENABLED:
                        check_status, job = await self._control(event, {'op': 'status', 'job_id': payload['job_id']})
                        if check_status != 200 or not job.get('job_id'):
                            yield event.plain_result(self._render(check_status, job))
                            return
                        payload['job_id'] = job['job_id']
                        await self._prepare_subscription(event, job['job_id'])
                status, data = await self._control(event, payload)
                yield event.plain_result(self._render(status, data))
                return
            number = ""
            if command == "new":
                if len(parts) < 3:
                    raise ValueError("格式：/mac new <编号> [@项目] <任务>")
                number, text = parts[1], text.split(None, 2)[2]
            project = ""
            if text.startswith("@"):
                route = text.split(None, 1)
                if len(route) != 2 or not route[0][1:]:
                    raise ValueError("格式：/mac @项目 <任务>")
                project, text = route[0][1:], route[1]
            if not project:
                status, data = await self._control(event, {"op": "status"})
                if status != 200 or not data.get("ok") or not data.get("current"):
                    yield event.plain_result(self._render(status, data))
                    return
                project = data["current"]
            jid, reused = self._delivery(event, text, project, number)
            status, data = await self._call(event, text, job_id=jid, project=project)
            yield event.plain_result(("60 秒内相同指令，正在复用任务。\n" if reused else "") + self._render(status, data))
        except ValueError as exc:
            yield event.plain_result(str(exc))
        except Exception:
            if text.split()[0] in ("status", "jobs", "pending", "diag"):
                yield event.plain_result("查询失败，查询未创建任务；请稍后查询原 ID。")
            else:
                yield event.plain_result("未能确认投递结果。" + (f"请用 /mac status {jid} 查询，勿盲目新建。" if jid else "未下发执行；请稍后重试。"))
