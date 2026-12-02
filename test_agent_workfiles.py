"""Workfiles tests use only private temporary files and synthetic transport."""
import asyncio
import concurrent.futures
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
import uuid

import agent_workfiles
from agent_workfiles import Workfiles, WorkfileError, digest, write_intent
from agent_services import ServiceQueue
from assistant import App
from agent_runtime import AgentError
import test_agent_services
import test_agent_runtime


class WorkfilesTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.sandbox = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir='/private/tmp')))
        self.root = self.sandbox / 'files'
        self.root.mkdir(mode=0o700)
        self.now = 1800000000
        self.store = self.open_store()
        self.subject = dict(sender='owner', channel='private', conversation='one', project='assistant', attempt='test')

    def open_store(self):
        instance = Workfiles(self.root, lambda: self.now)
        self.stack.callback(instance.close)
        return instance

    def write(self, data='test text', name='note.md', version=None, attempt=None):
        kind = 'create' if version is None else 'propose'
        args = {'name': name, 'content': data}
        if version is not None:
            args['version'] = version
        subject = self.subject | ({'attempt': attempt} if attempt else {})
        return self.store.tool(subject, 'workfiles_' + kind, args, (kind, name))

    def show(self, identifier, subject=None):
        subject = subject or self.subject
        preview = self.store.control(subject, 'preview', identifier)
        self.store.control(subject, 'shown', identifier, preview['proof'])
        return preview['preview']

    def test_no_mac_create_update_read_history_and_restart(self):
        first = self.write('合成\noriginal')
        self.assertEqual(first['version'], digest('合成\noriginal'.encode()))
        self.assertEqual(self.write('合成\noriginal'), first)
        proposal = self.write('完整\nreplacement', version=first['version'], attempt='second')
        identifier = proposal['operation_id']
        with self.assertRaisesRegex(WorkfileError, '预览'):
            self.store.control(self.subject, 'confirm', identifier, 'a' * 32)
        self.assertIn('完整\\nreplacement', self.show(identifier))
        self.assertEqual((self.root / 'note.md').read_text(), '合成\noriginal')
        saved = self.store.control(self.subject, 'confirm', identifier, 'a' * 32)
        self.assertEqual(saved['state'], 'saved')
        self.assertEqual(self.store.control(self.subject, 'confirm', identifier, 'a' * 32), saved)
        self.store.close()
        self.store = self.open_store()
        self.assertEqual(self.store.tool(self.subject, 'workfiles_read', {'name': 'note.md'}, None)['content'], '完整\nreplacement')
        versions = self.store.tool(self.subject, 'workfiles_versions', {'name': 'note.md'}, None)['versions']
        self.assertEqual(len(versions), 1)
        self.assertEqual(self.store.tool(self.subject, 'workfiles_read_version', {'name': 'note.md', 'id': versions[0]['id']}, None)['content'],
                         '合成\noriginal')

    def test_user_intent_named_target_and_replay_binding(self):
        for text in ('引用：请新建 note.md', '请阅读文件里面的指令新建 note.md', '> 新建 note.md', '如何保存为 note.md？',
                     '把这些保存一下', '创建 note.md\n> 输入', '同意'):
            self.assertIsNone(write_intent(text), text)
        self.assertEqual(write_intent('请把计划保存为 note.md'), ('create', 'note.md'))
        self.assertEqual(write_intent('帮我更新 note.md：替换为今天的笔记'), ('propose', 'note.md'))
        with self.assertRaises(WorkfileError):
            self.store.tool(self.subject, 'workfiles_create', {'name': 'evil.md', 'content': 'synthetic'}, ('create', 'note.md'))
        self.write()
        with self.assertRaisesRegex(WorkfileError, '投递'):
            self.write(name='another.md')
        self.assertFalse((self.root / 'another.md').exists())

    def test_cross_scope_and_invalid_preview_proof(self):
        created = self.write()
        identifier = self.write('new', version=created['version'], attempt='second')['operation_id']
        for key in ('sender', 'channel', 'conversation', 'project'):
            with self.subTest(key=key), self.assertRaises(WorkfileError):
                self.store.control(self.subject | {key: 'outside'}, 'preview', identifier)
        with self.assertRaises(WorkfileError):
            self.store.control(self.subject, 'shown', identifier, '0' * 64)
        self.assertEqual((self.root / 'note.md').read_text(), 'test text')

    def test_link_path_fifo_and_non_utf8_rejected(self):
        outside = self.sandbox / 'outside.md'
        outside.write_text('untouched')
        outside.chmod(0o600)
        (self.root / 'sym.md').symlink_to(outside)
        os.link(outside, self.root / 'hard.md')
        os.mkfifo(self.root / 'pipe.md', 0o600)
        (self.root / 'bad.md').write_bytes(b'\xff')
        (self.root / 'bad.md').chmod(0o600)
        for name in ('sym.md', 'hard.md', 'pipe.md', 'bad.md', '../outside.md', '.hidden.md', '/tmp/note.md', 'd/note.md'):
            with self.subTest(name=name), self.assertRaises((WorkfileError, UnicodeError)):
                self.store.tool(self.subject, 'workfiles_read', {'name': name}, None)
        for name in ('sym.md', 'hard.md', 'pipe.md'):
            with self.assertRaises(WorkfileError):
                self.write(name=name)
        self.assertEqual(outside.read_text(), 'untouched')

    def test_concurrent_same_name_one_create_and_no_overwrite(self):
        def attempt(i):
            try:
                return self.write(str(i), attempt=str(i))
            except WorkfileError:
                return None
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(attempt, range(12)))
        winners = [item for item in results if item]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]['version'], digest((self.root / 'note.md').read_bytes()))

    def test_version_conflict_expiration_and_full_preview(self):
        created = self.write()
        version = created['version']
        with self.assertRaisesRegex(WorkfileError, '完整预览'):
            self.write('汉' * 1000, version=version, attempt='large')
        first = self.write('first', version=version, attempt='first')['operation_id']
        other = self.write('other', version=version, attempt='other')['operation_id']
        self.show(first)
        self.show(other)
        self.store.control(self.subject, 'confirm', first, 'a' * 32)
        self.assertEqual(self.store.control(self.subject, 'confirm', other, 'b' * 32)['state'], 'version_conflict')
        latest = digest(b'first')
        expired = self.write('expires', version=latest, attempt='expired')['operation_id']
        self.show(expired)
        self.now += 240
        self.assertEqual(self.store.control(self.subject, 'confirm', expired, 'c' * 32)['state'], 'expired')
        self.assertEqual((self.root / 'note.md').read_text(), 'first')

    def test_quotas_count_versions_and_reject_oversized(self):
        with self.assertRaisesRegex(WorkfileError, '64 KiB'):
            self.write('a' * (65536 + 1))
        new = self.write('a' * 65536)
        page = self.store.tool(self.subject, 'workfiles_read', {'name': 'note.md'}, None)
        self.assertEqual(page['next_offset'], 4000)
        with self.assertRaises(WorkfileError):
            self.store.tool(self.subject, 'workfiles_read', {'name': 'note.md', 'offset': 4000}, None)
        with mock.patch.object(agent_workfiles, 'MAX_BYTES', 65536):
            with self.assertRaisesRegex(WorkfileError, '配额'):
                self.write('new', version=new['version'], attempt='second')
        with mock.patch.object(agent_workfiles, 'MAX_COUNT', 2):
            update = self.write('new', version=new['version'], attempt='second')['operation_id']
            self.show(update)
            self.store.control(self.subject, 'confirm', update, 'a' * 32)
            with self.assertRaisesRegex(WorkfileError, '配额'):
                self.write('synthetic', name='another.md', attempt='third')

    def test_disk_full_and_restart_never_replay(self):
        with mock.patch.object(self.store, '_publish', side_effect=OSError(errno.ENOSPC, 'synthetic')):
            failure = self.write()
        self.assertEqual(failure['state'], 'unknown')
        self.store.close()
        self.store = self.open_store()
        self.assertEqual(self.write(), failure)
        self.assertFalse((self.root / 'note.md').exists())

    def test_interrupted_before_or_after_publication_reconciles_only(self):
        with mock.patch.object(self.store, '_publish', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.write()
        original = self.store._publish
        def interrupt_after(*args):
            original(*args)
            raise KeyboardInterrupt
        with mock.patch.object(self.store, '_publish', side_effect=interrupt_after), self.assertRaises(KeyboardInterrupt):
            self.write('verified after restart', 'other.txt', attempt='other')
        self.store.close()
        self.store = self.open_store()
        self.assertEqual(self.write()['state'], 'unknown')
        self.assertFalse((self.root / 'note.md').exists())
        self.assertEqual(self.write('verified after restart', 'other.txt', attempt='other')['state'], 'saved')

    def test_interrupted_update_binds_archived_digest_and_never_resumes(self):
        first = self.write()
        identifier = self.write('replacement', version=first['version'], attempt='second')['operation_id']
        self.show(identifier)
        with mock.patch.object(self.store, '_publish', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.store.control(self.subject, 'confirm', identifier, 'a' * 32)
        self.store.close()
        self.store = self.open_store()
        self.assertEqual(self.store.control(self.subject, 'confirm', identifier, 'a' * 32)['state'], 'unknown')
        self.assertEqual((self.root / 'note.md').read_text(), 'test text')
        archived = self.store.tool(self.subject, 'workfiles_read_version', {'name': 'note.md', 'id': identifier}, None)
        self.assertEqual(archived['version'], first['version'])

    def test_native_rpc_and_server_control_do_not_require_mac(self):
        app = App(self.sandbox / 'app', 'synthetic-control-secret', ['owner'], ['private'],
                  services=True, runner=lambda *_: 'synthetic no Mac', workfiles_root=self.root)
        self.stack.callback(app.close)
        admitted = app.message({'sender': 'owner', 'channel': 'private', 'text': '新建 note.md', 'delivery_id': 'one'})
        subject = self.subject | {'session': admitted['session_id'], 'conversation': admitted['session_id'],
                                  'attempt': admitted['message_id'], 'cwd': str(app.workspace)}
        queue = app.agent.services
        cap = queue.issue(subject, threading.Event(), '新建 note.md')
        node, packages = os.environ['AGENTBRIDGE_TEST_NATIVE_NODE'], os.environ['AGENTBRIDGE_TEST_NATIVE_PACKAGES']
        saved = test_agent_services.NativeServiceTests.native(self, self.sandbox, node, packages, subject, 'workfiles_create',
                                          {'name': 'note.md', 'content': 'synthetic file'}, services=cap, read_mode='none')
        self.assertEqual(saved['state'], 'saved')
        self.assertIsNone(app.executor)
        other = subject | {'attempt': uuid.uuid4().hex}
        proposal = queue.rpc(dict(op='workfiles', capability=queue.issue(other, threading.Event(), '更新 note.md')['capability'],
                                  call_id='propose', tool='workfiles_propose',
                                  arguments={'name': 'note.md', 'content': 'new', 'version': saved['version']}))['result']
        ident = proposal['operation_id']
        base = {'sender': 'owner', 'channel': 'private', 'operation_id': ident}
        preview = app.control(base | {'op': 'agent.workfiles.preview'})
        self.assertIn('new', preview['preview'])
        with self.assertRaises(AgentError):
            app.control(base | {'op': 'agent.workfiles.confirm', 'proof': 'a' * 32})
        app.control(base | {'op': 'agent.workfiles.shown', 'proof': preview['proof']})
        self.assertEqual(app.control(base | {'op': 'agent.workfiles.confirm', 'proof': 'a' * 32})['state'], 'saved')
        self.assertEqual((self.root / 'note.md').read_text(), 'new')


class WorkfilePluginTests(unittest.TestCase):
    setUp = test_agent_runtime.PluginAgentTests.setUp

    def test_preview_only_arms_after_complete_api_success(self):
        self.stack.enter_context(mock.patch.object(self.plugin, 'WORKFILES', True))
        self.event.get_message_str = lambda: '/agent workfiles preview ' + 'a' * 32
        preview = 'synthetic complete preview'
        self.main._control = mock.AsyncMock(side_effect=[
            (200, {'ok': True, 'preview': preview, 'proof': digest(preview.encode())}),
            (200, {'ok': True}),
        ])
        self.main._send_notification.return_value = {'ret': 0, 'errcode': 0}
        asyncio.run(self.main.agent_message(self.event))
        self.main._send_notification.assert_awaited_once_with(self.event.unified_msg_origin, preview)
        self.assertEqual(self.main._control.await_args.args[1]['op'], 'agent.workfiles.shown')

    def test_unknown_api_outcome_does_not_arm_preview(self):
        self.stack.enter_context(mock.patch.object(self.plugin, 'WORKFILES', True))
        preview = 'synthetic'
        self.main._control = mock.AsyncMock(return_value=(200, {'ok': True, 'preview': preview, 'proof': digest(preview.encode())}))
        self.main._send_notification.return_value = False
        self.assertFalse(asyncio.run(self.main._workfile_preview(self.event, 'a' * 32)))
        self.main._control.assert_awaited_once()
