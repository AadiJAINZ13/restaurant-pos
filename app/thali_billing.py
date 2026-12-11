"""Fully-paid pass bills, independent of meal attendance and dining invoices.

Numbers/snapshots never change. A corrected payment voids the old bill with a
separate event. Completing payment again issues a new, linked generation.
"""
import json
import re
from access import audit
from billing import config


def token(pid):
    return 'TH-'+format(pid,'06d')


def init(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS thali_bill_sequence(id INTEGER PRIMARY KEY CHECK(id=1),next_number INTEGER NOT NULL CHECK(next_number>0));
    INSERT OR IGNORE INTO thali_bill_sequence VALUES(1,1);
    CREATE TABLE IF NOT EXISTS thali_bills(
      id INTEGER PRIMARY KEY,pass_id INTEGER NOT NULL REFERENCES thali_passes(id),
      generation INTEGER NOT NULL,number TEXT NOT NULL UNIQUE,
      snapshot TEXT NOT NULL,issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(pass_id,generation));
    CREATE TABLE IF NOT EXISTS thali_bill_events(
      id INTEGER PRIMARY KEY,bill_id INTEGER NOT NULL REFERENCES thali_bills(id),
      kind TEXT NOT NULL CHECK(kind='void'),reason TEXT NOT NULL,actor_id INTEGER,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,UNIQUE(bill_id,kind));
    CREATE INDEX IF NOT EXISTS thali_bills_time ON thali_bills(issued_at,id);
    CREATE TRIGGER IF NOT EXISTS thali_bills_no_update BEFORE UPDATE ON thali_bills BEGIN SELECT RAISE(ABORT,'Thali bills are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS thali_bills_no_delete BEFORE DELETE ON thali_bills BEGIN SELECT RAISE(ABORT,'Thali bills are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS thali_bill_events_no_update BEFORE UPDATE ON thali_bill_events BEGIN SELECT RAISE(ABORT,'Bill events are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS thali_bill_events_no_delete BEFORE DELETE ON thali_bill_events BEGIN SELECT RAISE(ABORT,'Bill events are immutable'); END;
    ''')
    if not db.in_transaction:db.execute('BEGIN IMMEDIATE')
    # Existing receipts/attendance stay unchanged. Issue missing bills only for
    # passes whose actual net receipts already cover their agreed price.
    actor={'id':None,'name':'Thali billing upgrade','role':'system'}
    for row in db.execute('SELECT id FROM thali_passes ORDER BY id').fetchall():
        sync(db,row[0],actor,'Existing pass payment reconciled during upgrade',True)


def _live(db,pid):
    p=db.execute('SELECT p.*,c.name,c.phone FROM thali_passes p JOIN thali_customers c ON c.id=p.customer_id WHERE p.id=?',(pid,)).fetchone()
    if not p:return None
    p=dict(p)
    p['received_paise']=db.execute('SELECT COALESCE(SUM(amount_paise),0) FROM thali_payments WHERE pass_id=?',(pid,)).fetchone()[0]
    return p


def _full(p):
    return p and not p['voided_at'] and p['price_paise']>0 and p['received_paise']==p['price_paise']


def latest(db,pid):
    row=db.execute('''SELECT b.*,(SELECT reason FROM thali_bill_events e WHERE e.bill_id=b.id AND e.kind='void') AS void_reason
      FROM thali_bills b WHERE pass_id=? ORDER BY generation DESC LIMIT 1''',(pid,)).fetchone()
    if not row:return None
    p=_live(db,pid)
    return {'id':row['id'],'number':row['number'],'token':token(pid),'issued_at':row['issued_at'],
            'status':'paid' if not row['void_reason'] and _full(p) else 'voided',
            'void_reason':row['void_reason'] or ('' if _full(p) else 'Payment is no longer complete')}


def history(db,pid):
    out=[]
    for row in db.execute('''SELECT b.id,b.number,b.issued_at,e.reason AS void_reason
      FROM thali_bills b LEFT JOIN thali_bill_events e ON e.bill_id=b.id AND e.kind='void'
      WHERE b.pass_id=? ORDER BY b.generation DESC''',(pid,)):
        r=dict(row);r['status']='voided' if r['void_reason'] else 'paid';out.append(r)
    return out


def sync(db,pid,actor,reason='Payment corrected',migrated=False):
    p=_live(db,pid)
    if p is None:return None
    previous=latest(db,pid)
    if not _full(p):
        if previous and not db.execute("SELECT 1 FROM thali_bill_events WHERE bill_id=? AND kind='void'",(previous['id'],)).fetchone():
            db.execute("INSERT INTO thali_bill_events(bill_id,kind,reason,actor_id) VALUES(?,'void',?,?)",(previous['id'],reason,actor['id']))
            audit(db,actor,'thali_bill_voided',{'pass_id':pid,'number':previous['number'],'reason':reason})
        return None
    if previous and previous['status']=='paid':return previous
    n=db.execute('SELECT next_number FROM thali_bill_sequence WHERE id=1').fetchone()[0]
    db.execute('UPDATE thali_bill_sequence SET next_number=next_number+1 WHERE id=1')
    number='THB-'+format(n,'06d')
    generation=db.execute('SELECT COALESCE(MAX(generation),0)+1 FROM thali_bills WHERE pass_id=?',(pid,)).fetchone()[0]
    receipts=[dict(r) for r in db.execute('SELECT id,kind,method,amount_paise,paid_on,reference,note,reversed_id,created_at FROM thali_payments WHERE pass_id=? ORDER BY id',(pid,))]
    final_receipt=next(r for r in reversed(receipts) if r['kind']=='payment')
    methods={r['method']:r['amount'] for r in db.execute('SELECT method,SUM(amount_paise) AS amount FROM thali_payments WHERE pass_id=? GROUP BY method',(pid,)) if r['amount']}
    c=config(db)
    snapshot={'document_type':'thali_pass_bill','number':number,'token':token(pid),'pass_id':pid,
      'generation':generation,'customer':{'name':p['name'],'phone':p['phone']},
      'merchant':{'name':c.get('legal_name') or "3 Mom's Kitchen",'address':c.get('address','')},
      'demo':c.get('mode')=='demo','type_name':p['type_name'],'schedule':p['schedule'],
      'quota':p['quota'],'start_day':p['start_day'],'period_end':p['period_end'],
      'total_paise':p['price_paise'],'received_paise':p['received_paise'],'balance_paise':0,
      'methods':methods,'receipts':receipts,'payment_completed_on':final_receipt['paid_on'],
      'existing_payment_migration':migrated,'issued_by':actor['name']}
    db.execute('INSERT INTO thali_bills(pass_id,generation,number,snapshot) VALUES(?,?,?,?)',(pid,generation,number,json.dumps(snapshot,ensure_ascii=False)))
    audit(db,actor,'thali_bill_issued',{'pass_id':pid,'number':number,'token':token(pid),'total_paise':p['price_paise'],'existing_payment_migration':migrated})
    return latest(db,pid)


def read(db,params,error):
    def value(k):return params.get(k,[''])[0]
    number=value('number').strip().upper();raw=value('id');tok=value('token').strip().upper()
    if number:
        if not re.fullmatch(r'THB-\d{6,12}',number):raise error('Enter a valid thali bill number')
        row=db.execute('SELECT * FROM thali_bills WHERE number=?',(number,)).fetchone()
    elif tok:
        if not re.fullmatch(r'TH-\d{6,12}',tok):raise error('Enter a valid thali token')
        row=db.execute('''SELECT * FROM thali_bills b WHERE pass_id=? AND NOT EXISTS(SELECT 1 FROM thali_bill_events e WHERE e.bill_id=b.id AND e.kind='void') ORDER BY generation DESC LIMIT 1''',(int(tok[3:]),)).fetchone()
    else:
        if not raw.isdigit() or not 1<=int(raw)<=1000000000:raise error('Choose a valid thali bill')
        row=db.execute('SELECT * FROM thali_bills WHERE id=?',(int(raw),)).fetchone()
    if not row:raise error('No finalized thali bill found. Full payment is required before a bill is issued.',404)
    event=db.execute("SELECT reason,created_at FROM thali_bill_events WHERE bill_id=? AND kind='void'",(row['id'],)).fetchone()
    p=_live(db,row['pass_id']);status='voided' if event or not _full(p) else 'paid'
    return {'bill':{**json.loads(row['snapshot']),'id':row['id'],'issued_at':row['issued_at'],
      'status':status,'void_reason':event['reason'] if event else 'Payment is no longer complete' if status=='voided' else ''}}


def audit_problems(db):
    out=[]
    for row in db.execute('SELECT * FROM thali_bills'):
        s=json.loads(row['snapshot'])
        if s['number']!=row['number'] or s['token']!=token(row['pass_id']) or s['total_paise']<=0 or s['received_paise']!=s['total_paise'] or s['balance_paise']!=0:
            out.append((row['pass_id'],'Invalid immutable paid-bill snapshot'))
        if sum(r['amount_paise'] for r in s['receipts'])!=s['total_paise'] or sum(s['methods'].values())!=s['total_paise']:
            out.append((row['pass_id'],'Bill receipts do not cover the agreed package price'))
        if not db.execute("SELECT 1 FROM thali_bill_events WHERE bill_id=? AND kind='void'",(row['id'],)).fetchone() and not _full(_live(db,row['pass_id'])):
            out.append((row['pass_id'],'An active bill is not fully paid'))
    for row in db.execute('SELECT id FROM thali_passes'):
        if _full(_live(db,row[0])) and not db.execute("SELECT 1 FROM thali_bills b WHERE b.pass_id=? AND NOT EXISTS(SELECT 1 FROM thali_bill_events e WHERE e.bill_id=b.id AND e.kind='void')",(row[0],)).fetchone():
            out.append((row[0],'Fully paid pass is missing its finalized bill'))
    return out
