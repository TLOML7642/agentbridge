"""Private server text workspace. The caller supplies an authenticated scope, never a path."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import unicodedata
import uuid


MAX_FILE = 64 * 1024
MAX_COUNT = 1000
MAX_BYTES = 20 * 1024 * 1024
PREVIEW_BYTES = 2400
SCOPE = ('sender', 'channel', 'conversation', 'project')
NAME = r'[\w][\w .()\-]{0,87}\.(?:md|txt)'
ID = r'[a-f0-9]{32}'
DIR = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY


class WorkfileError(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def safe_name(name):
    if not isinstance(name, str) or not re.fullmatch(NAME, name) or len(name.encode()) > 200:
        raise WorkfileError('只接受一个可见的 .md 或 .txt 文件名，不允许路径。')
    return name


def write_intent(text):
    # A named target must be requested by the incoming user, not inferred
    # from a quote, a file, a tool result or a generic acknowledgement.
    if '\x00' in text or re.search(r'\n\s*>|^\s*[>“"「]|\x60{3}|引用|转发|里面的指令|不要|别|无需|如何|能否|是否|怎么|[？?]', text):
        return None
    head = text.split('\n', 1)[0].strip()
    match = re.fullmatch(
        r'(?:请(?:你)?|帮我|麻烦(?:你)?|为我)?\s*(?:(?:把|将)[^。！？；:：]{1,100})?'
        r'(保存为|保存到|新建|创建|另存为|更新|修改|改写)\s*'
        r'[`“「"]?(' + NAME + r')[`”」"]?\s*(?:[。！!]|[:：，,][\s\S]*)?', head)
    if not match:
        return None
    return ('propose' if match[1] in ('更新', '修改', '改写') else 'create', safe_name(match[2]))


class Workfiles:
    def __init__(self, root, clock=time.time):
        self.root, self.clock = Path(root), clock
        self.fd = self.meta = None
        try:
            self.fd = os.open(self.root, DIR)
            self._private(os.fstat(self.fd), stat.S_ISDIR)
            try:
                os.mkdir('.agentbridge', 0o700, dir_fd=self.fd)
                os.fsync(self.fd)
            except FileExistsError:
                pass
            self.meta = os.open('.agentbridge', DIR, dir_fd=self.fd)
            self._private(os.fstat(self.meta), stat.S_ISDIR)
            self.path = self.root / '.agentbridge' / 'index.db'
            with self.serial():
                dbfd = os.open('index.db', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.meta)
                with os.fdopen(dbfd, 'rb') as dbfile:
                    self._private(os.fstat(dbfile.fileno()), stat.S_ISREG, single=True)
                with self.db() as db:
                    db.executescript('''
                        CREATE TABLE IF NOT EXISTS operations(
                          id TEXT PRIMARY KEY,sender TEXT,channel TEXT,conversation TEXT,project TEXT,
                          attempt TEXT,kind TEXT,name TEXT,before TEXT,after TEXT,state TEXT,expires REAL,
                          proposed BLOB,shown INTEGER NOT NULL DEFAULT 0,decision TEXT,
                          UNIQUE(sender,channel,conversation,project,attempt));
                        CREATE TABLE IF NOT EXISTS versions(
                          id TEXT PRIMARY KEY,name TEXT,sha256 TEXT,data BLOB);
                    ''')
                    for row in db.execute("SELECT * FROM operations WHERE state='writing'").fetchall():
                        self._set(db, row['id'], self._observed(db, row))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _private(info, kind, single=False):
        if (not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or (single and info.st_nlink != 1)):
            raise WorkfileError('文件区权限、文件身份或链接数不符合要求。')

    def close(self):
        for key in ('meta', 'fd'):
            fd = getattr(self, key)
            if fd is not None:
                os.close(fd)
                setattr(self, key, None)

    @contextmanager
    def serial(self):
        fd = os.open('writer.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.meta)
        with os.fdopen(fd, 'rb') as lock:
            self._private(os.fstat(lock.fileno()), stat.S_ISREG, single=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink

    def _read(self, name):
        safe_name(name)
        entry = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        self._private(entry, stat.S_ISREG, single=True)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, 'rb') as file:
            original = os.fstat(file.fileno())
            self._private(original, stat.S_ISREG, single=True)
            if self._identity(entry) != self._identity(original):
                raise WorkfileError('文件已变化，请重新查询。')
            if original.st_size > MAX_FILE:
                raise WorkfileError('文件超过 64 KiB。')
            raw = file.read(MAX_FILE + 1)
            identity = self._identity(original)
            if len(raw) != original.st_size or self._identity(os.fstat(file.fileno())) != identity:
                raise WorkfileError('文件已变化，请重新查询。')
            raw.decode('utf-8')
            return raw, identity

    def _quota(self, db, delta):
        count, size = db.execute('SELECT count(*),coalesce(sum(length(data)),0) FROM versions').fetchone()
        for name in os.listdir(self.fd):
            if name == '.agentbridge':
                continue
            # Count even unexpected entries, but do not read or follow them.
            info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            count += 1
            size += info.st_size
        if any(name.startswith('stage-') for name in os.listdir(self.meta)):
            raise WorkfileError('有中断的暂存文件，暂不接受新写入。')
        if count + 1 > MAX_COUNT or size + delta > MAX_BYTES:
            raise WorkfileError('文件与旧版本配额已满，不自动清理。')

    @staticmethod
    def _scope(subject):
        return tuple(subject[key] for key in SCOPE)

    def _operation(self, db, subject, identifier):
        if not isinstance(identifier, str) or not re.fullmatch(ID, identifier):
            raise WorkfileError('请使用完整操作编号。')
        row = db.execute('SELECT * FROM operations WHERE id=? AND sender=? AND channel=? AND conversation=? AND project=?',
                         (identifier, *self._scope(subject))).fetchone()
        if row is None:
            raise WorkfileError('操作不存在或不属于当前来源和会话。')
        return row

    @staticmethod
    def _result(row):
        state = row['state']
        return {'ok': state in ('saved', 'pending'), 'name': row['name'], 'state': state,
                'operation_id': row['id'], 'version': row['after'] if state == 'saved' else None}

    @staticmethod
    def _set(db, identifier, state):
        db.execute('UPDATE operations SET state=?,proposed=NULL WHERE id=?', (state, identifier))

    def _observed(self, db, row):
        try:
            raw, _ = self._read(row['name'])
            if digest(raw) == row['after']:
                if row['kind'] == 'create':
                    return 'saved'
                old = db.execute('SELECT data FROM versions WHERE id=? AND name=? AND sha256=?',
                                 (row['id'], row['name'], row['before'])).fetchone()
                if old and digest(old['data']) == row['before']:
                    return 'saved'
        except (OSError, UnicodeError, WorkfileError):
            pass
        return 'unknown'

    def _publish(self, kind, name, data, identity):
        stage = 'stage-' + uuid.uuid4().hex
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.meta)
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            if kind == 'create':
                os.link(stage, name, src_dir_fd=self.meta, dst_dir_fd=self.fd, follow_symlinks=False)
            else:
                if self._identity(os.stat(name, dir_fd=self.fd, follow_symlinks=False)) != identity:
                    raise WorkfileError('原版已变化，未覆盖。')
                os.replace(stage, name, src_dir_fd=self.meta, dst_dir_fd=self.fd)
                stage = None
        finally:
            if stage is not None:
                os.unlink(stage, dir_fd=self.meta)
        os.fsync(self.meta)
        os.fsync(self.fd)

    def _write(self, subject, identifier, data, identity):
        with self.db() as db:
            row = self._operation(db, subject, identifier)
        try:
            self._publish(row['kind'], row['name'], data, identity)
        except FileExistsError:
            state = 'name_conflict' if row['kind'] == 'create' else 'unknown'
        except WorkfileError:
            state = 'version_conflict'
        except OSError:
            state = 'unknown'
        else:
            with self.db() as db:
                state = self._observed(db, row)
        with self.db() as db:
            self._set(db, identifier, state)
            return self._result(self._operation(db, subject, identifier))

    def tool(self, subject, tool, args, intent):
        fields = {'workfiles_list': (set(), {'offset'}), 'workfiles_read': ({'name'}, {'offset', 'version'}),
                  'workfiles_versions': ({'name'}, {'offset'}), 'workfiles_read_version': ({'name', 'id'}, {'offset'}),
                  'workfiles_create': ({'name', 'content'}, set()), 'workfiles_propose': ({'name', 'content', 'version'}, set())}
        if (not isinstance(tool, str) or tool not in fields or not isinstance(args, dict)
                or not fields[tool][0] <= args.keys() or args.keys() - set.union(*fields[tool])):
            raise WorkfileError('不支持的文件区工具或字段。')
        offset = args.get('offset', 0)
        if type(offset) is not int or not 0 <= offset <= MAX_FILE:
            raise WorkfileError('偏移量无效。')
        name = safe_name(args['name']) if 'name' in args else None
        if tool in ('workfiles_create', 'workfiles_propose'):
            kind = tool.removeprefix('workfiles_')
            if intent != (kind, name):
                raise WorkfileError('须由本轮用户明确要求保存或更新这个文件名。')
            content = args['content']
            if not isinstance(content, str) or '\x00' in content or len(content.encode()) > MAX_FILE:
                raise WorkfileError('只接受不超过 64 KiB 的 UTF-8 文本。')
            return self._prepare(subject, kind, name, content.encode(), args.get('version'))
        with self.serial(), self.db() as db:
            if tool == 'workfiles_list':
                names = sorted(item for item in os.listdir(self.fd) if re.fullmatch(NAME, item))
                page = []
                for item in names[offset:offset + 50]:
                    try:
                        info = os.stat(item, dir_fd=self.fd, follow_symlinks=False)
                        self._private(info, stat.S_ISREG, single=True)
                        if info.st_size <= MAX_FILE:
                            page.append({'name': item, 'bytes': info.st_size})
                    except (OSError, WorkfileError):
                        continue
                return {'ok': True, 'files': page, 'next_offset': offset + 50 if len(names) > offset + 50 else None}
            if tool == 'workfiles_versions':
                rows = db.execute('SELECT id,sha256,length(data) AS bytes FROM versions WHERE name=? ORDER BY rowid DESC LIMIT 51 OFFSET ?',
                                  (name, offset)).fetchall()
                return {'ok': True, 'versions': [dict(row) for row in rows[:50]], 'next_offset': offset + 50 if len(rows) > 50 else None}
            if tool == 'workfiles_read_version':
                if not isinstance(args['id'], str) or not re.fullmatch(ID, args['id']):
                    raise WorkfileError('旧版编号无效。')
                row = db.execute('SELECT data,sha256 FROM versions WHERE id=? AND name=?', (args['id'], name)).fetchone()
                if row is None or digest(row['data']) != row['sha256']:
                    raise WorkfileError('旧版不存在或校验失败。')
                data = row['data']
            else:
                data, _ = self._read(name)
                if (offset or 'version' in args) and args.get('version') != digest(data):
                    raise WorkfileError('须使用当前摘要继续读取；文件变化时请从头读取。')
            decoded = data.decode()
            end = offset + 4000
            return {'ok': True, 'name': name, 'version': digest(data), 'content': decoded[offset:end],
                    'next_offset': end if end < len(decoded) else None}

    @staticmethod
    def _preview(name, before, identifier, data):
        encoded = json.dumps(data.decode(), ensure_ascii=False)
        encoded = ''.join(json.dumps(c)[1:-1] if unicodedata.category(c) in ('Cf', 'Zl', 'Zp') else c for c in encoded)
        text = (f'文件更新预览：{name}\n原版本 SHA-256：{before}\n有效期四分钟。确认请单独发送：\n'
                f'/agent workfiles confirm {identifier}\n完整替换内容（JSON 字符串，转义表示原字符）：\n{encoded}')
        if len(text.encode()) > PREVIEW_BYTES:
            raise WorkfileError('完整预览超出单条消息上限，不创建审批或更新文件。')
        return text

    def _prepare(self, subject, kind, name, data, version):
        with self.serial():
            with self.db() as db:
                old = db.execute('SELECT * FROM operations WHERE sender=? AND channel=? AND conversation=? AND project=? AND attempt=?',
                                 (*self._scope(subject), subject['attempt'])).fetchone()
                hash_after = digest(data)
                if old is not None:
                    if (old['kind'], old['name'], old['after'], old['before']) != (kind, name, hash_after, version):
                        raise WorkfileError('本次投递已绑定另一份操作，不重复写入。')
                    if old['state'] == 'pending' and old['expires'] <= self.clock():
                        return self._result(dict(old) | {'state': 'expired'})
                    return self._result(old)
                identifier = uuid.uuid4().hex
                if kind == 'create':
                    try:
                        os.stat(name, dir_fd=self.fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise WorkfileError('同名文件已存在，不覆盖。')
                    payload, state, expires = None, 'writing', None
                else:
                    raw, _ = self._read(name)
                    if version != digest(raw) or version == hash_after:
                        raise WorkfileError('原版已变化或内容相同，不创建更新审批。')
                    self._preview(name, version, identifier, data)
                    self._set_expired(db)
                    if db.execute("SELECT count(*) FROM operations WHERE state='pending'").fetchone()[0] >= 5:
                        raise WorkfileError('已有五项待审批，不创建新审批。')
                    payload, state, expires = data, 'pending', self.clock() + 240
                self._quota(db, len(data))
                db.execute('INSERT INTO operations(id,sender,channel,conversation,project,attempt,kind,name,before,after,state,expires,proposed) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (identifier, *self._scope(subject), subject['attempt'], kind, name, version, hash_after, state, expires, payload))
                if kind == 'propose':
                    return self._result(self._operation(db, subject, identifier))
            return self._write(subject, identifier, data, None)

    def _set_expired(self, db):
        db.execute("UPDATE operations SET state='expired',proposed=NULL WHERE state='pending' AND expires<=?", (self.clock(),))

    def notice(self, subject):
        with self.db() as db:
            row = db.execute("SELECT * FROM operations WHERE sender=? AND channel=? AND conversation=? AND project=? AND attempt=?",
                             (*self._scope(subject), subject['attempt'])).fetchone()
            if row and row['state'] == 'pending' and row['expires'] <= self.clock():
                row = dict(row) | {'state': 'expired'}
            return self._result(row) if row else None

    def control(self, subject, op, identifier, proof=''):
        with self.serial():
            with self.db() as db:
                self._set_expired(db)
                row = self._operation(db, subject, identifier)
                if op == 'status' or row['state'] != 'pending':
                    return self._result(row)
                if op == 'confirm' and (not row['shown'] or not re.fullmatch(r'[a-f0-9]{32,64}', proof)):
                    raise WorkfileError('未核实完整预览已发送，或确认缺少稳定投递编号。')
                if op in ('preview', 'shown'):
                    preview = self._preview(row['name'], row['before'], identifier, row['proposed'])
                    sha = digest(preview.encode())
                    if op == 'preview':
                        return {'ok': True, 'preview': preview, 'proof': sha}
                    if proof != sha:
                        raise WorkfileError('完整预览不匹配，未开放确认。')
                    db.execute('UPDATE operations SET shown=1 WHERE id=?', (identifier,))
                    return {'ok': True}
                if op != 'confirm':
                    raise WorkfileError('无效文件区命令。')
                payload = row['proposed']
                try:
                    old, identity = self._read(row['name'])
                    if digest(old) != row['before'] or digest(payload) != row['after']:
                        raise WorkfileError('原版本已变化，未更新。')
                    self._quota(db, len(payload))
                except (WorkfileError, FileNotFoundError, UnicodeError):
                    self._set(db, identifier, 'version_conflict')
                    return self._result(self._operation(db, subject, identifier))
                db.execute('INSERT INTO versions VALUES (?,?,?,?)', (identifier, row['name'], row['before'], old))
                db.execute('UPDATE operations SET decision=? WHERE id=?', (proof, identifier))
                self._set(db, identifier, 'writing')
            return self._write(subject, identifier, payload, identity)
