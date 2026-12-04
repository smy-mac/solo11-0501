"""SQLite transaction boundary and command journal."""
import json
import sqlite3
from datetime import datetime


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class Reject(Exception):
    def __init__(self, code, **detail):
        self.code, self.detail = code, detail


def require(condition, code, **detail):
    if not condition:
        raise Reject(code, **detail)


def integer(value, minimum=0):
    require(type(value) is int and value >= minimum, 'INVALID_INTEGER', value=value)
    return value


def timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is not None:
            return result
    except (ValueError, TypeError):
        pass
    raise Reject('INVALID_TIME')


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=0.3, isolation_level=None)
        self.db.execute('PRAGMA foreign_keys=ON')
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            self.db.executescript('''BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, command TEXT UNIQUE NOT NULL,
                request TEXT NOT NULL, response TEXT NOT NULL, changes TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS entities(kind TEXT, id TEXT, version INTEGER NOT NULL,
                body TEXT NOT NULL CHECK(json_valid(body)), PRIMARY KEY(kind,id));
            CREATE UNIQUE INDEX IF NOT EXISTS active_application_ship ON entities(json_extract(body,'$.ship'))
                WHERE kind='application' AND json_extract(body,'$.state') IN ('queued','grouped');
            CREATE TABLE IF NOT EXISTS locations(ship TEXT PRIMARY KEY, cycle TEXT NOT NULL,
                ship_kind TEXT GENERATED ALWAYS AS ('ship') STORED,
                cycle_kind TEXT GENERATED ALWAYS AS ('cycle') STORED,
                FOREIGN KEY(ship_kind,ship) REFERENCES entities(kind,id),
                FOREIGN KEY(cycle_kind,cycle) REFERENCES entities(kind,id));
            CREATE TABLE IF NOT EXISTS chamber(slot INTEGER PRIMARY KEY CHECK(slot=1), cycle TEXT UNIQUE NOT NULL,
                kind TEXT GENERATED ALWAYS AS ('cycle') STORED,
                FOREIGN KEY(kind,cycle) REFERENCES entities(kind,id));
            CREATE TABLE IF NOT EXISTS occupancy(slot INTEGER PRIMARY KEY CHECK(slot=1), plan TEXT UNIQUE NOT NULL,
                kind TEXT GENERATED ALWAYS AS ('plan') STORED,
                FOREIGN KEY(kind,plan) REFERENCES entities(kind,id));
            PRAGMA user_version=1;
            COMMIT;''')
        elif version != 1:
            self.db.close()
            raise ValueError(f'不支持的数据库版本 {version}')
        self.db.execute('''CREATE TABLE IF NOT EXISTS occupancy(slot INTEGER PRIMARY KEY CHECK(slot=1),
            plan TEXT UNIQUE NOT NULL, kind TEXT GENERATED ALWAYS AS ('plan') STORED,
            FOREIGN KEY(kind,plan) REFERENCES entities(kind,id))''')

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def get(self, kind, ident, optional=False):
        row = self.db.execute('SELECT body FROM entities WHERE kind=? AND id=?', (kind, ident)).fetchone()
        if row:
            return json.loads(row[0])
        require(optional, 'NOT_FOUND', kind=kind, id=ident)

    def all(self, kind):
        return [json.loads(row[0]) for row in self.db.execute(
            'SELECT body FROM entities WHERE kind=? ORDER BY id', (kind,))]

    def put(self, kind, ident, **fields):
        old = self.get(kind, ident, True)
        value = {**fields, 'id': ident, 'version': (old or {}).get('version', 0) + 1}
        self.db.execute('INSERT INTO entities VALUES(?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET '
                        'version=excluded.version, body=excluded.body', (kind, ident, value['version'], encode(value)))
        self.changes.append([kind, value])
        return value

    def update(self, kind, record, **fields):
        body = {**record, **fields}
        ident = body.pop('id')
        body.pop('version')
        return self.put(kind, ident, **body)

    def remember(self, label, identity, payload, **context):
        require(isinstance(identity, str) and identity, 'INVALID_RECEIPT')
        require(not self.get(label, identity, True), 'DUPLICATE_RECEIPT', receipt=identity)
        return self.put(label, identity, payload=payload, **context)

    def command(self, domain, operation, data, *, command_id, at, received, expected, fault=None):
        from . import navigation, water, equipment, cycle
        module = {'navigation': navigation, 'water': water, 'equipment': equipment}[domain]
        target, handler = module.COMMANDS[operation]
        request = encode(dict(domain=domain, operation=operation, data=data, at=at,
                              received=received, expected=expected))
        try:
            self.db.execute('BEGIN IMMEDIATE')
            prior = self.db.execute('SELECT request,response FROM events WHERE command=?', (command_id,)).fetchone()
            if prior:
                self.db.rollback()
                return json.loads(prior[1]) if prior[0] == request else dict(ok=False, code='COMMAND_ID_CONFLICT')
            self.db.execute('SAVEPOINT business')
            self.changes = []
            self.basis = {}
            ident = None
            before = None
            try:
                self.at, self.received = at, received
                timestamp(at)
                timestamp(received)
                require(isinstance(command_id, str) and command_id, 'INVALID_COMMAND_ID')
                ident = target(data)
                require(isinstance(ident[1], str) and ident[1], 'INVALID_ID')
                before = self.get(*ident, optional=True)
                version = (before or {}).get('version', 0)
                self.basis = {f'{ident[0]}:{ident[1]}': version}
                require(type(expected) is int and expected == version, 'STALE_VERSION')
                self.basis.update(cycle.versions(self))
                result = handler(self, data)
                cycle.recheck(self)
                response = dict(ok=True, code='OK', result=result)
                if isinstance(result, dict) and result.get('decision'):
                    response.update(ok=False, code=result['decision'])
            except (Reject, KeyError, TypeError, ValueError) as exc:
                if not isinstance(exc, Reject):
                    exc = Reject('INVALID_PAYLOAD')
                self.db.execute('ROLLBACK TO business')
                self.changes.clear()
                response = dict(ok=False, code=exc.code, detail=exc.detail)
            if fault:
                fault(self)
            current = self.get(*ident, optional=True) if ident and isinstance(ident[1], str) else None
            response.update(object=ident, version=(current or {}).get('version', 0), basis=self.basis,
                            affected=[[kind, row['id'], row['version']] for kind, row in self.changes])
            cursor = self.db.execute('INSERT INTO events(command,request,response,changes) VALUES(?,?,?,?)',
                                     (command_id, request, '{}', encode(self.changes)))
            response['seq'] = cursor.lastrowid
            payload = encode(response)
            self.db.execute('UPDATE events SET response=? WHERE seq=?', (payload, cursor.lastrowid))
            self.db.commit()
            return json.loads(payload)
        except sqlite3.OperationalError as exc:
            self.db.rollback()
            if getattr(exc, 'sqlite_errorcode', 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return dict(ok=False, code='RETRY_BUSY')
            raise
        except BaseException:
            self.db.rollback()
            raise


def target(kind, field='id'):
    return lambda data: (kind, data[field])
