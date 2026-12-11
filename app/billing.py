"""On-premise CGST/SGST quotes and immutable, retry-safe paid invoices.

Amounts are integer paise. Initial demo mode labels all output as non-tax invoices.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

IST=timezone(timedelta(hours=5,minutes=30))
DEFAULT={'mode':'demo','enabled':True,'rate_bps':500,'inclusive':False,'legal_name':"3 Mom's Kitchen",'address':'Old Palasia, Indore','gstin':'','state_code':'23','sac':'996331'}


def init_billing(db):
    columns={r[1] for r in db.execute('PRAGMA table_info(visits)')}
    for name,sql in [('discount_paise','INTEGER NOT NULL DEFAULT 0'),('discount_reason',"TEXT NOT NULL DEFAULT ''")]:
        if name not in columns:db.execute(f'ALTER TABLE visits ADD COLUMN {name} {sql}')
    db.executescript('''CREATE TABLE IF NOT EXISTS billing_config(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL,data TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS invoice_sequences(fy TEXT PRIMARY KEY,next_number INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS invoices(visit_id INTEGER PRIMARY KEY REFERENCES visits(id),number TEXT UNIQUE NOT NULL,snapshot TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TRIGGER IF NOT EXISTS invoice_immutable_update BEFORE UPDATE ON invoices BEGIN SELECT RAISE(ABORT,'Paid invoices are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS invoice_immutable_delete BEFORE DELETE ON invoices BEGIN SELECT RAISE(ABORT,'Paid invoices are immutable'); END;''')
    refund_columns={r[1] for r in db.execute('PRAGMA table_info(bill_refunds)')}
    for name in ('cgst_paise','sgst_paise'):
        if name not in refund_columns:db.execute(f'ALTER TABLE bill_refunds ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
    db.execute('INSERT OR IGNORE INTO billing_config VALUES(1,1,?)',(json.dumps(DEFAULT),))


def config(db):
    r=db.execute('SELECT * FROM billing_config WHERE id=1').fetchone()
    return {**json.loads(r['data']),'revision':r['revision']}


def valid_gstin(value):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]',value):return False
    alphabet='0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';factor=2;total=0
    for char in reversed(value[:-1]):
        n=alphabet.index(char)*factor;total+=n//36+n%36;factor=1 if factor==2 else 2
    return alphabet[(36-total%36)%36]==value[-1]


def text(data,key,limit,error,required=False):
    v=data.get(key,'')
    if not isinstance(v,str) or len(v.strip())>limit or (required and not v.strip()):raise error('Enter a valid '+key.replace('_',' '))
    return v.strip()


def write_config(db,data,error):
    old=config(db)
    if type(data.get('expected_revision')) is not int or data['expected_revision']!=old['revision']:raise error('Billing settings changed. Refresh and review them.',409)
    if type(data.get('enabled')) is not bool or type(data.get('inclusive')) is not bool:raise error('Choose GST and price modes')
    if type(data.get('rate_bps')) is not int or data['rate_bps']!=500:raise error('This setup supports the confirmed 5% restaurant rate only')
    c={k:text(data,k,limit,error,True) for k,limit in [('legal_name',120),('address',350),('state_code',2),('sac',6)]}
    mode=data.get('mode')
    if mode not in ('off','demo','registered'):raise error('Choose off, demo or registered GST mode')
    c.update(mode=mode,enabled=mode!='off',inclusive=data['inclusive'],rate_bps=500,gstin=text(data,'gstin',15,error).upper())
    if mode!='registered':c['gstin']=''
    if c['state_code']!='23':raise error('This Indore on-premise setup uses Madhya Pradesh, state code 23')
    if not re.fullmatch(r'\d{6}',c['sac']):raise error('Enter a six-digit restaurant service SAC')
    if c['mode']=='registered' and (not valid_gstin(c['gstin']) or not c['gstin'].startswith('23')):raise error('Enter the restaurant\'s valid Madhya Pradesh GSTIN before collecting GST')
    db.execute('UPDATE billing_config SET data=?,revision=revision+1 WHERE id=1',(json.dumps(c),))
    return {'ok':True,'message':'Billing settings saved','billing_revision':old['revision']+1}


def bill_lines(db,vid):
    return [dict(r) for r in db.execute('SELECT l.id,l.name,l.qty,l.unit_paise FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND l.qty>0 ORDER BY l.id',(vid,))]


def quote(db,v):
    v=dict(v);c=config(db);items=bill_lines(db,v['id']);food_subtotal=sum(l['qty']*l['unit_paise'] for l in items)
    parcel=db.execute('SELECT * FROM parcels WHERE visit_id=?',(v['id'],)).fetchone()
    packing=parcel['packing_paise'] if parcel and v['status']!='cancelled' else 0;subtotal=food_subtotal+packing
    requested=v.get('discount_paise',0);discount=min(requested,food_subtotal);after=subtotal-discount
    if c['enabled'] and c['inclusive']:
        # Each head is rounded to paise. The remainder is taxable value, so the payable stays exactly the advertised inclusive amount.
        cgst=(after*250+10500//2)//10500;sgst=cgst;taxable=after-cgst-sgst;total=after
    else:
        taxable=after;cgst=(taxable*250+5000)//10000 if c['enabled'] else 0;sgst=cgst;total=taxable+cgst+sgst
    q={'subtotal_paise':subtotal,'discount_paise':discount,'discount_requested_paise':requested,'discount_capped':requested>food_subtotal,'discount_reason':v.get('discount_reason',''),
       'taxable_paise':taxable,'cgst_paise':cgst,'sgst_paise':sgst,'tax_paise':cgst+sgst,'total_paise':total,
       'demo':c.get('mode')=='demo','gst_enabled':c['enabled'],'rate_bps':500 if c['enabled'] else 0,'inclusive':c['inclusive'],'config_revision':c['revision'],
       'item_subtotal_paise':food_subtotal,'packing_paise':packing,'order_type':v.get('order_type','dine_in'),'parcel_token':parcel['token'] if parcel else None,'pickup_at':parcel['pickup_at'] if parcel else None,'merchant':c,'items':items,'visit_id':v['id'],'reservation_id':v.get('reservation_id'),'guest_count':v.get('guest_count'),'table_no':v['table_no'],'revision':v['revision']}
    q['quote_key']=hashlib.sha256(json.dumps(q,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return q


def write_discount(db,data,error):
    if type(data.get('visit_id')) is not int or type(data.get('expected_revision')) is not int:raise error('Choose an open bill')
    v=db.execute("SELECT * FROM visits WHERE id=? AND status='open'",(data['visit_id'],)).fetchone()
    if not v or v['revision']!=data['expected_revision']:raise error('Bill changed. Refresh before changing its discount.',409)
    amount=data.get('discount_paise');subtotal=sum(l['qty']*l['unit_paise'] for l in bill_lines(db,v['id']))
    if type(amount) is not int or not 0<=amount<=subtotal:raise error('Discount must be between zero and the item subtotal')
    reason=text(data,'reason',160,error,True)
    if len(reason)<3:raise error('Add a discount reason of at least three characters')
    db.execute('UPDATE visits SET discount_paise=?,discount_reason=?,revision=revision+1 WHERE id=?',(amount,reason,v['id']))
    return {'ok':True,'visit_id':v['id'],'message':'Bill discount saved'}


def customer(data,q,error):
    raw=data.get('customer',{})
    if not isinstance(raw,dict):raise error('Invalid customer details')
    c={k:text(raw,k,limit,error) for k,limit in [('name',120),('address',350),('gstin',15),('state_code',2)]}
    c['gstin']=c['gstin'].upper()
    if c['state_code'] and not re.fullmatch(r'(0[1-9]|[12]\d|3[0-8]|97)',c['state_code']):raise error('Enter the customer state code')
    if c['gstin'] and (not valid_gstin(c['gstin']) or c['state_code']!=c['gstin'][:2]):raise error('Customer GSTIN or its state code is invalid')
    if q['gst_enabled'] and not q.get('demo') and (q['total_paise']>=5000000 or c['gstin']) and not all(c[k] for k in ('name','address','state_code')):raise error('Customer name, address and state code are required for this GST bill')
    return c


def issue_invoice(db,v,q,data,role,error):
    c=customer(data,q,error)
    now=datetime.now(IST);year=now.year if now.month>=4 else now.year-1;fy=f'{year%100:02d}{(year+1)%100:02d}'
    series='DM' if q.get('demo') else 'MK' if q['gst_enabled'] else 'RC';sequence_key=series+'/'+fy
    seq=db.execute('SELECT next_number FROM invoice_sequences WHERE fy=?',(sequence_key,)).fetchone()
    n=seq[0] if seq else 1
    if n>999999:raise error('Invoice series is full. Contact the manager.',409)
    db.execute('INSERT INTO invoice_sequences VALUES(?,?) ON CONFLICT(fy) DO UPDATE SET next_number=excluded.next_number',(sequence_key,n+1))
    number=f'{series}/{fy}/{n:06d}'
    cash=sum(r['amount_paise'] for r in data.get('payment_rows',[]) if r['method']=='Cash')
    if 'payments' in data and not cash and data.get('received_paise',0):raise error('Cash handed over requires a Cash allocation')
    received=data.get('received_paise',cash) if cash else 0
    if type(received) is not int or not cash<=received<=10000000000:raise error('Received amount must cover the payable bill')
    invoice={**q,'payment_rows':data.get('payment_rows',[]),'initial_due_paise':data.get('due_paise',0),'received_paise':received,'change_paise':received-cash,'invoice_number':number,'issued_at':now.isoformat(timespec='seconds'),'customer':c,'payment':data['payment'],'issued_by_role':role,'status':'closed','place_of_supply':'Madhya Pradesh (23)','reverse_charge':False}
    db.execute('INSERT INTO invoices(visit_id,number,snapshot) VALUES(?,?,?)',(v['id'],number,json.dumps(invoice)))
    return invoice


def invoice_for(db,vid,error):
    v=db.execute('SELECT * FROM visits WHERE id=?',(vid,)).fetchone()
    if not v:raise error('Bill not found',404)
    v=dict(v)
    row=db.execute('SELECT snapshot FROM invoices WHERE visit_id=?',(vid,)).fetchone()
    if row:
        saved=json.loads(row[0])
        from payments import account
        if db.execute('SELECT 1 FROM bill_accounts WHERE visit_id=?',(vid,)).fetchone():saved['account']=account(db,vid,error)
        return {**saved,'refunded_paise':db.execute('SELECT COALESCE(SUM(amount_paise),0) FROM bill_refunds WHERE visit_id=?',(vid,)).fetchone()[0]}
    if v['status']=='open':return {**quote(db,v),'status':'open'}
    # Do not apply today's tax settings to pre-update paid bills.
    return {'visit_id':v['id'],'reservation_id':v.get('reservation_id'),'guest_count':v.get('guest_count'),'table_no':v['table_no'],'status':v['status'],'legacy':True,'items':bill_lines(db,vid),'total_paise':v['total_paise'] or 0,'issued_at':v['closed_at'],'payment':v['payment'],'gst_enabled':False,'invoice_number':None}


def refund_tax(db,vid,amount):
    row=db.execute('SELECT snapshot FROM invoices WHERE visit_id=?',(vid,)).fetchone()
    if not row:return (0,0)
    inv=json.loads(row[0]);total=inv['total_paise']
    if total<=0:return (0,0)
    prev=db.execute('SELECT COALESCE(SUM(amount_paise),0),COALESCE(SUM(cgst_paise),0),COALESCE(SUM(sgst_paise),0) FROM bill_refunds WHERE visit_id=?',(vid,)).fetchone()
    cumulative=prev[0]+amount
    return tuple(max(0,(inv[k]*cumulative+total//2)//total-prev[i+1]) for i,k in enumerate(('cgst_paise','sgst_paise')))
