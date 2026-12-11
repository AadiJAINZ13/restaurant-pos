"""Release checks, local instance identity, and durable retry-safe checkout/order writes."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from recipes import capture_recipe
from billing import quote as bill_quote, issue_invoice

VERSION='0.20.0'
PRODUCT='3moms-hotel'
STARTED=time.monotonic()


def settings(root):
    path=Path(root)/'hotel-settings.json'
    if not path.exists():
        data={'install_id':str(uuid.uuid4()),'port':8020}
        try:
            with path.open('x',encoding='utf-8') as f:json.dump(data,f,indent=2)
        except FileExistsError:pass
    for attempt in range(10):
        try:
            data=json.loads(path.read_text(encoding='utf-8'));break
        except json.JSONDecodeError:
            if attempt==9:raise
            time.sleep(.03)
    uuid.UUID(data['install_id'])
    if isinstance(data.get('port'),bool) or not isinstance(data.get('port'),int) or not 1024<=data['port']<=65535:
        raise ValueError('Invalid hotel-settings.json port')
    return data


def verify_frontend(root):
    for name in ('menu-foods.png','menu-foods-extra.png','login-restaurant.png','dining-table.png'):
        with (Path(root)/name).open('rb') as asset:
            if asset.read(8)!=b'\x89PNG\r\n\x1a\n':raise RuntimeError('Menu photo asset missing or invalid. Install the complete image update.')
    for name in ('theme.js','theme.css','parcels.js','parcels.css'):
        if not (Path(root)/name).read_text(encoding='utf-8').strip():raise RuntimeError('Theme asset missing or empty. Install the complete update.')
    page=(Path(root)/'index.html').read_text(encoding='utf-8-sig')
    if f'<meta name="hotel-version" content="{VERSION}">' not in page:
        raise RuntimeError('Frontend/backend version mismatch. Run INSTALL-UPDATE.cmd from the complete update folder.')


def init_reliability(db):
    if 'guest_count' not in {r[1] for r in db.execute('PRAGMA table_info(visits)')}:db.execute('ALTER TABLE visits ADD COLUMN guest_count INTEGER CHECK(guest_count IS NULL OR guest_count BETWEEN 1 AND 100)')
    db.executescript('''CREATE TABLE IF NOT EXISTS safe_operations (
      request_key TEXT PRIMARY KEY, kind TEXT NOT NULL, signature TEXT NOT NULL,
      status TEXT NOT NULL, result TEXT NOT NULL, role TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );''')


def allowed(kind,role,error):
    permitted={'order':('manager','waiter','cashier'),'payment':('manager','cashier'),'record':('manager','cashier'),'guests':('manager','waiter','cashier'),'due':('manager','cashier')}
    if kind not in permitted or role not in permitted[kind]:raise error('This role cannot perform that operation',403)


def identity(kind,data,error):
    key=data.get('request_key')
    if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9-]{16,64}',key):raise error('A unique request key is required. Refresh this app.',400)
    sig=hashlib.sha256((kind+json.dumps(data,sort_keys=True,separators=(',',':'))).encode()).hexdigest()
    return key,sig


def replay(db,kind,data,role,error):
    allowed(kind,role,error);key,sig=identity(kind,data,error)
    row=db.execute('SELECT * FROM safe_operations WHERE request_key=?',(key,)).fetchone()
    if row:
        if row['kind']!=kind or row['signature']!=sig:raise error('This request key belongs to a different operation',409)
        if row['status']=='cancelled':raise error('This unsent operation was cancelled. Review before creating a new request.',409)
        return json.loads(row['result'])
    return None


def save(db,kind,data,result,role,error):
    key,sig=identity(kind,data,error)
    db.execute('INSERT INTO safe_operations(request_key,kind,signature,status,result,role) VALUES(?,?,?,\'completed\',?,?)',(key,kind,sig,json.dumps(result),role))
    return result


def integer(value,label,error,low=1,high=10000000000):
    if isinstance(value,bool) or not isinstance(value,int) or not low<=value<=high:raise error('Invalid '+label)
    return value


def place_order(db,data,role,error):
    prior=replay(db,'order',data,role,error)
    if prior is not None:return prior
    table=integer(data.get('table'),'table number',error,1,100)
    if 'expected_visit_id' not in data:raise error('Bill context missing. Refresh the table before ordering.',409)
    expected=data['expected_visit_id']
    if expected is not None:integer(expected,'expected bill ID',error)
    visit=db.execute("SELECT id FROM visits WHERE table_no=? AND status='open'",(table,)).fetchone()
    if (visit['id'] if visit else None)!=expected:raise error('The table bill changed. Refresh and confirm the current customer before sending.',409)
    from floor_data import guard_table
    guard_table(db,table,error)
    from floor_flow import guard
    guard(db,table,error)
    items=data.get('items')
    if not isinstance(items,list) or not 1<=len(items)<=30:raise error('Select between 1 and 30 items')
    prepared=[]
    for item in items:
        if not isinstance(item,dict):raise error('Invalid order item')
        iid=integer(item.get('id'),'menu item',error,1,1000000)
        qty=integer(item.get('qty'),'quantity',error,1,50)
        note=item.get('note','')
        if not isinstance(note,str) or len(note)>120:raise error('Kitchen note must be under 120 characters')
        menu=db.execute('SELECT * FROM menu WHERE id=? AND available=1 AND price_paise>0',(iid,)).fetchone()
        if not menu:raise error('Selected item is unavailable or has no confirmed price')
        if integer(item.get('expected_unit_paise'),'reviewed item price',error) != menu['price_paise']:raise error('Menu price changed. Refresh and review the item before sending.',409)
        prepared.append((menu,qty,note))
    guests=integer(data.get('guest_count'),'guest count',error,1,100) if not visit else None
    vid=visit['id'] if visit else db.execute('INSERT INTO visits(table_no,guest_count) VALUES(?,?)',(table,guests)).lastrowid
    tid=db.execute('INSERT INTO tickets(visit_id) VALUES(?)',(vid,)).lastrowid
    for menu,qty,note in prepared:
        lid=db.execute('INSERT INTO lines(ticket_id,item_id,name,unit_paise,qty,note) VALUES(?,?,?,?,?,?)',(tid,menu['id'],menu['name'],menu['price_paise'],qty,note)).lastrowid
        capture_recipe(db,lid,menu['id'])
    db.execute('UPDATE visits SET revision=revision+1 WHERE id=?',(vid,))
    return save(db,'order',data,{'state':'saved','ticket_id':tid,'visit_id':vid,'table':table,'saved_at':datetime.now(timezone.utc).isoformat(timespec='seconds')},role,error)


def settle_bill(db,data,role,error):
    prior=replay(db,'payment',data,role,error)
    if prior is not None:return prior
    vid=integer(data.get('visit_id'),'bill ID',error)
    from online_orders import guard
    guard(db,vid,error)
    table=integer(data.get('table'),'table number',error,0,100)
    revision=integer(data.get('expected_revision'),'bill revision',error,0)
    expected=integer(data.get('expected_total_paise'),'reviewed bill amount',error,0)
    method=data.get('payment')
    from payments import portions,record_initial
    if 'payments' not in data and method not in ('Cash','UPI','Card'):raise error('Choose a valid payment method')
    visit=db.execute("SELECT * FROM visits WHERE id=? AND table_no=? AND status='open'",(vid,table)).fetchone()
    if visit and table==0 and visit['order_type']!='parcel':raise error('Invalid parcel bill',409)
    if not visit:raise error('That exact bill is already closed or no longer open. Review bill history before retrying.',409)
    if visit['revision']!=revision:raise error('Bill changed. Refresh and review its latest amount.',409)
    if db.execute("SELECT 1 FROM order_requests WHERE visit_id=? AND status='pending'",(vid,)).fetchone():raise error('Manager must review pending bill changes before settlement.',409)
    from qr_orders import guard_bill
    guard_bill(db,vid,error)
    from checkout_guard import require_ready
    require_ready(db,visit,error)
    q=bill_quote(db,visit);total=q['total_paise']
    if q['discount_capped']:raise error('Items changed and the saved discount exceeds the subtotal. Ask the manager to review the discount.',409)
    if q['subtotal_paise']<=0:raise error('An empty order cannot be paid',409)
    if total!=expected:raise error('Bill total changed. Refresh and review before payment.',409)
    if q['gst_enabled'] or q['discount_paise'] or 'expected_quote_key' in data:
        if data.get('expected_quote_key')!=q['quote_key']:raise error('Tax, discount or bill details changed. Refresh and review before payment.',409)
    original_data=data
    rows=portions(data,total,error,legacy=True)
    outstanding=record_initial(db,vid,total,data,rows,error)
    method='Due' if not rows and outstanding else rows[0]['method'] if len(rows)==1 else 'Split' if rows else 'Cash'
    data={**data,'payment':method,'payment_rows':rows,'due_paise':outstanding}
    invoice=issue_invoice(db,visit,q,data,role,error)
    db.execute("UPDATE visits SET status='closed',closed_at=CURRENT_TIMESTAMP,payment=?,total_paise=?,revision=revision+1 WHERE id=?",(method,total,vid))
    return save(db,'payment',original_data,{'state':'recorded','visit_id':vid,'table':table,'total_paise':total,'payment':method,'invoice_number':invoice['invoice_number']},role,error)



def operation_status(db,key,role,error):
    if not re.fullmatch('[A-Za-z0-9-]{16,64}',key):raise error('Invalid operation key')
    row=db.execute('SELECT * FROM safe_operations WHERE request_key=?',(key,)).fetchone()
    if not row:return {'found':False}
    allowed(row['kind'],role,error)
    if role=='cashier' and row['kind']=='record' and json.loads(row['result']).get('record_path')!='menu':raise error('Manager record status required',403)
    return {'found':True,'kind':row['kind'],'status':row['status'],'result':json.loads(row['result'])}


def cancel_operation(db,data,role,error):
    kind=data.get('kind');payload=data.get('payload')
    if not isinstance(payload,dict):raise error('Invalid pending operation')
    allowed(kind,role,error);key,sig=identity(kind,payload,error)
    row=db.execute('SELECT * FROM safe_operations WHERE request_key=?',(key,)).fetchone()
    if row:
        if row['signature']!=sig or row['kind']!=kind:raise error('Pending operation does not match',409)
        return {'status':row['status'],'result':json.loads(row['result'])}
    # The same transaction lock serializes this tombstone with an in-flight original request.
    result={'state':'cancelled','request_key':key,'record_path':payload.get('path') if kind=='record' else None}
    db.execute('INSERT INTO safe_operations(request_key,kind,signature,status,result,role) VALUES(?,?,?,\'cancelled\',?,?)',(key,kind,sig,json.dumps(result),role))
    return {'status':'cancelled','result':result}


def update_guests(db,data,role,error):
    prior=replay(db,'guests',data,role,error)
    if prior is not None:return prior
    vid=integer(data.get('visit_id'),'bill ID',error)
    from online_orders import guard
    guard(db,vid,error)
    rev=integer(data.get('expected_revision'),'bill revision',error,0)
    guests=integer(data.get('guest_count'),'guest count',error,1,100)
    row=db.execute("SELECT * FROM visits WHERE id=? AND status='open'",(vid,)).fetchone()
    if not row or row['revision']!=rev:raise error('Table changed. Refresh and review the current guests.',409)
    db.execute('UPDATE visits SET guest_count=?,revision=revision+1 WHERE id=?',(guests,vid))
    return save(db,'guests',data,{'ok':True,'visit_id':vid,'guest_count':guests,'message':'Guest count updated'},role,error)
