"""Individual staff credentials, revocable sessions and accountable writes.

No PIN or raw session token is stored in the database or activity audit.
"""
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timezone, timedelta

ROLES = ('manager', 'waiter', 'kitchen', 'cashier')
ITERATIONS = 600000
SESSION_SECONDS = 43200
IST = timezone(timedelta(hours=5, minutes=30))
USERNAME = re.compile(r'[a-z0-9][a-z0-9._-]{2,31}')


def pin_hash(pin):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', pin.encode(), salt, ITERATIONS)
    return f'pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}'


def pin_matches(pin, encoded):
    if not isinstance(pin, str) or len(pin) > 128:
        return False
    try:
        method, rounds, salt, expected = encoded.split('$')
        if method != 'pbkdf2_sha256' or int(rounds) != ITERATIONS:
            return False
        actual = hashlib.pbkdf2_hmac('sha256', pin.encode(), bytes.fromhex(salt), int(rounds)).hex()
        return secrets.compare_digest(actual, expected)
    except (TypeError, ValueError):
        return False


def validate_pin(pin, error):
    if not isinstance(pin, str) or not re.fullmatch(r'[0-9]{8,12}', pin):
        raise error('Choose a personal PIN of 8 to 12 digits')
    if len(set(pin)) == 1 or pin in '01234567890123456789' or pin in '98765432109876543210':
        raise error('Choose a less predictable PIN; avoid repeated digits or sequences')
    return pin


def audit(db, actor, action, details=None, event_key=None):
    # Callers supply only selected identifiers, never a request body or a PIN.
    db.execute('INSERT OR IGNORE INTO activity_audit(actor_id,actor_name,actor_role,action,details,event_key) VALUES(?,?,?,?,?,?)',
               (actor.get('id'), actor['name'], actor['role'], action,
                json.dumps(details or {}, separators=(',', ':')), event_key))


