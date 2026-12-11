"""Table-scoped guest proposals. Approval reuses the normal staff order path."""
from collections import OrderedDict, deque
from contextlib import closing
import hashlib
import io
import json
import re
import secrets
import threading
import time
import uuid
from urllib.parse import parse_qs, urlsplit

STAFF = ('manager', 'waiter', 'cashier')
_limiter = OrderedDict()
_rate_lock = threading.Lock()


def rate_limit(key, maximum, error):
    now = time.monotonic()
    with _rate_lock:
        events = _limiter.pop(key, deque())
        while events and events[0] < now - 60:
            events.popleft()
        if len(events) >= maximum:
            _limiter[key] = events
            raise error('Too many requests. Wait a minute and try again.', 429)
        events.append(now)
        _limiter[key] = events
        while len(_limiter) > 4096:
            _limiter.popitem(last=False)


def init(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS qr_settings(id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER NOT NULL DEFAULT 0);
        INSERT OR IGNORE INTO qr_settings(id,enabled) VALUES(1,0);
        CREATE TABLE IF NOT EXISTS qr_tables(table_id INTEGER PRIMARY KEY REFERENCES restaurant_tables(id),token TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS qr_sessions(
            id INTEGER PRIMARY KEY,table_id INTEGER NOT NULL REFERENCES restaurant_tables(id),
            visit_id INTEGER NOT NULL REFERENCES visits(id),token TEXT UNIQUE NOT NULL,
            join_code TEXT NOT NULL,expires_at INTEGER NOT NULL,ended INTEGER NOT NULL DEFAULT 0,
            bill_requested INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE UNIQUE INDEX IF NOT EXISTS qr_one_table_session ON qr_sessions(table_id) WHERE ended=0;
        CREATE TABLE IF NOT EXISTS qr_proposals(
            id INTEGER PRIMARY KEY,session_id INTEGER NOT NULL REFERENCES qr_sessions(id),
            request_key TEXT NOT NULL,signature TEXT NOT NULL,items TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',reason TEXT NOT NULL DEFAULT '',
            ticket_id INTEGER REFERENCES tickets(id),created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TEXT,UNIQUE(session_id,request_key));
        CREATE INDEX IF NOT EXISTS qr_pending ON qr_proposals(status,session_id);
        CREATE TABLE IF NOT EXISTS qr_actions(request_key TEXT PRIMARY KEY,actor_id INTEGER NOT NULL,
            signature TEXT NOT NULL,result TEXT NOT NULL);
    ''')

    # Existing QR-v1 empty seatings must also appear on the main floor after upgrade.
    db.execute("INSERT OR IGNORE INTO table_service_sessions(visit_id,table_id) SELECT s.visit_id,s.table_id FROM qr_sessions s JOIN visits v ON v.id=s.visit_id WHERE s.ended=0 AND s.expires_at>? AND v.status='open'", (int(time.time()),))


def enabled(db):
    return bool(db.execute('SELECT enabled FROM qr_settings WHERE id=1').fetchone()[0])


def integer(value, label, error, maximum=100):
    if type(value) is not int or not 1 <= value <= maximum:
        raise error('Choose a valid ' + label)
    return value


def key_of(data, error):
    key = data.get('request_key')
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9-]{16,64}', key):
        raise error('A unique request key is required')
    return key


def signature(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def session_open(db, session):
    if session['ended'] or session['expires_at'] <= time.time() or not enabled(db):
        return False
    visit = db.execute('SELECT status FROM visits WHERE id=?', (session['visit_id'],)).fetchone()
    floor = db.execute('SELECT phase FROM table_service_sessions WHERE visit_id=?', (session['visit_id'],)).fetchone()
    table = db.execute('SELECT operational_status FROM restaurant_tables WHERE id=?', (session['table_id'],)).fetchone()
    return bool(visit and visit['status'] == 'open' and table and table[0] == 'available' and (not floor or floor['phase'] == 'seated'))


def reconcile(db):
    for session in db.execute('SELECT * FROM qr_sessions WHERE ended=0').fetchall():
        if not session_open(db, session):
            db.execute('UPDATE qr_sessions SET ended=1 WHERE id=?', (session['id'],))
            if not db.execute('SELECT 1 FROM tickets WHERE visit_id=?', (session['visit_id'],)).fetchone() and not db.execute('SELECT 1 FROM bill_receipts WHERE visit_id=?', (session['visit_id'],)).fetchone():
                db.execute("UPDATE visits SET status='cancelled',closed_at=CURRENT_TIMESTAMP,revision=revision+1 WHERE id=? AND status='open'", (session['visit_id'],))
                db.execute("UPDATE table_service_sessions SET phase='released',revision=revision+1 WHERE visit_id=?", (session['visit_id'],))
            db.execute("UPDATE qr_proposals SET status='rejected',reason='Table ordering session closed',reviewed_at=CURRENT_TIMESTAMP WHERE session_id=? AND status='pending'", (session['id'],))


def guard_bill(db, visit_id, error):
    if db.execute("SELECT 1 FROM qr_proposals p JOIN qr_sessions s ON s.id=p.session_id WHERE s.visit_id=? AND p.status='pending' AND s.ended=0 AND s.expires_at>?", (visit_id, int(time.time()))).fetchone():
        raise error('Review pending customer QR requests before finalizing this bill.', 409)


def table_from_token(db, token, error):
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        raise error('Scan the table QR again.', 404)
    row = db.execute('SELECT * FROM qr_tables WHERE token=?', (token,)).fetchone()
    if not row:
        raise error('This table QR has been replaced. Ask your waiter.', 404)
    return row


def guest_session(db, token, error):
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        raise error('Ask the waiter for the current table code.', 401)
    session = db.execute('SELECT * FROM qr_sessions WHERE token=?', (token,)).fetchone()
    if not session or session['expires_at'] + 86400 <= time.time():
        raise error('Table access expired. Ask your waiter.', 401)
    return session


def menu(db, token, error):
    table = table_from_token(db, token, error)
    from billing import config
    merchant = config(db)
    active = db.execute('SELECT * FROM qr_sessions WHERE table_id=? AND ended=0', (table['table_id'],)).fetchone()
    items = [dict(row) for row in db.execute('''SELECT m.id,m.name,m.category,m.price_paise,m.available,mp.sha AS photo_sha
        FROM menu m LEFT JOIN menu_photos mp ON mp.item_id=m.id ORDER BY m.category,m.name''')]
    return {'restaurant': merchant.get('legal_name') or 'Restaurant', 'table': table['table_id'],
            'ordering_open': bool(active and session_open(db, active)), 'enabled': enabled(db), 'items': items,
            'price_note': 'Menu prices. Applicable tax, packing and approved discounts appear on the final bill.'}


def public_write(db, action, data, token, ip, error):
    if action == 'menu':
        return menu(db, data.get('table_token'), error)
    if action == 'join':
        table = table_from_token(db, data.get('table_token'), error)
        rate_limit(('join', ip, table['table_id']), 10, error)
        code = data.get('code')
        session = db.execute('SELECT * FROM qr_sessions WHERE table_id=? AND ended=0', (table['table_id'],)).fetchone()
        if not isinstance(code, str) or not session or not session_open(db, session) or not secrets.compare_digest(session['join_code'], code):
            raise error('Table code is incorrect or expired. Ask your waiter.', 403)
        return {'token': session['token'], 'table': table['table_id']}
    session = guest_session(db, token, error)
    if not session_open(db, session):
        raise error('Ordering is closed for this table session.', 409)
    if action == 'bill':
        if db.execute("SELECT 1 FROM qr_proposals WHERE session_id=? AND status='pending'", (session['id'],)).fetchone():
            raise error('Wait for the waiter to review your pending order first.', 409)
        db.execute('UPDATE qr_sessions SET bill_requested=1 WHERE id=?', (session['id'],))
        return {'ok': True}
    if action == 'cancel':
        proposal_id = integer(data.get('id'), 'request', error, 1000000000)
        proposal = db.execute('SELECT * FROM qr_proposals WHERE id=? AND session_id=?', (proposal_id, session['id'])).fetchone()
        if not proposal or proposal['status'] not in ('pending', 'cancelled'):
            raise error('Ask your waiter to change an accepted order.', 409)
        db.execute("UPDATE qr_proposals SET status='cancelled',reason='Cancelled by guest',reviewed_at=CURRENT_TIMESTAMP WHERE id=?", (proposal_id,))
        return {'ok': True}
    if action != 'order':
        raise error('Unknown guest action', 404)
    request_key = key_of(data, error)
    sig = signature(data)
    prior = db.execute('SELECT * FROM qr_proposals WHERE session_id=? AND request_key=?', (session['id'], request_key)).fetchone()
    if prior:
        if prior['signature'] != sig:
            raise error('This retry key belongs to a different order.', 409)
        return {'ok': True, 'id': prior['id'], 'status': prior['status']}
    if session['bill_requested']:
        raise error('Bill requested. Ask your waiter to reopen ordering.', 409)
    if db.execute("SELECT COUNT(*) FROM qr_proposals WHERE session_id=? AND status='pending'", (session['id'],)).fetchone()[0] >= 5:
        raise error('Your table has pending requests. Please wait for the waiter.', 409)
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 30:
        raise error('Select between 1 and 30 dishes')
    prepared = []
    ids = set()
    for item in items:
        if not isinstance(item, dict):
            raise error('Invalid item')
        item_id = integer(item.get('id'), 'dish', error, 1000000)
        quantity = integer(item.get('qty'), 'quantity', error, 50)
        note = item.get('note', '')
        if item_id in ids or not isinstance(note, str) or len(note) > 120:
            raise error('Use one row per dish and notes up to 120 characters')
        ids.add(item_id)
        row = db.execute('SELECT * FROM menu WHERE id=? AND available=1 AND price_paise>0', (item_id,)).fetchone()
        if not row or type(item.get('expected_unit_paise')) is not int or item['expected_unit_paise'] != row['price_paise']:
            raise error('Dish availability or price changed. Refresh the menu and review your cart.', 409)
        prepared.append({'id': item_id, 'name': row['name'], 'qty': quantity, 'note': note,
                         'expected_unit_paise': row['price_paise']})
    proposal_id = db.execute('INSERT INTO qr_proposals(session_id,request_key,signature,items) VALUES(?,?,?,?)',
                             (session['id'], request_key, sig, json.dumps(prepared))).lastrowid
    return {'ok': True, 'id': proposal_id, 'status': 'pending'}


def guest_status(db, token, error):
    session = guest_session(db, token, error)
    visit = db.execute('SELECT * FROM visits WHERE id=?', (session['visit_id'],)).fetchone()
    proposals = [dict(row) for row in db.execute('SELECT id,request_key,items,status,reason,ticket_id,created_at FROM qr_proposals WHERE session_id=? ORDER BY id', (session['id'],))]
    for p in proposals:
        p['items'] = json.loads(p['items'])
    tickets = []
    for ticket in db.execute('SELECT id,status FROM tickets WHERE visit_id=? ORDER BY id', (session['visit_id'],)):
        lines = [dict(row) for row in db.execute('SELECT name,qty,unit_paise,note,service_status FROM lines WHERE ticket_id=? ORDER BY id', (ticket['id'],))]
        tickets.append({'id': ticket['id'], 'status': ticket['status'], 'items': lines})
    from billing import quote
    invoice = db.execute('SELECT number,snapshot FROM invoices WHERE visit_id=?', (session['visit_id'],)).fetchone()
    raw = json.loads(invoice['snapshot']) if invoice else quote(db, visit)
    receipt_fields = ('subtotal_paise', 'discount_paise', 'taxable_paise', 'cgst_paise', 'sgst_paise', 'tax_paise', 'total_paise', 'packing_paise', 'issued_at')
    bill = {k: raw.get(k, 0) for k in receipt_fields}
    bill.update(final=bool(invoice), number=invoice['number'] if invoice else None)
    merchant = raw.get('merchant', {})
    bill['merchant'] = {k: merchant.get(k, '') for k in ('legal_name', 'address', 'gstin')}
    payments = [dict(row) for row in db.execute('SELECT method,amount_paise FROM bill_receipts WHERE visit_id=? ORDER BY id', (session['visit_id'],))]
    bill['refunds'] = [dict(r) for r in db.execute('SELECT method,amount_paise FROM bill_refunds WHERE visit_id=? ORDER BY id', (session['visit_id'],))]
    bill['payments'] = payments
    bill['received_paise'] = sum(p['amount_paise'] for p in payments)
    bill['due_paise'] = max(0, bill['total_paise'] - bill['received_paise'])
    return {'table': session['table_id'], 'ordering_open': session_open(db, session), 'bill_requested': bool(session['bill_requested']),
            'requests': proposals, 'tickets': tickets, 'bill': bill}


def staff_state(db, origin):
    tables = []
    for row in db.execute('SELECT t.*,r.capacity,r.operational_status FROM qr_tables t JOIN restaurant_tables r ON r.id=t.table_id ORDER BY t.table_id'):
        item = dict(row)
        session = db.execute('SELECT * FROM qr_sessions WHERE table_id=? AND ended=0', (row['table_id'],)).fetchone()
        item['session'] = dict(session) if session and session_open(db, session) else None
        if item['session']:
            item['session'].pop('token')
        if session and item['session']:
            states = db.execute("SELECT l.service_status,COUNT(*) AS n FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND t.status!='cancelled' AND l.qty>0 GROUP BY l.service_status", (session['visit_id'],)).fetchall()
            item['kitchen_summary'] = ', '.join(str(r['n']) + ' ' + r['service_status'] for r in states)
        item['url'] = origin + '/guest#' + row['token']
        item.pop('token')
        tables.append(item)
    requests = []
    for row in db.execute("SELECT p.*,s.table_id,s.visit_id FROM qr_proposals p JOIN qr_sessions s ON s.id=p.session_id WHERE p.status='pending' AND s.ended=0 AND s.expires_at>? ORDER BY p.id", (int(time.time()),)):
        item = dict(row)
        item['items'] = json.loads(item['items'])
        item.pop('signature')
        requests.append(item)
    from floor_flow import snapshot
    floor = {r['table_id']: r for r in snapshot(db)}
    for t in tables:
        t['floor'] = floor.get(t['table_id'])
    existing=[dict(r) for r in db.execute('SELECT id,capacity,operational_status FROM restaurant_tables ORDER BY id')]
    return {'enabled': enabled(db), 'tables': tables, 'requests': requests, 'restaurant_tables': existing}


def staff_write(db, data, actor, error):
    from access import audit
    from floor_data import guard_table
    from floor_flow import guard
    from reliability import place_order
    key = key_of(data, error)
    sig = signature(data)
    prior = db.execute('SELECT * FROM qr_actions WHERE request_key=?', (key,)).fetchone()
    if prior:
        if prior['actor_id'] != actor['id'] or prior['signature'] != sig:
            raise error('Action key belongs to another request.', 409)
        return json.loads(prior['result'])
    reconcile(db)
    action = data.get('action')
    result = {'ok': True}
    if action in ('enable', 'register', 'rotate') and actor['role'] != 'manager':
        raise error('Manager access required', 403)
    if action == 'enable':
        if type(data.get('enabled')) is not bool:
            raise error('Choose enabled or disabled')
        db.execute('UPDATE qr_settings SET enabled=? WHERE id=1', (int(data['enabled']),))
        reconcile(db)
    elif action == 'register':
        table = integer(data.get('table'), 'table', error)
        db.execute('INSERT OR IGNORE INTO restaurant_tables(id) VALUES(?)', (table,))
        db.execute('INSERT OR IGNORE INTO qr_tables(table_id,token) VALUES(?,?)', (table, secrets.token_urlsafe(24)))
    elif action in ('accept', 'reject'):
        proposal_id = integer(data.get('id'), 'request', error, 1000000000)
        proposal = db.execute('SELECT * FROM qr_proposals WHERE id=?', (proposal_id,)).fetchone()
        if not proposal:
            raise error('Customer request not found', 404)
        if proposal['status'] != 'pending':
            raise error('This customer request was already reviewed. Refresh.', 409)
        session = db.execute('SELECT * FROM qr_sessions WHERE id=?', (proposal['session_id'],)).fetchone()
        if not session_open(db, session):
            raise error('This table session closed. Refresh.', 409)
        reason = data.get('reason', '')
        if not isinstance(reason, str) or len(reason) > 160:
            raise error('Reason must be under 160 characters')
        if action == 'accept':
            items = json.loads(proposal['items'])
            result = place_order(db, {'request_key': 'qr-' + str(uuid.uuid4()), 'table': session['table_id'],
                                     'expected_visit_id': session['visit_id'], 'items': items}, actor['role'], error)
            db.execute("UPDATE qr_proposals SET status='accepted',ticket_id=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=?", (result['ticket_id'], proposal_id))
        else:
            db.execute("UPDATE qr_proposals SET status='rejected',reason=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=?", (reason or 'Please ask your waiter', proposal_id))
    elif action in ('start', 'end', 'resume', 'rotate'):
        table = integer(data.get('table'), 'table', error)
        if not db.execute('SELECT 1 FROM qr_tables WHERE table_id=?', (table,)).fetchone():
            raise error('Manager must register this QR table first', 404)
        session = db.execute('SELECT * FROM qr_sessions WHERE table_id=? AND ended=0', (table,)).fetchone()
        if data.get('expected_session_id') != (session['id'] if session else None):
            raise error('Table session changed. Refresh before acting.', 409)
        if action == 'start':
            if not enabled(db):
                raise error('Manager must enable QR ordering first.', 409)
            guard_table(db, table, error)
            guard(db, table, error)
            if not session:
                guests = integer(data.get('guests'), 'guest count', error)
                visit = db.execute("SELECT id FROM visits WHERE table_no=? AND status='open'", (table,)).fetchone()
                visit_id = visit['id'] if visit else db.execute('INSERT INTO visits(table_no,guest_count) VALUES(?,?)', (table, guests)).lastrowid
                db.execute('INSERT OR IGNORE INTO table_service_sessions(visit_id,table_id) VALUES(?,?)', (visit_id, table))
                db.execute('INSERT INTO qr_sessions(table_id,visit_id,token,join_code,expires_at) VALUES(?,?,?,?,?)',
                           (table, visit_id, secrets.token_urlsafe(32), str(secrets.randbelow(900000) + 100000), int(time.time()) + 21600))
        elif action == 'resume':
            if not session or not session_open(db, session):
                raise error('No active ordering session', 409)
            db.execute('UPDATE qr_sessions SET bill_requested=0 WHERE id=?', (session['id'],))
        else:
            if session:
                db.execute('UPDATE qr_sessions SET ended=1 WHERE id=?', (session['id'],))
                db.execute("UPDATE qr_proposals SET status='rejected',reason='Table session ended',reviewed_at=CURRENT_TIMESTAMP WHERE session_id=? AND status='pending'", (session['id'],))
                # An unused QR seating can be removed from active service without erasing history.
                if not db.execute('SELECT 1 FROM tickets WHERE visit_id=?', (session['visit_id'],)).fetchone() and not db.execute('SELECT 1 FROM bill_receipts WHERE visit_id=?', (session['visit_id'],)).fetchone():
                    db.execute("UPDATE visits SET status='cancelled',closed_at=CURRENT_TIMESTAMP,revision=revision+1 WHERE id=? AND status='open'", (session['visit_id'],))
                    db.execute("UPDATE table_service_sessions SET phase='released',revision=revision+1 WHERE visit_id=?", (session['visit_id'],))
            if action == 'rotate':
                db.execute('UPDATE qr_tables SET token=? WHERE table_id=?', (secrets.token_urlsafe(24), table))
    else:
        raise error('Unknown QR action', 404)
    audit(db, actor, 'qr_' + action, {k: data[k] for k in ('table', 'id', 'enabled') if k in data}, 'qr:' + key)
    db.execute('INSERT INTO qr_actions VALUES(?,?,?,?)', (key, actor['id'], sig, json.dumps(result)))
    return result


def send_bytes(handler, body, content_type):
    handler.send_response(200)
    handler.send_header('Content-Type', content_type)
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Referrer-Policy', 'no-referrer')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def get_route(handler, path, app):
    if path in ('/guest', '/qr-staff'):
        send_bytes(handler, (app.ROOT / ('qr_guest.html' if path == '/guest' else 'qr_staff.html')).read_bytes(), 'text/html; charset=utf-8')
        return True
    if path == '/api/qr-staff':
        handler.require(*STAFF)
        with closing(app.connect()) as db:
            db.execute('BEGIN')
            handler.send_json(staff_state(db, app.PUBLIC_ORIGIN or 'http://' + handler.headers.get('Host', '')))
        return True
    if path == '/api/qr-image':
        handler.require(*STAFF)
        params = parse_qs(urlsplit(handler.path).query)
        table = params.get('table', [''])[0]
        if not table.isdigit():
            raise app.ApiError('Choose a valid table')
        with closing(app.connect()) as db:
            row = db.execute('SELECT token FROM qr_tables WHERE table_id=?', (int(table),)).fetchone()
            if not row:
                raise app.ApiError('Table QR not registered', 404)
        import qrcode
        import qrcode.image.svg
        url = (app.PUBLIC_ORIGIN or 'http://' + handler.headers.get('Host', '')) + '/guest#' + row['token']
        output = io.BytesIO()
        qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, border=4).save(output)
        send_bytes(handler, output.getvalue(), 'image/svg+xml')
        return True
    if path == '/api/qr-public/photo':
        with closing(app.connect()) as db:
            table_from_token(db, handler.headers.get('X-QR-Table', ''), app.ApiError)
            params = parse_qs(urlsplit(handler.path).query)
            raw_id = params.get('id', [''])[0]
            if not raw_id.isdigit() or not db.execute('SELECT 1 FROM menu WHERE id=? AND available=1', (int(raw_id),)).fetchone():
                raise app.ApiError('Photo unavailable', 404)
            body = app.menu_photos.get(db, params, app.ApiError)
        send_bytes(handler, body, 'image/jpeg')
        return True
    if path == '/api/qr-public/status':
        rate_limit(('status', handler.client_address[0], handler.headers.get('Authorization', '')[:100]), 30, app.ApiError)
        token = handler.headers.get('Authorization', '').removeprefix('Bearer ')
        with closing(app.connect()) as db:
            db.execute('BEGIN')
            handler.send_json(guest_status(db, token, app.ApiError))
        return True
    return False


def post_route(handler, path, data, app):
    if not path.startswith('/api/qr-public/') and path != '/api/qr-staff':
        return False
    ip = handler.client_address[0]
    rate_limit(('public-ip', ip), 1800, app.ApiError)
    with closing(app.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        reconcile(db)
        if path == '/api/qr-staff':
            handler._locked_user = handler.user(db)
            handler.require(*STAFF)
            handler.expect_account(handler._locked_user)
            result = staff_write(db, data, handler._locked_user, app.ApiError)
            app.floor_flow.reconcile(db)
        else:
            token = handler.headers.get('Authorization', '').removeprefix('Bearer ')
            action = path.rsplit('/', 1)[-1]
            rate_limit(('guest-write', ip, token[:100], action), 30, app.ApiError)
            result = public_write(db, action, data, token, ip, app.ApiError)
    handler.send_json(result)
    return True
