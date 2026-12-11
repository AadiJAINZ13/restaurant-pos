"""Party-order planning with immutable payment/refund records."""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
STATES = ('draft', 'confirmed', 'preparing', 'ready', 'completed', 'cancelled')


def init_bulk(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS bulk_orders (
          id INTEGER PRIMARY KEY, customer TEXT NOT NULL, phone TEXT NOT NULL,
          event TEXT NOT NULL, guests INTEGER NOT NULL, prep_at TEXT NOT NULL,
          due_at TEXT NOT NULL, fulfillment TEXT NOT NULL, address TEXT NOT NULL,
          notes TEXT NOT NULL, total_paise INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'confirmed', version INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS bulk_lines (
          id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES bulk_orders(id),
          name TEXT NOT NULL, qty INTEGER NOT NULL, unit_paise INTEGER NOT NULL,
          note TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS bulk_payments (
          id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES bulk_orders(id),
          kind TEXT NOT NULL, amount_paise INTEGER NOT NULL, method TEXT NOT NULL,
          note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS bulk_requests (
          request_key TEXT PRIMARY KEY, signature TEXT NOT NULL, response TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS bulk_deadline ON bulk_orders(prep_at);
        CREATE INDEX IF NOT EXISTS bulk_payment_order ON bulk_payments(order_id);
    ''')


def text_field(data, key, maxlen, error, required=False):
    value = data.get(key, '')
    if not isinstance(value, str) or len(value.strip()) > maxlen or (required and not value.strip()):
        raise error('Enter a valid ' + key.replace('_', ' '))
    return value.strip()


def integer(value, error, label, low=0, high=100000000):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise error('Enter a valid ' + label)
    return value


def deadline(value, error):
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M').replace(tzinfo=IST)
    except (ValueError, TypeError):
        raise error('Choose valid preparation and fulfillment deadlines (India time)')


def received(db, oid):
    return db.execute("SELECT COALESCE(SUM(CASE WHEN kind='payment' THEN amount_paise ELSE -amount_paise END),0) FROM bulk_payments WHERE order_id=?", (oid,)).fetchone()[0]


def bulk_state(db, role):
    now = datetime.now(IST)
    # Kitchens see confirmed work and item quantities, without customer/financial details.
    sql = 'SELECT * FROM bulk_orders'
    if role == 'kitchen':
        sql += " WHERE status IN ('confirmed','preparing','ready')"
    orders = []
    for row in db.execute(sql + ' ORDER BY prep_at,id'):
        order = dict(row)
        order['lines'] = [dict(x) for x in db.execute('SELECT * FROM bulk_lines WHERE order_id=? ORDER BY id', (order['id'],))]
        order['overdue'] = order['status'] in ('confirmed','preparing') and datetime.fromisoformat(order['prep_at']) < now
        if role == 'kitchen':
            order['lines'] = [{key: line[key] for key in ('name','qty','note')} for line in order['lines']]
            order = {key: order[key] for key in ('id','event','guests','prep_at','due_at','fulfillment','status','version','lines','overdue','notes')}
        else:
            order['payments'] = [dict(x) for x in db.execute('SELECT * FROM bulk_payments WHERE order_id=? ORDER BY id', (order['id'],))]
            order['received_paise'] = received(db, order['id'])
            order['balance_paise'] = 0 if order['status']=='cancelled' else order['total_paise'] - order['received_paise']
        orders.append(order)
    return {'orders': orders, 'now': now.isoformat(timespec='seconds'), 'timezone': 'Asia/Kolkata'}


def bulk_mutate(db, path, data, role, error):
    key = data.get('request_key')
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9-]{16,64}', key):
        raise error('Missing request key. Refresh and try again')
    signature = hashlib.sha256((role + path + json.dumps(data, sort_keys=True)).encode()).hexdigest()
    prev = db.execute('SELECT * FROM bulk_requests WHERE request_key=?', (key,)).fetchone()
    if prev:
        if prev['signature'] != signature:
            raise error('Request key already used for a different action', 409)
        return json.loads(prev['response'])
    if path == '/api/bulk-save' and role != 'manager':
        raise error('Only the manager can create or edit party orders', 403)
    oid = data.get('id')
    current = None
    if oid is not None:
        integer(oid, error, 'order ID', 1)
        current = db.execute('SELECT * FROM bulk_orders WHERE id=?', (oid,)).fetchone()
        if not current:
            raise error('Party order not found', 404)
        if type(data.get('version')) is not int or data['version'] != current['version']:
            raise error('This order changed. Refresh and review it again', 409)
    elif path != '/api/bulk-save':
        raise error('Choose an order first')
    if path == '/api/bulk-save':
        if current and current['status'] not in ('draft', 'confirmed'):
            raise error('Items and deadlines can only be edited before preparation starts', 409)
        customer = text_field(data, 'customer', 80, error, True)
        phone = text_field(data, 'phone', 24, error, True)
        if not re.fullmatch(r'[+0-9 ()-]{7,24}', phone) or len(re.sub(r'\D', '', phone)) < 7:
            raise error('Enter a valid customer phone number')
        event = text_field(data, 'event', 100, error, True)
        guests = integer(data.get('guests'), error, 'guest count', 1, 100000)
        prep, due = deadline(data.get('prep_at'), error), deadline(data.get('due_at'), error)
        if prep > due:
            raise error('Preparation deadline must be before pickup/delivery time')
        if not current and due <= datetime.now(IST):
            raise error('New party orders need a future pickup/delivery time')
        fulfillment = data.get('fulfillment')
        if fulfillment not in ('Pickup','Delivery'):
            raise error('Choose pickup or delivery')
        address = text_field(data, 'address', 400, error, fulfillment == 'Delivery')
        notes = text_field(data, 'notes', 500, error)
        items = data.get('lines')
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise error('Add between 1 and 100 order items')
        lines, total = [], 0
        for item in items:
            if not isinstance(item, dict):
                raise error('Invalid order item')
            name = text_field(item, 'name', 80, error, True)
            qty = integer(item.get('qty'), error, 'item quantity', 1, 10000)
            price = integer(item.get('unit_paise'), error, 'item price', 1)
            note = text_field(item, 'note', 160, error)
            total += qty * price
            if total > 10000000000:
                raise error('Order total is too large')
            lines.append((name, qty, price, note))
        if current and total < received(db, oid):
            raise error('New total is below payments received. Record the required refund first', 409)
        if current:
            db.execute('''UPDATE bulk_orders SET customer=?,phone=?,event=?,guests=?,prep_at=?,due_at=?,fulfillment=?,address=?,notes=?,total_paise=?,version=version+1 WHERE id=?''',
                       (customer,phone,event,guests,prep.isoformat(timespec='minutes'),due.isoformat(timespec='minutes'),fulfillment,address,notes,total,oid))
            db.execute('DELETE FROM bulk_lines WHERE order_id=?', (oid,))
        else:
            oid = db.execute('''INSERT INTO bulk_orders(customer,phone,event,guests,prep_at,due_at,fulfillment,address,notes,total_paise)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (customer,phone,event,guests,prep.isoformat(timespec='minutes'),due.isoformat(timespec='minutes'),fulfillment,address,notes,total)).lastrowid
        db.executemany('INSERT INTO bulk_lines(order_id,name,qty,unit_paise,note) VALUES(?,?,?,?,?)', [(oid,)+line for line in lines])
    elif path == '/api/bulk-payment':
        if role not in ('manager','cashier'):
            raise error('Only the manager or cashier can record payments', 403)
        if current['status'] == 'cancelled':
            raise error('Cancelled orders cannot receive payments', 409)
        kind = data.get('kind')
        amount = integer(data.get('amount_paise'), error, 'payment amount', 1, 10000000000)
        method = data.get('method')
        if kind not in ('payment','refund') or method not in ('Cash','UPI','Card','Bank'):
            raise error('Choose a valid payment kind and method')
        paid = received(db, oid)
        if kind == 'payment' and amount > current['total_paise'] - paid:
            raise error('Payment exceeds remaining balance', 409)
        if kind == 'refund' and (amount > paid or current['status'] == 'completed'):
            raise error('Refund exceeds received payments, or the order is completed', 409)
        note = text_field(data, 'note', 160, error)
        db.execute('INSERT INTO bulk_payments(order_id,kind,amount_paise,method,note) VALUES(?,?,?,?,?)', (oid,kind,amount,method,note))
        db.execute('UPDATE bulk_orders SET version=version+1 WHERE id=?', (oid,))
    elif path == '/api/bulk-status':
        status = data.get('status')
        transitions = {'draft': ('confirmed','cancelled'), 'confirmed': ('preparing','cancelled'), 'preparing': ('ready',), 'ready': ('completed',)}
        if not isinstance(status, str) or status not in transitions.get(current['status'], ()):
            raise error('Invalid order status change', 409)
        if role == 'kitchen' and status not in ('preparing','ready'):
            raise error('Kitchen can only start preparation or mark orders ready', 403)
        if role not in ('manager','kitchen'):
            raise error('Only manager and kitchen can update order progress', 403)
        paid = received(db, oid)
        if status == 'cancelled' and paid:
            raise error('Refund all received payments before cancellation', 409)
        if status == 'completed' and paid != current['total_paise']:
            raise error('Collect remaining balance before completing the order', 409)
        db.execute('UPDATE bulk_orders SET status=?,version=version+1 WHERE id=?', (status,oid))
    else:
        raise error('Not found', 404)
    response = {'ok': True, 'id': oid}
    db.execute('INSERT INTO bulk_requests(request_key,signature,response) VALUES(?,?,?)', (key, signature, json.dumps(response)))
    return response
