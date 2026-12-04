"""事务、精确数值及带双截止的事实日志。"""
import json
import re
import sqlite3
from datetime import datetime, timezone
from fractions import Fraction


class Rejected(Exception):
    def __init__(self, code, **details):
        self.code, self.details = code, details


def require(condition, code, **details):
    if not condition:
        raise Rejected(code, **details)


def number(value):
    if isinstance(value, Fraction):
        return value
    if type(value) is int or isinstance(value, str) and re.fullmatch(r'-?\d+(?:\.\d+)?', value):
        return Fraction(value)
    raise ValueError('须使用整数或十进制字符串')


def qty(value, positive=False):
    value = number(value)
    if value < 0 or positive and value == 0:
        raise ValueError('数量超出允许范围')
    return value


def q(value):
    return Fraction(value)


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('时间须带时区')
    return stamp.astimezone(timezone.utc).isoformat(timespec='microseconds')


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, allow_nan=False)


def identity(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('身份须为非空字符串')
    return value


# Only compare numbers by value in fields with defined engineering units.
QUANTITIES = set('capacity area base_mm bare covered damaged mass volume loose bottom top liters mm '
                 'limit_mm recover_mm tolerance_mm zero_mm mm_per_l production_per_kg driver_liters '
                 'facility_liters margin_mm oxygen_limit oxygen_stop liquid_stop vacuum_min vacuum_max '
                 'max_sl limited_sl methane oxygen other mouth_mm depth_mm screen_low screen_high '
                 'vacuum_pa liquid_mm sl condensate_liters'.split())


def equivalent(left, right, field=None):
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(equivalent(left[key], right[key],
                                                              'sl' if field == 'requests' else key) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(equivalent(a, b) for a, b in zip(left, right))
    if field in QUANTITIES and left is not None and right is not None:
        try:
            return number(left) == number(right)
        except ValueError:
            pass
    if field in ('at', 'start', 'end') and isinstance(left, str) and isinstance(right, str):
        return utc(left) == utc(right)
    return type(left) is type(right) and left == right


SCHEMA = '''
CREATE TABLE IF NOT EXISTS commands(seq INTEGER PRIMARY KEY, request TEXT UNIQUE NOT NULL,
 op TEXT NOT NULL, payload TEXT NOT NULL, at TEXT NOT NULL, received TEXT NOT NULL, result TEXT);
CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, seq INTEGER NOT NULL REFERENCES commands(seq));
CREATE TABLE IF NOT EXISTS entities(kind TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(kind,id));
CREATE TABLE IF NOT EXISTS changes(seq INTEGER REFERENCES commands(seq), kind TEXT, id TEXT,
 version INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(seq,kind,id),
 FOREIGN KEY(kind,id) REFERENCES entities(kind,id));
CREATE TABLE IF NOT EXISTS postings(seq INTEGER REFERENCES commands(seq), line INTEGER,
 origin TEXT NOT NULL, source TEXT, target TEXT NOT NULL, liters TEXT NOT NULL, PRIMARY KEY(seq,line));
CREATE TABLE IF NOT EXISTS request_aliases(request TEXT PRIMARY KEY, seq INTEGER NOT NULL REFERENCES commands(seq));
CREATE TABLE IF NOT EXISTS mass_ledger(receipt TEXT PRIMARY KEY, face TEXT NOT NULL,
 at TEXT NOT NULL, seq INTEGER NOT NULL, mass TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mass_frontier(face TEXT PRIMARY KEY, seq INTEGER NOT NULL);
PRAGMA user_version=3;
'''


class Store:
    def __init__(self, path, fault=None):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.fault = fault or (lambda point: None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def init(self):
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version > 3:
            raise ValueError('数据库版本较新')
        if version < 3:
            self.db.executescript('BEGIN IMMEDIATE; ' + SCHEMA + ' COMMIT;')

    def execute(self, op, data):
        from . import cell, liquid, gas
        modules = {'cell': cell, 'liquid': liquid, 'gas': gas}
        group, action = op.split('.')
        handler = modules[group].ACTIONS[action]
        request = identity(data['request'])
        at = utc(data['at'])
        receipt = identity(data['receipt']) if 'receipt' in data else None
        if action in modules[group].RECEIPTS and receipt is None:
            raise ValueError('须提供实物回执身份')
        payload = dump({**{k: v for k, v in data.items() if k != 'request'}, 'at': at})
        self.db.execute('BEGIN IMMEDIATE')
        try:
            old = self.db.execute('SELECT * FROM commands WHERE request=?', (request,)).fetchone()
            if not old:
                old = self.db.execute('SELECT c.* FROM commands c JOIN request_aliases a USING(seq) WHERE a.request=?', (request,)).fetchone()
            if not old and receipt:
                old = self.db.execute('SELECT c.* FROM commands c JOIN receipts r USING(seq) WHERE r.id=?', (receipt,)).fetchone()
            if old:
                if old['op'] == op and equivalent(json.loads(old['payload']), json.loads(payload)):
                    if request != old['request']:
                        self.db.execute('INSERT OR IGNORE INTO request_aliases VALUES(?,?)', (request, old['seq']))
                    self.db.commit()
                    return json.loads(old['result'])
                self.db.commit()
                return {'accepted': False, 'state': 'rejected', 'reasons': ['identity_conflict'], 'object': receipt or request}
            seq = self.db.execute('INSERT INTO commands(request,op,payload,at,received) VALUES(?,?,?,?,?)',
                                  (request, op, payload, at, utc(datetime.now(timezone.utc).isoformat()))).lastrowid
            tx = Transaction(self.db, seq, at, self.fault)
            self.db.execute('SAVEPOINT decision')
            try:
                for ref, version in data.get('expected', {}).items():
                    kind, key = ref.split(':', 1)
                    row = tx.get(kind, key)
                    require(row['_version'] == version, 'stale_version', object=ref, current=row['_version'])
                details = handler(tx, {**data, 'at': at}) or {}
                if receipt:
                    self.db.execute('INSERT INTO receipts VALUES(?,?)', (receipt, seq))
                state = details.pop('state', 'accepted')
                result = {'accepted': True, 'state': state, 'reasons': [], **details}
            except Rejected as exc:
                self.db.execute('ROLLBACK TO decision')
                tx.changed.clear()
                result = {'accepted': False, 'state': 'rejected', 'reasons': [exc.code], **exc.details}
            self.db.execute('RELEASE decision')
            result.setdefault('object', data.get('id', receipt or request))
            result.update(seq=seq, versions=tx.read, updated=tx.changed, affected=list(tx.changed))
            self.db.execute('UPDATE commands SET result=? WHERE seq=?', (dump(result), seq))
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise


class Transaction:
    def __init__(self, db, seq, at, fault):
        self.db, self.seq, self.at, self.fault = db, seq, at, fault
        self.read, self.changed = {}, {}
        self.line = 0

    def get(self, kind, key, optional=False):
        identity(key)
        row = self.db.execute('SELECT version,data FROM entities WHERE kind=? AND id=?', (kind,key)).fetchone()
        if row is None:
            require(optional, 'unknown_entity', object=f'{kind}:{key}')
            return None
        ref = f'{kind}:{key}'
        if ref not in self.changed:
            self.read.setdefault(ref, row['version'])
        return {**json.loads(row['data']), '_version': row['version']}

    def all(self, kind):
        rows = self.db.execute('SELECT id FROM entities WHERE kind=? ORDER BY id', (kind,)).fetchall()
        return {row['id']: self.get(kind, row['id']) for row in rows}

    def put(self, kind, key, data, new=False):
        old = self.get(kind, key, optional=True)
        require(not new or old is None, 'duplicate_entity', object=f'{kind}:{key}')
        ref = f'{kind}:{key}'
        version = self.changed.get(ref, old['_version'] + 1 if old else 1)
        encoded = dump({k: v for k, v in data.items() if k != '_version'})
        self.db.execute('INSERT INTO entities VALUES(?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET version=excluded.version,data=excluded.data', (kind,key,version,encoded))
        self.db.execute('INSERT OR REPLACE INTO changes VALUES(?,?,?,?,?)', (self.seq,kind,key,version,encoded))
        self.changed[ref] = version

    def evidence(self, scope, data):
        key = identity(data.get('receipt', data['request']))
        leaf = self.get('leaf', scope, optional=True)
        require(data.get('replaces') == (leaf['id'] if leaf else None), 'evidence_not_current', scope=scope)
        self.put('evidence', key, {'scope': scope, 'at': self.at, 'seq': self.seq, 'payload': data}, new=True)
        self.put('leaf', scope, {'id': key, 'at': self.at})
        return key

    def physical(self, *refs):
        for kind, key in refs:
            obj = self.get(kind, key)
            require(self.at >= obj.get('physical_at', ''), 'physical_time_regression', object=key)
            self.put(kind, key, {**obj, 'physical_at': self.at})