def init_access(db, bootstrap_pin):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS staff_accounts (
          id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
          name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('manager','waiter','kitchen','cashier')),
          employee_id INTEGER UNIQUE REFERENCES employees(id), pin_hash TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 1,
          revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS staff_sessions (
          token_hash TEXT PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES staff_accounts(id),
          account_revision INTEGER NOT NULL, expires_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS staff_session_account ON staff_sessions(account_id);
        CREATE TABLE IF NOT EXISTS login_limits (
          bucket TEXT PRIMARY KEY, started_at INTEGER NOT NULL, failures INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS activity_audit (
          id INTEGER PRIMARY KEY, actor_id INTEGER REFERENCES staff_accounts(id),
          actor_name TEXT NOT NULL, actor_role TEXT NOT NULL,
          action TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}', event_key TEXT UNIQUE,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    ''')
    if not db.execute('SELECT 1 FROM staff_accounts LIMIT 1').fetchone():
        if not isinstance(bootstrap_pin, str) or not re.fullmatch('[0-9]{6,12}', bootstrap_pin):
            raise RuntimeError('First setup requires a 6 to 12 digit HOTEL_MANAGER_PIN')
        aid = db.execute("INSERT INTO staff_accounts(username,name,role,pin_hash) VALUES('manager','Restaurant Manager','manager',?)",
                         (pin_hash(bootstrap_pin),)).lastrowid
        audit(db, {'id': aid, 'name': 'Restaurant Manager', 'role': 'manager'}, 'initial_manager_created')
    now = int(time.time())
    db.execute('DELETE FROM staff_sessions WHERE expires_at<=?', (now,))
    db.execute('DELETE FROM login_limits WHERE started_at<?', (now - 86400,))


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def public_user(row):
    return {key: row[key] for key in ('id', 'username', 'name', 'role', 'employee_id', 'must_change')}


def session_user(db, token):
    if not isinstance(token, str) or not re.fullmatch('[A-Za-z0-9_-]{43}', token):
        return None
    day = datetime.now(IST).date().isoformat()
    row = db.execute('''SELECT a.* FROM staff_sessions s
        JOIN staff_accounts a ON a.id=s.account_id
        LEFT JOIN employees e ON e.id=a.employee_id
        WHERE s.token_hash=? AND s.expires_at>? AND a.enabled=1 AND s.account_revision=a.revision
          AND (a.employee_id IS NULL OR (e.joined<=? AND (e.ended IS NULL OR e.ended>=?)))''',
                     (token_digest(token), int(time.time()), day, day)).fetchone()
    return public_user(row) if row else None


def new_session(db, aid):
    row = db.execute('SELECT * FROM staff_accounts WHERE id=?', (aid,)).fetchone()
    token = secrets.token_urlsafe(32)
    db.execute('INSERT INTO staff_sessions VALUES(?,?,?,?)',
               (token_digest(token), aid, row['revision'], int(time.time()) + SESSION_SECONDS))
    return public_user(row), token


def login(db, data, ip, old_token=''):
    """Return failures rather than raising, so failed-attempt counters COMMIT."""
    now = int(time.time())
    db.execute('DELETE FROM staff_sessions WHERE expires_at<=?', (now,))
    db.execute('DELETE FROM login_limits WHERE started_at<?', (now - 86400,))
    username = data.get('username', '')
    username = username.strip().lower() if isinstance(username, str) else ''
    pin = data.get('pin', '')
    buckets = [('user:' + hashlib.sha256(username.encode()).hexdigest(), 5),
               ('ip:' + hashlib.sha256(ip.encode()).hexdigest(), 30)]
    for bucket, threshold in buckets:
        db.execute('INSERT OR IGNORE INTO login_limits(bucket,started_at) VALUES(?,?)', (bucket, now))
        db.execute('UPDATE login_limits SET failures=0,started_at=? WHERE bucket=? AND started_at<=?',
                   (now, bucket, now - 900))
        limit = db.execute('SELECT * FROM login_limits WHERE bucket=?', (bucket,)).fetchone()
        if limit['failures'] >= threshold:
            return {'error': 'Too many sign-in attempts. Wait 15 minutes or ask your manager to reset access.'}, None, 429
    row = db.execute('SELECT * FROM staff_accounts WHERE username=?', (username,)).fetchone() if USERNAME.fullmatch(username) else None
    # The same work factor is used for unknown usernames to reduce account enumeration.
    dummy = f'pbkdf2_sha256${ITERATIONS}$' + '00' * 16 + '$' + '00' * 32
    verified = pin_matches(pin, row['pin_hash'] if row else dummy)
    day = datetime.now(IST).date().isoformat()
    eligible = True
    if row and row['employee_id']:
        employee = db.execute('SELECT joined,ended FROM employees WHERE id=?', (row['employee_id'],)).fetchone()
        eligible = bool(employee and employee['joined'] <= day and (not employee['ended'] or employee['ended'] >= day))
    if not row or not verified or not row['enabled'] or not eligible:
        for bucket, _ in buckets:
            db.execute('UPDATE login_limits SET failures=failures+1 WHERE bucket=?', (bucket,))
        return {'error': 'Incorrect Login ID or PIN, or access is unavailable. Contact your manager if needed.'}, None, 401
    if row['username'] == 'manager' and row['employee_id'] is None and row['must_change'] and ip not in ('127.0.0.1', '::1'):
        return {'error': 'Complete the first manager PIN setup on the hotel PC using the localhost address printed in the server window.'}, None, 403
    db.execute('DELETE FROM login_limits WHERE bucket=?', (buckets[0][0],))
    if old_token:
        db.execute('DELETE FROM staff_sessions WHERE token_hash=?', (token_digest(old_token),))
    user, token = new_session(db, row['id'])
    audit(db, user, 'sign_in')
    return {'role': user['role'], 'user': user}, token, 200


def change_pin(db, user, data, error):
    row = db.execute('SELECT * FROM staff_accounts WHERE id=?', (user['id'],)).fetchone()
    if not pin_matches(data.get('current_pin'), row['pin_hash']):
        raise error('Current PIN is incorrect', 403)
    new_pin = validate_pin(data.get('new_pin'), error)
    if pin_matches(new_pin, row['pin_hash']):
        raise error('Choose a new PIN different from your current PIN')
    db.execute('UPDATE staff_accounts SET pin_hash=?,must_change=0,revision=revision+1 WHERE id=?', (pin_hash(new_pin), user['id']))
    db.execute('DELETE FROM staff_sessions WHERE account_id=?', (user['id'],))
    audit(db, user, 'personal_pin_changed')
    return new_session(db, user['id'])


def access_state(db):
    accounts = [dict(row) for row in db.execute('''SELECT a.id,a.username,a.name,a.role,a.employee_id,a.enabled,a.must_change,a.revision,a.created_at,
        e.name AS employee_name FROM staff_accounts a LEFT JOIN employees e ON e.id=a.employee_id ORDER BY a.id''')]
    employees = [dict(row) for row in db.execute('SELECT id,name,job,ended FROM employees ORDER BY name,id')]
    activity = [dict(row) for row in db.execute('SELECT * FROM activity_audit ORDER BY id DESC LIMIT 100')]
    for item in activity:
        item['details'] = json.loads(item['details'])
    return {'accounts': accounts, 'employees': employees, 'activity': activity}


def manage_account(db, actor, data, error):
    if actor['role'] != 'manager' or actor['must_change']:
        raise error('Manager access required', 403)
    op = data.get('op')
    aid = data.get('id')
    if op == 'create':
        username = data.get('username', '')
        username = username.strip().lower() if isinstance(username, str) else ''
        if not USERNAME.fullmatch(username):
            raise error('Login ID must be 3 to 32 letters, digits, dots, hyphens or underscores')
        if db.execute('SELECT 1 FROM staff_accounts WHERE username=?', (username,)).fetchone():
            raise error('That Login ID already exists. Refresh the list before creating another.', 409)
        role = data.get('role')
        if role not in ROLES:
            raise error('Choose a valid access role')
        eid = data.get('employee_id')
        if isinstance(eid, bool) or not isinstance(eid, int):
            raise error('Choose the employee who will use this login')
        emp = db.execute('SELECT * FROM employees WHERE id=?', (eid,)).fetchone()
        day = datetime.now(IST).date().isoformat()
        if not emp or emp['joined'] > day or (emp['ended'] and emp['ended'] < day):
            raise error('Choose a current employee')
        if db.execute('SELECT 1 FROM staff_accounts WHERE employee_id=?', (eid,)).fetchone():
            raise error('This employee already has an account. Reset or enable that account instead.', 409)
        digest = pin_hash(validate_pin(data.get('pin'), error))
        aid = db.execute('INSERT INTO staff_accounts(username,name,role,employee_id,pin_hash) VALUES(?,?,?,?,?)',
                         (username, emp['name'], role, eid, digest)).lastrowid
        audit(db, actor, 'account_created', {'account_id': aid, 'login_id': username, 'access_role': role})
        return {'ok': True, 'id': aid}
    if isinstance(aid, bool) or not isinstance(aid, int):
        raise error('Choose an account')
    row = db.execute('SELECT * FROM staff_accounts WHERE id=?', (aid,)).fetchone()
    if not row:
        raise error('Account not found', 404)
    revision = data.get('expected_revision')
    if type(revision) is not int or revision != row['revision']:
        raise error('Account changed. Refresh the list and review again.', 409)
    if aid == actor['id']:
        raise error('Use Change my PIN for your own account. Another manager must change your access.', 409)
    if op == 'reset':
        digest = pin_hash(validate_pin(data.get('pin'), error))
        db.execute('UPDATE staff_accounts SET pin_hash=?,must_change=1,revision=revision+1 WHERE id=?', (digest, aid))
    elif op == 'access':
        role = data.get('role')
        enabled = data.get('enabled')
        if role not in ROLES or type(enabled) is not bool:
            raise error('Choose a valid role and access status')
        if row['role'] == 'manager' and row['enabled'] and (role != 'manager' or not enabled):
            if db.execute("SELECT COUNT(*) FROM staff_accounts WHERE role='manager' AND enabled=1").fetchone()[0] <= 1:
                raise error('At least one manager must remain enabled', 409)
        db.execute('UPDATE staff_accounts SET role=?,enabled=?,revision=revision+1 WHERE id=?', (role, int(enabled), aid))
    else:
        raise error('Unknown access action')
    db.execute('DELETE FROM staff_sessions WHERE account_id=?', (aid,))
    db.execute('DELETE FROM login_limits WHERE bucket=?', ('user:' + hashlib.sha256(row['username'].encode()).hexdigest(),))
    audit(db, actor, 'account_pin_reset' if op == 'reset' else 'account_access_changed',
          {'account_id': aid, 'login_id': row['username'], **({'access_role': data['role'], 'enabled': data['enabled']} if op == 'access' else {})})
    return {'ok': True, 'id': aid}
