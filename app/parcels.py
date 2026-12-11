"""Takeaway lifecycle; shares visits, tickets, immutable invoices and receipts.
A parcel uses table_no=0 (no physical table), excluded from the open-table index.
Mutations must run under the existing BEGIN IMMEDIATE handler transaction.
"""
from datetime import datetime,timezone
import json,re,hashlib
from recipes import capture_recipe

STAGES=('ordered','ready_to_pack','packed','handed_over','cancelled')

def init_parcels(db):
    if 'order_type' not in {r[1] for r in db.execute('PRAGMA table_info(visits)')}:
        db.execute("ALTER TABLE visits ADD COLUMN order_type TEXT NOT NULL DEFAULT 'dine_in' CHECK(order_type IN ('dine_in','parcel'))")
    db.executescript('''DROP INDEX IF EXISTS open_table;
    CREATE UNIQUE INDEX open_table ON visits(table_no) WHERE status='open' AND order_type='dine_in';
    CREATE TABLE IF NOT EXISTS parcel_settings(id INTEGER PRIMARY KEY CHECK(id=1),packing_paise INTEGER NOT NULL DEFAULT 0 CHECK(packing_paise BETWEEN 0 AND 1000000),revision INTEGER NOT NULL DEFAULT 1);
    INSERT OR IGNORE INTO parcel_settings(id) VALUES(1);
    CREATE TABLE IF NOT EXISTS parcels(visit_id INTEGER PRIMARY KEY REFERENCES visits(id),token TEXT NOT NULL UNIQUE,customer_name TEXT NOT NULL DEFAULT '',phone TEXT NOT NULL DEFAULT '',pickup_at TEXT,notes TEXT NOT NULL DEFAULT '',packing_paise INTEGER NOT NULL CHECK(packing_paise>=0),stage TEXT NOT NULL DEFAULT 'ordered' CHECK(stage IN ('ordered','ready_to_pack','packed','handed_over','cancelled')),revision INTEGER NOT NULL DEFAULT 1,packed_at TEXT,handed_at TEXT,packed_by INTEGER,handed_by INTEGER,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS parcel_sequence(id INTEGER PRIMARY KEY CHECK(id=1),next_number INTEGER NOT NULL);
    INSERT OR IGNORE INTO parcel_sequence VALUES(1,1);
    CREATE TABLE IF NOT EXISTS parcel_requests(request_key TEXT PRIMARY KEY,signature TEXT NOT NULL,actor_id INTEGER NOT NULL,result TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS parcels_stage ON parcels(stage,visit_id);
    ''')

    if 'pack_signature' not in {r[1] for r in db.execute('PRAGMA table_info(parcels)')}:
        db.execute('ALTER TABLE parcels ADD COLUMN pack_signature TEXT')

def integer(v,label,error,low=1,high=1000000000):
    if type(v) is not int or not low<=v<=high:raise error('Invalid '+label)
    return v

def field(v,label,limit,error):
    if not isinstance(v,str) or len(v.strip())>limit:raise error('Invalid '+label)
    return v.strip()

def packing_signature(db,vid):
    return hashlib.sha256(json.dumps([tuple(r) for r in db.execute('SELECT l.id,l.item_id,l.qty,l.note FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND l.qty>0 ORDER BY l.id',(vid,))]).encode()).hexdigest()

def settings(db):return dict(db.execute('SELECT * FROM parcel_settings WHERE id=1').fetchone())

def row(db,vid,error):
    integer(vid,'parcel ID',error)
    p=db.execute('SELECT p.*,v.status AS bill_status,v.revision AS bill_revision,v.table_no,v.order_type,v.total_paise FROM parcels p JOIN visits v ON v.id=p.visit_id WHERE p.visit_id=?',(vid,)).fetchone()
    if not p:raise error('Parcel not found',404)
    return dict(p)

