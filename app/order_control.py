"""Manager-approved order corrections, cancellations, and refund ledger."""
import hashlib
import json
import re
from billing import quote as bill_quote, refund_tax
from recipes import correct_line_recipe, cancel_visit_recipe, line_info


def init_controls(db):
    columns = {row[1] for row in db.execute('PRAGMA table_info(visits)')}
    if 'revision' not in columns:
        db.execute('ALTER TABLE visits ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
    db.executescript('''
      CREATE TABLE IF NOT EXISTS order_audit (
        id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(id), ticket_id INTEGER,
        kind TEXT NOT NULL, role TEXT NOT NULL, reason TEXT NOT NULL,
        before_json TEXT NOT NULL, after_json TEXT NOT NULL,
        kitchen_ack_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
      );
      CREATE TABLE IF NOT EXISTS order_requests (
        id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(id), role TEXT NOT NULL,
        payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', review_reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, reviewed_at TEXT
      );
      CREATE TABLE IF NOT EXISTS bill_refunds (
        id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(id), amount_paise INTEGER NOT NULL,
        method TEXT NOT NULL, reason TEXT NOT NULL, role TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
      );
      CREATE INDEX IF NOT EXISTS refunds_time ON bill_refunds(created_at);
      CREATE TABLE IF NOT EXISTS control_requests (
        request_key TEXT PRIMARY KEY, signature TEXT NOT NULL, response TEXT NOT NULL
      );
    ''')


def integer(v, label, error, low=0, high=10000000000):
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise error('Enter a valid '+label)
    return v


def reason(v, error):
    if not isinstance(v, str) or not 3 <= len(v.strip()) <= 240:
        raise error('Enter a reason between 3 and 240 characters')
    return v.strip()


def visit(db, data, error):
    oid = integer(data.get('visit_id'), 'bill ID', error, 1)
    from online_orders import guard
    guard(db,oid,error)
    v = db.execute('SELECT * FROM visits WHERE id=?', (oid,)).fetchone()
    if not v:
        raise error('Bill not found', 404)
    rev = integer(data.get('revision'), 'bill revision', error)
    if rev != v['revision']:
        raise error('This bill changed. Close this form and review it again', 409)
    return dict(v)


def total(db, oid):
    return db.execute('SELECT COALESCE(SUM(l.qty*l.unit_paise),0) FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=?', (oid,)).fetchone()[0]


def refunded(db, oid):
    return db.execute('SELECT COALESCE(SUM(amount_paise),0) FROM bill_refunds WHERE visit_id=?', (oid,)).fetchone()[0]


def validate_action(db, v, data, error):
    op = data.get('op')
    if not isinstance(data.get('remake',False),bool):raise error('Remake choice must be true or false')
    why = reason(data.get('reason'), error)
    if op == 'refund':
        if v['status'] != 'closed':
            raise error('Refunds are only for paid bills. Cancel unpaid orders instead', 409)
        amount = integer(data.get('amount_paise'), 'refund amount', error, 1)
        from payments import received
        limit=received(db,v['id']) if db.execute('SELECT 1 FROM bill_accounts WHERE visit_id=?',(v['id'],)).fetchone() else v['total_paise']
        if amount > limit - refunded(db,v['id']):
            raise error('Refund exceeds the remaining refundable amount', 409)
        if data.get('method') not in ('Cash','UPI','Card','Bank'):
            raise error('Choose the actual refund method')
        return why, None
    if op not in ('line','cancel'):
        raise error('Choose a valid order action')
    if v['status'] != 'open':
        raise error('Only unpaid open orders can be corrected or cancelled', 409)
    if op == 'line':
        lid = integer(data.get('line_id'), 'item line ID', error, 1)
        line = db.execute('SELECT l.* FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE l.id=? AND t.visit_id=?', (lid,v['id'])).fetchone()
        if not line or line['qty'] == 0:
            raise error('This item is already cancelled or is not on this bill', 409)
        integer(data.get('qty'), 'quantity', error, 0, 50)
        integer(data.get('item_id'), 'menu item', error, 1)
        if not isinstance(data.get('note'),str) or len(data['note'])>120:
            raise error('Kitchen note must be under 120 characters')
        if data['item_id'] != line['item_id'] and data['qty']:
            m = db.execute('SELECT * FROM menu WHERE id=? AND available=1 AND price_paise>0', (data['item_id'],)).fetchone()
            if not m:
                raise error('Replacement item is unavailable or has no confirmed price')
            reviewed=integer(data.get('expected_unit_paise'),'reviewed replacement price',error,1)
            if reviewed!=m['price_paise']:raise error('Replacement price changed. Refresh and review the price again.',409)
        if data['qty']==line['qty'] and data['item_id']==line['item_id'] and data['note']==line['note'] and not data.get('remake',False):
            raise error('No item changes selected')
        return why, dict(line)
    return why, None


def audit(db, v, op, why, before, after, ticket=None, needs_kitchen_ack=True):
    db.execute('INSERT INTO order_audit(visit_id,ticket_id,kind,role,reason,before_json,after_json,kitchen_ack_at) VALUES(?,?,?,?,?,?,?,CASE WHEN ? THEN NULL ELSE CURRENT_TIMESTAMP END)',
               (v['id'],ticket,op,'manager',why,json.dumps(before),json.dumps(after),needs_kitchen_ack))


def apply_action(db, v, data, error):
    why, line = validate_action(db,v,data,error)
    op = data['op']
    if op == 'refund':
        cgst,sgst=refund_tax(db,v['id'],data['amount_paise'])
        rid=db.execute('INSERT INTO bill_refunds(visit_id,amount_paise,method,reason,role,cgst_paise,sgst_paise) VALUES(?,?,?,?,?,?,?)',
                      (v['id'],data['amount_paise'],data['method'],why,'manager',cgst,sgst)).lastrowid
        audit(db,v,op,why,{'refunded_paise':refunded(db,v['id'])-data['amount_paise']},{'refund_id':rid,'amount_paise':data['amount_paise'],'method':data['method']})
    elif op == 'cancel':
        cancel_visit_recipe(db,v['id'],why)
        before=[dict(l) for l in db.execute('SELECT l.* FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=?', (v['id'],))]
        db.execute("UPDATE visits SET status='cancelled',closed_at=CURRENT_TIMESTAMP,total_paise=0 WHERE id=?",(v['id'],))
        db.execute("UPDATE tickets SET status='cancelled',cancelled_at=CURRENT_TIMESTAMP WHERE visit_id=?",(v['id'],))
        db.execute("UPDATE lines SET qty=0,service_status='cancelled',ready_at=NULL,served_at=NULL,served_role=NULL WHERE ticket_id IN (SELECT id FROM tickets WHERE visit_id=?)",(v['id'],))
        audit(db,v,op,why,before,{'status':'cancelled','total_paise':0})
    else:
        after=dict(line)
        after.update(qty=data['qty'],note=data['note'],remake=data.get('remake',False))
        if data['item_id']!=line['item_id'] and data['qty']:
            m=db.execute('SELECT * FROM menu WHERE id=?',(data['item_id'],)).fetchone()
            after.update(item_id=m['id'],name=m['name'],unit_paise=m['price_paise'])
        note_only=(after['item_id']==line['item_id'] and after['qty']==line['qty'] and not data.get('remake',False))
        if note_only:
            # A note is metadata, not another physical preparation/ready cycle.
            # Preserve both dish and ticket timers, actor, status and stock credit.
            after['note_only']=True
            db.execute('UPDATE lines SET note=? WHERE id=?',(after['note'],line['id']))
            audit(db,v,op,why,line,after,line['ticket_id'],needs_kitchen_ack=line['service_status']!='served')
        else:
            correct_line_recipe(db,line,after,data.get('remake',False),why)
            line_status='pending' if after['qty'] else 'cancelled'
            db.execute('UPDATE lines SET qty=?,item_id=?,name=?,unit_paise=?,note=?,service_status=?,ready_at=NULL,served_at=NULL,served_role=NULL WHERE id=?',
                       (after['qty'],after['item_id'],after['name'],after['unit_paise'],after['note'],line_status,line['id']))
            states={r['service_status']:r['n'] for r in db.execute('SELECT service_status,COUNT(*) AS n FROM lines WHERE ticket_id=? AND qty>0 GROUP BY service_status',(line['ticket_id'],))}
            status='cancelled' if not states else 'new' if states.get('pending') else 'ready' if states.get('ready') else 'served'
            if status=='new':
                db.execute("UPDATE tickets SET status='new',cancelled_at=NULL,ready_at=NULL,served_at=NULL,served_role=NULL WHERE id=?",(line['ticket_id'],))
            elif status=='cancelled':
                db.execute("UPDATE tickets SET status='cancelled',cancelled_at=CURRENT_TIMESTAMP,ready_at=NULL,served_at=NULL,served_role=NULL WHERE id=?",(line['ticket_id'],))
            elif status=='ready':
                db.execute("UPDATE tickets SET status='ready',cancelled_at=NULL,ready_at=COALESCE(ready_at,CURRENT_TIMESTAMP),served_at=NULL,served_role=NULL WHERE id=?",(line['ticket_id'],))
            else:
                db.execute("UPDATE tickets SET status='served',cancelled_at=NULL,served_at=COALESCE(served_at,CURRENT_TIMESTAMP) WHERE id=?",(line['ticket_id'],))
            audit(db,v,op,why,line,after,line['ticket_id'])
            if not db.execute('SELECT 1 FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND l.qty>0',(v['id'],)).fetchone():
                db.execute("UPDATE visits SET status='cancelled',closed_at=CURRENT_TIMESTAMP,total_paise=0 WHERE id=?",(v['id'],))
    db.execute('UPDATE visits SET revision=revision+1 WHERE id=?',(v['id'],))


def changes(db):
    entries=[]
    for a in db.execute("SELECT a.*,v.table_no,o.channel AS online_channel,o.external_id AS online_id FROM order_audit a JOIN visits v ON v.id=a.visit_id LEFT JOIN online_orders o ON o.visit_id=v.id WHERE a.kind IN ('line','cancel') AND a.kitchen_ack_at IS NULL ORDER BY a.id"):
        a=dict(a); before=json.loads(a.pop('before_json')); after=json.loads(a.pop('after_json'))
        def brief(l):return {k:l[k] for k in ('name','qty','note')}
        a['before']=[brief(x) for x in before] if isinstance(before,list) else brief(before)
        a['after']=brief(after) if a['kind']=='line' else after
        a['remake']=after.get('remake',False)
        entries.append(a)
    return entries


def controls_state(db, role, params, error):
    filter_id=params.get('bill_id',[''])[0]
    if filter_id:
        try: oid=int(filter_id)
        except ValueError: raise error('Enter a numeric bill ID')
        sql='SELECT * FROM visits WHERE id=? AND id NOT IN (SELECT visit_id FROM online_orders)'; args=(oid,)
    else:
        sql="SELECT * FROM visits WHERE id NOT IN (SELECT visit_id FROM online_orders) ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END,id DESC LIMIT 80";args=()
    orders=[]
    for r in db.execute(sql,args):
        v=dict(r)
        if role=='waiter' and v['status']!='open':continue
        v['lines']=[dict(x) for x in db.execute('SELECT l.*,t.status AS ticket_status FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? ORDER BY l.id',(v['id'],))]
        for line in v['lines']:line.update(line_info(db,line))
        v['current_total_paise']=bill_quote(db,v)['total_paise'] if v['status']=='open' else (v['total_paise'] or 0)
        v['refunds']=[dict(x) for x in db.execute('SELECT * FROM bill_refunds WHERE visit_id=? ORDER BY id',(v['id'],))] if role!='waiter' else []
        v['refunded_paise']=sum(x['amount_paise'] for x in v['refunds'])
        from payments import received
        collected=received(db,v['id']) if db.execute('SELECT 1 FROM bill_accounts WHERE visit_id=?',(v['id'],)).fetchone() else v['current_total_paise']
        v['refundable_paise']=collected-v['refunded_paise'] if v['status']=='closed' else 0
        v['requests']=[dict(x) for x in db.execute('SELECT * FROM order_requests WHERE visit_id=? ORDER BY id DESC',(v['id'],))]
        for x in v['requests']:x['payload']=json.loads(x['payload'])
        v['audit']=[dict(x) for x in db.execute('SELECT * FROM order_audit WHERE visit_id=? ORDER BY id DESC',(v['id'],))]
        for x in v['audit']:
            x['before']=json.loads(x.pop('before_json'));x['after']=json.loads(x.pop('after_json'))
        orders.append(v)
    return {'orders':orders,'limit':80}


def control_mutate(db,path,data,role,error):
    key=data.get('request_key')
    if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9-]{16,64}',key):raise error('Missing request key. Refresh the form')
    signature=hashlib.sha256((role+path+json.dumps(data,sort_keys=True)).encode()).hexdigest()
    prior=db.execute('SELECT * FROM control_requests WHERE request_key=?',(key,)).fetchone()
    if prior:
        if prior['signature']!=signature:raise error('Request key already used',409)
        return json.loads(prior['response'])
    if path=='/api/kitchen-change-ack':
        if role not in ('manager','kitchen'):raise error('Kitchen access required',403)
        aid=integer(data.get('audit_id'),'change ID',error,1)
        if not db.execute("UPDATE order_audit SET kitchen_ack_at=CURRENT_TIMESTAMP WHERE id=? AND kind IN ('line','cancel') AND kitchen_ack_at IS NULL",(aid,)).rowcount:raise error('Change already acknowledged or not found',409)
        result={'ok':True,'message':'Kitchen change acknowledged'}
    elif path=='/api/order-review':
        if role!='manager':raise error('Manager approval required',403)
        rid=integer(data.get('request_id'),'request ID',error,1)
        req=db.execute("SELECT * FROM order_requests WHERE id=? AND status='pending'",(rid,)).fetchone()
        if not req:raise error('Request already reviewed or not found',409)
        decision=data.get('decision')
        if decision not in ('approve','reject'):raise error('Choose approve or reject')
        review=reason(data.get('review_reason'),error)
        payload=json.loads(req['payload'])
        if decision=='approve':
            v=visit(db,payload,error);apply_action(db,v,payload,error)
        db.execute('UPDATE order_requests SET status=?,review_reason=?,reviewed_at=CURRENT_TIMESTAMP WHERE id=?',('approved' if decision=='approve' else 'rejected',review,rid))
        result={'ok':True,'message':'Request '+('approved' if decision=='approve' else 'rejected')}
    elif path=='/api/order-action':
        if role not in ('manager','cashier','waiter'):raise error('Staff order access required',403)
        if role=='waiter' and data.get('op')=='refund':raise error('Cashier or manager access required',403)
        v=visit(db,data,error);validate_action(db,v,data,error)
        if role=='manager':
            apply_action(db,v,data,error)
            result={'ok':True,'message':'Refund recorded' if data['op']=='refund' else 'Order updated; kitchen notified'}
        else:
            if db.execute("SELECT 1 FROM order_requests WHERE visit_id=? AND status='pending'",(v['id'],)).fetchone():raise error('This bill already has a pending manager request',409)
            db.execute('INSERT INTO order_requests(visit_id,role,payload) VALUES(?,?,?)',(v['id'],role,json.dumps(data)))
            result={'ok':True,'message':'Request sent to manager. Bill is unchanged until approval'}
    else:raise error('Not found',404)
    db.execute('INSERT INTO control_requests(request_key,signature,response) VALUES(?,?,?)',(key,signature,json.dumps(result)))
    return result