def reconcile(db,actor):
    # Simple checkout: a finalized bill completes once all food is ready.
    # Pending food and unreviewed corrections must stay visible to the kitchen.
    from access import audit
    for p in db.execute("SELECT p.visit_id,p.stage,v.status FROM parcels p JOIN visits v ON v.id=p.visit_id WHERE p.stage NOT IN ('handed_over','cancelled')").fetchall():
        vid=p['visit_id']
        if p['status']=='cancelled':
            db.execute("UPDATE parcels SET stage='cancelled',revision=revision+1 WHERE visit_id=?",(vid,))
            continue
        pending=db.execute("SELECT 1 FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND l.qty>0 AND l.service_status='pending' LIMIT 1",(vid,)).fetchone()
        review=db.execute("SELECT 1 FROM order_audit WHERE visit_id=? AND kind IN ('line','cancel') AND kitchen_ack_at IS NULL LIMIT 1",(vid,)).fetchone()
        if pending or review:
            db.execute("UPDATE parcels SET stage='ordered',packed_at=NULL,packed_by=NULL,pack_signature=NULL,revision=revision+1 WHERE visit_id=? AND stage!='ordered'",(vid,))
            continue
        if p['status']=='closed':
            db.execute("UPDATE parcels SET stage='handed_over',handed_at=CURRENT_TIMESTAMP,handed_by=?,revision=revision+1 WHERE visit_id=?",(actor.get('id'),vid))
            db.execute("UPDATE lines SET service_status='served',served_at=COALESCE(served_at,CURRENT_TIMESTAMP),served_role=COALESCE(served_role,?) WHERE ticket_id IN (SELECT id FROM tickets WHERE visit_id=?) AND qty>0",(actor.get('role','system'),vid))
            db.execute("UPDATE tickets SET status='served',served_at=COALESCE(served_at,CURRENT_TIMESTAMP),served_role=COALESCE(served_role,?) WHERE visit_id=? AND status!='cancelled'",(actor.get('role','system'),vid))
            audit(db,actor,'parcel_checkout_completed',{'visit_id':vid,'completion_rule':'bill_finalized_and_food_ready'},'parcel-simple-complete:'+str(vid))
        else:
            db.execute("UPDATE parcels SET stage='ready_to_pack',revision=revision+1 WHERE visit_id=? AND stage!='ready_to_pack'",(vid,))

def state(db):
    from billing import quote
    from payments import received
    orders=[]
    for p in db.execute("SELECT p.*,v.status AS bill_status,v.revision AS bill_revision,v.table_no,v.order_type,v.total_paise FROM parcels p JOIN visits v ON v.id=p.visit_id WHERE p.stage NOT IN ('handed_over','cancelled') OR p.created_at>=datetime('now','-2 days') ORDER BY CASE WHEN p.stage IN ('handed_over','cancelled') THEN 1 ELSE 0 END,p.visit_id DESC"):
        p=dict(p);v=db.execute('SELECT * FROM visits WHERE id=?',(p['visit_id'],)).fetchone();q=quote(db,v) if p['bill_status']=='open' else None
        total=q['total_paise'] if q else p['total_paise'] or 0;p.update(billing=q,id=p['visit_id'],total_paise=total,received_paise=received(db,p['visit_id']),lines=[dict(l) for l in db.execute('SELECT l.* FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND l.qty>0',(p['visit_id'],))]);p['balance_paise']=max(0,total-p['received_paise']);orders.append(p)
    return {'orders':orders,'settings':settings(db),'server_now':datetime.now(timezone.utc).isoformat()}

def mutate(db,path,data,actor,error):
    role=actor['role'];action=data.get('action')
    if role not in ('manager','waiter','cashier'):raise error('Parcel counter access required',403)
    if path=='/api/parcel-settings' and role!='manager':raise error('Manager access required',403)
    key=data.get('request_key')
    if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9-]{16,64}',key):raise error('A unique request key is required')
    sig=hashlib.sha256((path+json.dumps(data,sort_keys=True)).encode()).hexdigest()
    prior=db.execute('SELECT * FROM parcel_requests WHERE request_key=?',(key,)).fetchone()
    if prior:
        if prior['actor_id']!=actor['id'] or prior['signature']!=sig:raise error('Request key already used',409)
        return json.loads(prior['result'])
    if path=='/api/parcel-settings':
        s=settings(db)
        if type(data.get('expected_revision')) is not int or data['expected_revision']!=s['revision']:raise error('Packing settings changed. Refresh.',409)
        amount=integer(data.get('packing_paise'),'packing charge',error,0,1000000)
        db.execute('UPDATE parcel_settings SET packing_paise=?,revision=revision+1 WHERE id=1',(amount,));result={'ok':True,'message':'Packing charge updated for new parcels only'}
    elif path=='/api/parcel-create':
        name=field(data.get('customer_name',''),'customer name',120,error);phone=field(data.get('phone',''),'phone',16,error);notes=field(data.get('notes',''),'packing notes',500,error)
        if phone and not re.fullmatch(r'(?:[6-9]\d{9}|\+91[6-9]\d{9})',phone):raise error('Enter a valid mobile number')
        pickup=data.get('pickup_at') or None
        if pickup:
            try:
                dt=datetime.fromisoformat(pickup)
                if dt.tzinfo is None or dt<=datetime.now(timezone.utc):raise ValueError()
                pickup=dt.astimezone(timezone.utc).isoformat()
            except (ValueError,TypeError):raise error('Choose a future pickup time')
        s=settings(db)
        if type(data.get('expected_settings_revision')) is not int or data['expected_settings_revision']!=s['revision']:raise error('Packing charge changed. Refresh and review before sending.',409)
        items=data.get('items')
        if not isinstance(items,list) or not 1<=len(items)<=30:raise error('Choose 1–30 items')
        prepared=[]
        for i in items:
            if not isinstance(i,dict):raise error('Invalid item')
            iid=integer(i.get('id'),'item',error);qty=integer(i.get('qty'),'quantity',error,1,50);note=field(i.get('note',''),'item note',120,error)
            m=db.execute('SELECT * FROM menu WHERE id=? AND available=1 AND price_paise>0',(iid,)).fetchone()
            if not m:raise error('Item unavailable')
            if integer(i.get('expected_unit_paise'),'reviewed price',error)!=m['price_paise']:raise error('Menu price changed. Refresh.',409)
            prepared.append((m,qty,note))
        seq=db.execute('SELECT next_number FROM parcel_sequence WHERE id=1').fetchone()[0];token='P-'+str(seq).zfill(4)
        db.execute('UPDATE parcel_sequence SET next_number=next_number+1 WHERE id=1')
        vid=db.execute("INSERT INTO visits(table_no,order_type) VALUES(0,'parcel')").lastrowid
        db.execute('INSERT INTO parcels(visit_id,token,customer_name,phone,pickup_at,notes,packing_paise) VALUES(?,?,?,?,?,?,?)',(vid,token,name,phone,pickup,notes,s['packing_paise']))
        tid=db.execute('INSERT INTO tickets(visit_id) VALUES(?)',(vid,)).lastrowid
        for m,qty,note in prepared:
            lid=db.execute('INSERT INTO lines(ticket_id,item_id,name,unit_paise,qty,note) VALUES(?,?,?,?,?,?)',(tid,m['id'],m['name'],m['price_paise'],qty,note)).lastrowid;capture_recipe(db,lid,m['id'])
        db.execute('UPDATE visits SET revision=revision+1 WHERE id=?',(vid,))
        result={'ok':True,'visit_id':vid,'token':token,'ticket_id':tid,'message':token+' sent to kitchen'}
    elif path=='/api/parcel-action':
        raise error('Parcel packing and handover confirmations were removed. Refresh and use Record payment in Billing.',410)
    else:raise error('Unknown parcel action',404)
    db.execute('INSERT INTO parcel_requests VALUES(?,?,?,?)',(key,sig,actor['id'],json.dumps(result)));return result

class SalesScope:
    """Read-only CTE scoping shared by every sales/receipt/refund aggregation."""
    def __init__(self,db,kind):self.db=db;self.kind=kind
    def execute(self,sql,args=()):
        if sql.lstrip().upper().startswith('SELECT'):
            sql=re.sub(r'\b(visits|bill_refunds|bill_receipts)\b',lambda m:'scope_'+m[0],sql)
            sql="WITH scope_visits AS (SELECT * FROM visits WHERE id NOT IN (SELECT visit_id FROM online_orders) AND "+("1=1" if self.kind=="all" else "order_type='"+self.kind+"'")+"), scope_bill_refunds AS (SELECT * FROM bill_refunds WHERE visit_id IN (SELECT id FROM scope_visits)), scope_bill_receipts AS (SELECT * FROM bill_receipts WHERE visit_id IN (SELECT id FROM scope_visits)) "+sql
        return self.db.execute(sql,args)
    def rollback(self):return self.db.rollback()
