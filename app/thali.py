"""Independent prepaid/postpaid thali allowances. No table, order or kitchen writes.

All mutations run inside the application's BEGIN IMMEDIATE transaction. Quota
is derived from dated attendance, never a separately decremented counter.
"""
import hashlib
import thali_billing
import json
import re
from datetime import date, datetime, timedelta, timezone
from access import audit

IST = timezone(timedelta(hours=5, minutes=30))
METHODS = ('Cash', 'UPI', 'Card', 'Bank')


def today():
    return datetime.now(IST).date()


def init(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS thali_types(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
      once_price INTEGER NOT NULL DEFAULT 0 CHECK(once_price>=0),
      twice_price INTEGER NOT NULL DEFAULT 0 CHECK(twice_price>=0),
      available INTEGER NOT NULL DEFAULT 1 CHECK(available IN (0,1)),
      revision INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS thali_customers(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL,
      phone TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(name_key,phone));
    CREATE TABLE IF NOT EXISTS thali_passes(
      id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES thali_customers(id),
      type_id INTEGER NOT NULL REFERENCES thali_types(id), type_name TEXT NOT NULL,
      schedule TEXT NOT NULL CHECK(schedule IN ('lunch','dinner','both')),
      quota INTEGER NOT NULL CHECK(quota BETWEEN 1 AND 3660),
      price_paise INTEGER NOT NULL CHECK(price_paise>0),
      start_day TEXT NOT NULL, period_end TEXT NOT NULL, due_on TEXT NOT NULL,
      stage TEXT NOT NULL DEFAULT 'active' CHECK(stage IN ('active','paused','closed')),
      notes TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
      previous_id INTEGER UNIQUE REFERENCES thali_passes(id),
      created_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS thali_attendance(
      id INTEGER PRIMARY KEY, pass_id INTEGER NOT NULL REFERENCES thali_passes(id),
      customer_id INTEGER NOT NULL REFERENCES thali_customers(id),
      service_day TEXT NOT NULL, meal TEXT NOT NULL CHECK(meal IN ('lunch','dinner')),
      actor_id INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      voided_at TEXT, voided_by INTEGER, void_reason TEXT NOT NULL DEFAULT '');
    CREATE UNIQUE INDEX IF NOT EXISTS thali_one_meal ON thali_attendance(customer_id,service_day,meal) WHERE voided_at IS NULL;
    CREATE INDEX IF NOT EXISTS thali_attendance_pass ON thali_attendance(pass_id,service_day);
    CREATE TABLE IF NOT EXISTS thali_payments(
      id INTEGER PRIMARY KEY, pass_id INTEGER NOT NULL REFERENCES thali_passes(id),
      kind TEXT NOT NULL CHECK(kind IN ('payment','reversal')),
      method TEXT NOT NULL CHECK(method IN ('Cash','UPI','Card','Bank')),
      amount_paise INTEGER NOT NULL CHECK((kind='payment' AND amount_paise>0) OR (kind='reversal' AND amount_paise<0)),
      paid_on TEXT NOT NULL, reference TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
      reversed_id INTEGER UNIQUE REFERENCES thali_payments(id), actor_id INTEGER NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE INDEX IF NOT EXISTS thali_receipt_date ON thali_payments(paid_on,method);
    CREATE TRIGGER IF NOT EXISTS thali_payment_no_update BEFORE UPDATE ON thali_payments BEGIN SELECT RAISE(ABORT,'Thali receipts are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS thali_payment_no_delete BEFORE DELETE ON thali_payments BEGIN SELECT RAISE(ABORT,'Thali receipts are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS thali_attendance_no_delete BEFORE DELETE ON thali_attendance BEGIN SELECT RAISE(ABORT,'Void attendance with a reason'); END;
    CREATE TABLE IF NOT EXISTS thali_history(
      id INTEGER PRIMARY KEY, pass_id INTEGER NOT NULL REFERENCES thali_passes(id),
      action TEXT NOT NULL, actor_id INTEGER NOT NULL, details TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS thali_requests(
      request_key TEXT PRIMARY KEY, actor_id INTEGER NOT NULL,
      signature TEXT NOT NULL, result TEXT NOT NULL);
    ''')
    columns={r[1] for r in db.execute('PRAGMA table_info(thali_passes)')}
    if 'voided_at' not in columns:
        db.execute('ALTER TABLE thali_passes ADD COLUMN voided_at TEXT')
    # Only initialise the two choices once; never recreate a deliberately renamed type.
    if not db.execute('SELECT 1 FROM thali_types LIMIT 1').fetchone():
        db.executemany('INSERT INTO thali_types(name) VALUES(?)', [('Standard Thali',), ('Special Thali',)])

    thali_billing.init(db)


def integer(v, label, error, low=1, high=100000000):
    if type(v) is not int or not low <= v <= high:
        raise error('Enter a valid '+label)
    return v


def text(v, label, error, size=120, required=False):
    if not isinstance(v, str) or len(v.strip()) > size or (required and not v.strip()):
        raise error('Enter a valid '+label)
    return v.strip()


def day(v, label, error):
    if not isinstance(v, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', v):
        raise error('Enter a valid '+label)
    try:
        out = date.fromisoformat(v)
    except ValueError:
        raise error('Enter a valid '+label)
    if not 2000 <= out.year <= 2100:
        raise error('Enter a valid '+label)
    return out


def reason(data, error):
    return text(data.get('reason'), 'reason', error, 300, True)


def record(db, pid, action, actor, details):
    db.execute('INSERT INTO thali_history(pass_id,action,actor_id,details) VALUES(?,?,?,?)',
               (pid, action, actor['id'], json.dumps(details, ensure_ascii=False)))
    audit(db, actor, 'thali_'+action, {'thali_pass_id': pid, **details})


SELECT = '''SELECT p.*,c.name,c.phone,
 COALESCE(a.used,0) AS used,COALESCE(m.received,0) AS received_paise,
 (SELECT id FROM thali_passes n WHERE n.previous_id=p.id) AS next_id
 FROM thali_passes p JOIN thali_customers c ON c.id=p.customer_id
 LEFT JOIN (SELECT pass_id,COUNT(*) AS used FROM thali_attendance WHERE voided_at IS NULL GROUP BY pass_id) a ON a.pass_id=p.id
 LEFT JOIN (SELECT pass_id,SUM(amount_paise) AS received FROM thali_payments GROUP BY pass_id) m ON m.pass_id=p.id'''


def decorate(row):
    p = dict(row)
    p['token'] = thali_billing.token(p['id'])
    p['remaining'] = max(0, p['quota']-p['used'])
    p['status'] = 'voided' if p['voided_at'] else 'closed' if p['stage']=='closed' else 'completed' if not p['remaining'] else p['stage']
    p['balance_paise'] = 0 if p['voided_at'] else p['price_paise']-p['received_paise']
    p['paid'] = p['balance_paise']==0
    p['collection_due'] = p['balance_paise']>0 and (p['due_on']<=str(today()) or p['status']=='closed')
    p['renewal_due'] = p['status']=='completed' and p['next_id'] is None
    p['carry_forward'] = p['remaining']>0 and p['period_end']<str(today())
    return p


def get(db, pid, error, detail=False):
    row = db.execute(SELECT+' WHERE p.id=?', (integer(pid,'pass ID',error),)).fetchone()
    if not row:
        raise error('Thali pass not found',404)
    p = decorate(row)
    bill=thali_billing.latest(db,pid)
    p['bill']=bill if bill and bill['status']=='paid' else None
    if detail:
        p['bill_history']=thali_billing.history(db,pid)
        p['attendance']=[dict(r) for r in db.execute('SELECT * FROM thali_attendance WHERE pass_id=? ORDER BY service_day DESC,meal,id DESC',(pid,))]
        p['prior_meals']=[dict(r) for r in db.execute('SELECT id,pass_id,meal,service_day FROM thali_attendance WHERE customer_id=? AND pass_id!=? AND service_day>=? AND voided_at IS NULL',(p['customer_id'],pid,p['start_day']))]
        p['payments']=[dict(r) for r in db.execute('SELECT r.*,(SELECT id FROM thali_payments n WHERE n.reversed_id=r.id) AS reversal_id FROM thali_payments r WHERE pass_id=? ORDER BY id DESC',(pid,))]
        p['history']=[dict(r) for r in db.execute('SELECT * FROM thali_history WHERE pass_id=? ORDER BY id DESC',(pid,))]
    return p


def types(db):
    return [dict(r) for r in db.execute('SELECT * FROM thali_types ORDER BY id')]


def query(db, params, error):
    value=lambda k, default='':params.get(k,[default])[0]
    view=value('view','list')
    base={'today':str(today()),'timezone':'Asia/Kolkata'}
    if view=='bill':return thali_billing.read(db,params,error)
    if view=='bootstrap':
        return {**base,'types':types(db)}
    if view=='detail':
        raw=value('id')
        if not raw.isdigit():raise error('Choose a valid thali pass')
        return {**base,'pass':get(db,int(raw),error,True)}
    if view=='customers':
        q=text(value('q'),'search',error,80).casefold()
        rows=db.execute('SELECT * FROM thali_customers WHERE instr(name_key,?)>0 OR instr(phone,?)>0 ORDER BY name,id LIMIT 31',(q,q)).fetchall()
        return {**base,'customers':[dict(r) for r in rows[:30]],'more':len(rows)>30}
    if view=='report':
        first=day(value('start',str(today())),'start date',error);last=day(value('end',str(today())),'end date',error)
        if first>last or last>today() or (last-first).days>365:raise error('Choose up to 366 days, ending today or earlier')
        meals=[dict(r) for r in db.execute('SELECT service_day,meal,COUNT(*) AS thalis,COUNT(DISTINCT customer_id) AS customers FROM thali_attendance WHERE voided_at IS NULL AND service_day>=? AND service_day<=? GROUP BY service_day,meal ORDER BY service_day DESC,meal',(str(first),str(last)))]
        money=[dict(r) for r in db.execute('SELECT paid_on,method,SUM(amount_paise) AS amount_paise FROM thali_payments WHERE paid_on>=? AND paid_on<=? GROUP BY paid_on,method ORDER BY paid_on DESC,method',(str(first),str(last)))]
        people=db.execute('SELECT COUNT(DISTINCT customer_id) FROM thali_attendance WHERE voided_at IS NULL AND service_day>=? AND service_day<=?',(str(first),str(last))).fetchone()[0]
        return {**base,'start':str(first),'end':str(last),'meals':meals,'collections':money,'unique_customers':people,'total_thalis':sum(r['thalis'] for r in meals),'net_collections':sum(r['amount_paise'] for r in money)}
    if view not in ('list','billing'):raise error('Invalid thali view')
    selected=day(value('day',str(today())),'attendance date',error)
    if selected>today():raise error('Attendance cannot be marked for a future date')
    q=text(value('q'),'search',error,80).casefold()
    status=value('status','active')
    if status not in ('all','active','paused','completed','closed','voided','attention'):raise error('Invalid thali filter')
    raw=value('before')
    if raw and (not raw.isdigit() or int(raw)<1):raise error('Invalid page cursor')
    # Summaries are over all matching records, not just the displayed page.
    rows=[decorate(r) for r in db.execute(SELECT+' ORDER BY p.id DESC')]
    summary={
        'active':sum(p['status']=='active' for p in rows),
        'paused':sum(p['status']=='paused' for p in rows),
        'completed':sum(p['status']=='completed' for p in rows),
        'payment_due_count':sum(p['collection_due'] for p in rows),
        'payment_due_paise':sum(p['balance_paise'] for p in rows if p['collection_due']),
        'renewal_count':sum(p['renewal_due'] for p in rows),
        'today_thalis':db.execute('SELECT COUNT(*) FROM thali_attendance WHERE service_day=? AND voided_at IS NULL',(str(today()),)).fetchone()[0],
        'today_collections':db.execute('SELECT COALESCE(SUM(amount_paise),0) FROM thali_payments WHERE paid_on=?',(str(today()),)).fetchone()[0]}
    def matches(p):
        return (not q or q in (p['name']+' '+p['phone']+' '+p['token']+' TP-'+str(p['id'])).casefold()) and (view=='billing' and (p['collection_due'] or p['renewal_due']) or view=='list' and (status=='all' or status=='attention' and (p['collection_due'] or p['renewal_due']) or p['status']==status))
    matches_all=[p for p in rows if matches(p)]
    filtered=[p for p in matches_all if not raw or p['id']<int(raw)]
    out=filtered[:50]
    for p in out:
        p['marks']=[dict(r) for r in db.execute('SELECT id,pass_id,meal,service_day FROM thali_attendance WHERE customer_id=? AND service_day=? AND voided_at IS NULL',(p['customer_id'],str(selected)))]
    return {**base,'day':str(selected),'passes':out,'summary':summary,'matched_count':len(matches_all),'before':out[-1]['id'] if len(filtered)>50 else None}


def _revision(p, data, error):
    if type(data.get('revision')) is not int or data['revision']!=p['revision']:
        raise error('This pass changed on another screen. Refresh and review before saving.',409)


def _customer(db, data, error):
    if data.get('customer_id') is not None:
        cid=integer(data['customer_id'],'customer',error)
        if not db.execute('SELECT 1 FROM thali_customers WHERE id=?',(cid,)).fetchone():raise error('Customer not found')
        return cid
    name=text(data.get('name'),'customer name',error,100,True)
    phone=text(data.get('phone',''),'phone',error,16)
    if phone and not re.fullmatch(r'\+?\d{7,15}',phone):raise error('Use 7–15 digits for the phone number, or leave it blank')
    old=db.execute('SELECT id FROM thali_customers WHERE name_key=? AND phone=?',(name.casefold(),phone)).fetchone()
    if old:raise error('This customer already exists. Choose them from Existing customer.',409)
    return db.execute('INSERT INTO thali_customers(name,name_key,phone) VALUES(?,?,?)',(name,name.casefold(),phone)).lastrowid


def _payments(db,p,data,actor,key,error):
    rows=data.get('payments')
    if not isinstance(rows,list) or not 1<=len(rows)<=4:raise error('Enter an amount received')
    seen=set();total=0
    for r in rows:
        if not isinstance(r,dict) or r.get('method') not in METHODS or r['method'] in seen:raise error('Choose each payment method only once')
        total+=integer(r.get('amount_paise'),'payment amount',error)
        seen.add(r['method'])
    if total>p['balance_paise']:raise error('Payment exceeds the remaining amount due',409)
    paid_on=day(data.get('paid_on',str(today())),'payment date',error)
    if paid_on>today():raise error('Payment date cannot be in the future')
    note=text(data.get('note',''),'payment note',error,300)
    if paid_on<today():
        if actor['role']!='manager':raise error('Only the manager can enter an earlier payment date',403)
        note=reason(data,error)
    ref=text(data.get('reference',''),'payment reference',error,100)
    ids=[]
    for r in rows:
        ids.append(db.execute("INSERT INTO thali_payments(pass_id,kind,method,amount_paise,paid_on,reference,note,actor_id) VALUES(?,'payment',?,?,?,?,?,?)",(p['id'],r['method'],r['amount_paise'],str(paid_on),ref,note,actor['id'])).lastrowid)
    record(db,p['id'],'payment',actor,{'receipt_ids':ids,'amount_paise':total,'paid_on':str(paid_on),'methods':rows,'reference':ref,'note':note})
    return ids


def mutate(db, data, actor, error):
    action=data.get('action')
    if actor['role'] not in ('manager','cashier'):raise error('Manager or cashier access required',403)
    if action not in ('create','type','mark','payment','pause','resume','close','edit','customer','void_attendance','void_pass') and actor['role']!='manager':raise error('Manager access required for this action',403)
    key=text(data.get('request_key'),'request key',error,64,True)
    if not re.fullmatch(r'[A-Za-z0-9-]{16,64}',key):raise error('A unique request key is required')
    signature=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
    old=db.execute('SELECT * FROM thali_requests WHERE request_key=?',(key,)).fetchone()
    if old:
        if old['actor_id']!=actor['id'] or old['signature']!=signature:raise error('Request key already used for another update',409)
        return json.loads(old['result'])
    pid=None
    if action=='type':
        tid=integer(data.get('type_id'),'thali type',error)
        row=db.execute('SELECT * FROM thali_types WHERE id=?',(tid,)).fetchone()
        if not row:raise error('Thali type not found',404)
        if type(data.get('revision')) is not int or data['revision']!=row['revision']:raise error('Thali settings changed. Refresh.',409)
        name=text(data.get('name'),'thali name',error,80,True)
        if db.execute('SELECT 1 FROM thali_types WHERE name=? COLLATE NOCASE AND id!=?',(name,tid)).fetchone():raise error('The two thali choices need different names')
        once=integer(data.get('once_price'),'30-thali price',error,0);twice=integer(data.get('twice_price'),'60-thali price',error,0)
        available=data.get('available')
        if type(available) is not bool:raise error('Choose thali availability')
        db.execute('UPDATE thali_types SET name=?,once_price=?,twice_price=?,available=?,revision=revision+1 WHERE id=?',(name,once,twice,int(available),tid))
        audit(db,actor,'thali_type',{'type_id':tid,'name':name,'once_price':once,'twice_price':twice,'available':available})
        result={'ok':True,'message':'Thali choice saved. Existing passes keep their saved price and name.'}
    elif action=='create':
        tid=integer(data.get('type_id'),'thali type',error)
        choice=db.execute('SELECT * FROM thali_types WHERE id=? AND available=1',(tid,)).fetchone()
        if not choice:raise error('This thali choice is unavailable',409)
        mode=data.get('schedule')
        if mode not in ('lunch','dinner','both'):raise error('Choose lunch, dinner or both')
        quota=integer(data.get('quota'),'thali allowance',error,1,3660)
        price=integer(data.get('price_paise'),'pass price',error)
        start=day(data.get('start_day'),'start date',error)
        cycle=integer(data.get('cycle_days',30),'billing-cycle days',error,1,366)
        due=day(data.get('due_on',str(start+timedelta(days=cycle))),'payment due date',error)
        if due<start:raise error('Payment due date cannot be before the start date')
        notes=text(data.get('notes',''),'pass notes',error,500)
        cid=_customer(db,data,error)
        prior=db.execute('SELECT id FROM thali_passes WHERE customer_id=? ORDER BY id DESC LIMIT 1',(cid,)).fetchone()
        previous=get(db,prior[0],error) if prior else None
        if previous and previous['status'] in ('active','paused'):raise error('This customer still has '+str(previous['remaining'])+' thalis left. Use the existing pass.',409)
        if data.get('previous_id') is not None and (not previous or data['previous_id']!=previous['id']):raise error('Renewal history changed. Refresh before renewing.',409)
        if previous and previous['status']!='voided':
            last=db.execute('SELECT MAX(service_day) FROM thali_attendance WHERE customer_id=? AND voided_at IS NULL',(cid,)).fetchone()[0]
            if start<day(previous['start_day'],'previous start date',error) or last and str(start)<last:raise error('Renewal must start on or after the last recorded meal date')
        pid=db.execute('INSERT INTO thali_passes(customer_id,type_id,type_name,schedule,quota,price_paise,start_day,period_end,due_on,notes,previous_id,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(cid,tid,choice['name'],mode,quota,price,str(start),str(start+timedelta(days=cycle-1)),str(due),notes,previous['id'] if previous else None,actor['id'])).lastrowid
        record(db,pid,'created',actor,{'customer_id':cid,'type':choice['name'],'schedule':mode,'quota':quota,'price_paise':price,'start_day':str(start),'due_on':str(due),'previous_id':previous['id'] if previous else None})
        if data.get('payments'):_payments(db,get(db,pid,error),data,actor,key,error)
        result={'ok':True,'pass_id':pid,'message':'Thali pass created. Attendance does not create a kitchen order.'}
    else:
        pid=integer(data.get('pass_id'),'pass ID',error)
        p=get(db,pid,error);_revision(p,data,error)
        if action=='mark':
            if p['status']!='active':raise error('This pass is '+p['status']+'. No new attendance can be marked.',409)
            service=day(data.get('day'),'attendance date',error)
            if str(service)<p['start_day'] or service>today():raise error('Choose a date between the pass start and today')
            meal=data.get('meal')
            if meal not in ('lunch','dinner') or p['schedule'] not in ('both',meal):raise error('This meal is not included in the pass')
            note=''
            if service<today():
                if actor['role']!='manager':raise error('Only the manager can enter earlier attendance',403)
                note=reason(data,error)
            if db.execute('SELECT 1 FROM thali_attendance WHERE customer_id=? AND service_day=? AND meal=? AND voided_at IS NULL',(p['customer_id'],str(service),meal)).fetchone():raise error('Attendance already marked for this customer, date and meal',409)
            aid=db.execute('INSERT INTO thali_attendance(pass_id,customer_id,service_day,meal,actor_id,note) VALUES(?,?,?,?,?,?)',(pid,p['customer_id'],str(service),meal,actor['id'],note)).lastrowid
            record(db,pid,'attendance',actor,{'attendance_id':aid,'day':str(service),'meal':meal,'reason':note})
            result={'ok':True,'pass_id':pid,'attendance_id':aid,'message':meal.title()+' marked for '+str(service)+'. '+str(p['remaining']-1)+' thalis left.'}
        elif action=='void_attendance':
            why=reason(data,error);aid=integer(data.get('attendance_id'),'attendance ID',error)
            a=db.execute('SELECT * FROM thali_attendance WHERE id=? AND pass_id=?',(aid,pid)).fetchone()
            if not a or a['voided_at']:raise error('Attendance was already corrected or not found',409)
            if db.execute('SELECT 1 FROM thali_passes WHERE customer_id=? AND id>?',(p['customer_id'],pid)).fetchone():raise error('A newer pass exists. Review the renewal before changing older attendance.',409)
            db.execute('UPDATE thali_attendance SET voided_at=CURRENT_TIMESTAMP,voided_by=?,void_reason=? WHERE id=?',(actor['id'],why,aid))
            record(db,pid,'attendance_voided',actor,{'attendance_id':aid,'day':a['service_day'],'meal':a['meal'],'reason':why})
            result={'ok':True,'pass_id':pid,'message':'Attendance corrected. One thali restored; the original entry remains in history.'}
        elif action=='payment':
            if p['balance_paise']<=0:raise error('This pass is already paid',409)
            ids=_payments(db,p,data,actor,key,error)
            result={'ok':True,'pass_id':pid,'receipt_ids':ids,'message':'Payment recorded once. Thali balance is unchanged.'}
        elif action=='reverse_payment':
            rid=integer(data.get('receipt_id'),'receipt ID',error);why=reason(data,error)
            r=db.execute("SELECT * FROM thali_payments WHERE id=? AND pass_id=? AND kind='payment'",(rid,pid)).fetchone()
            if not r or db.execute('SELECT 1 FROM thali_payments WHERE reversed_id=?',(rid,)).fetchone():raise error('Receipt already corrected or not found',409)
            db.execute("INSERT INTO thali_payments(pass_id,kind,method,amount_paise,paid_on,note,reversed_id,actor_id) VALUES(?,'reversal',?,?,?,?,?,?)",(pid,r['method'],-r['amount_paise'],r['paid_on'],why,rid,actor['id']))
            record(db,pid,'payment_reversed',actor,{'receipt_id':rid,'amount_paise':r['amount_paise'],'original_receipt_day':r['paid_on'],'reason':why})
            result={'ok':True,'pass_id':pid,'message':'Mistaken receipt reversed on its original receipt date. This does not issue a bank refund.'}
        elif action=='void_pass':
            why=reason(data,error)
            if p['voided_at'] or p['used'] or db.execute('SELECT 1 FROM thali_attendance WHERE pass_id=? UNION ALL SELECT 1 FROM thali_payments WHERE pass_id=?',(pid,pid)).fetchone():
                raise error('Only an unused pass with no attendance or payment records can be cancelled without a charge.',409)
            db.execute("UPDATE thali_passes SET stage='closed',voided_at=CURRENT_TIMESTAMP WHERE id=?",(pid,))
            record(db,pid,'voided',actor,{'reason':why,'original_price_paise':p['price_paise']})
            result={'ok':True,'pass_id':pid,'message':'Unused registration cancelled without a charge. Original details remain in history.'}
        elif action=='customer':
            why=reason(data,error)
            name=text(data.get('name'),'customer name',error,100,True)
            phone=text(data.get('phone',''),'phone',error,16)
            if phone and not re.fullmatch(r'\+?\d{7,15}',phone):raise error('Use 7–15 digits for the phone number, or leave it blank')
            if db.execute('SELECT 1 FROM thali_customers WHERE name_key=? AND phone=? AND id!=?',(name.casefold(),phone,p['customer_id'])).fetchone():raise error('Another registered customer has this name and phone. Do not merge their passes.',409)
            db.execute('UPDATE thali_customers SET name=?,name_key=?,phone=? WHERE id=?',(name,name.casefold(),phone,p['customer_id']))
            db.execute('UPDATE thali_passes SET revision=revision+1 WHERE customer_id=? AND id!=?',(p['customer_id'],pid))
            record(db,pid,'customer_corrected',actor,{'old_name':p['name'],'old_phone':p['phone'],'name':name,'phone':phone,'reason':why})
            result={'ok':True,'pass_id':pid,'message':'Customer details corrected across their linked passes.'}
        elif action in ('pause','resume','close'):
            why=reason(data,error)
            if action=='pause' and p['status']!='active' or action=='resume' and p['status']!='paused' or action=='close' and p['status'] not in ('active','paused'):raise error('Pass status changed. Refresh.',409)
            stage={'pause':'paused','resume':'active','close':'closed'}[action]
            db.execute('UPDATE thali_passes SET stage=? WHERE id=?',(stage,pid))
            record(db,pid,action,actor,{'reason':why,'remaining':p['remaining'],'balance_paise':p['balance_paise']})
            result={'ok':True,'pass_id':pid,'message':'Pass '+stage+'. Attendance and payment history retained.'}
        elif action=='edit':
            if p['status']=='voided':raise error('A cancelled registration cannot be edited. Create its replacement pass.',409)
            why=reason(data,error)
            notes=text(data.get('notes',''),'pass notes',error,500)
            due=day(data.get('due_on'),'payment due date',error)
            if str(due)<p['start_day']:raise error('Due date cannot be before the pass start')
            # Financial terms/allowance become fixed once there is real activity.
            quota=integer(data.get('quota',p['quota']),'thali allowance',error,1,3660)
            price=integer(data.get('price_paise',p['price_paise']),'pass price',error)
            changed=quota!=p['quota'] or price!=p['price_paise']
            if changed and (p['used'] or db.execute('SELECT 1 FROM thali_payments WHERE pass_id=?',(pid,)).fetchone()):raise error('Price and allowance are locked after attendance or payment. Notes and due date can still be corrected.',409)
            db.execute('UPDATE thali_passes SET due_on=?,notes=?,quota=?,price_paise=? WHERE id=?',(str(due),notes,quota,price,pid))
            record(db,pid,'edited',actor,{'due_on':str(due),'notes':notes,'quota':quota,'price_paise':price,'reason':why})
            result={'ok':True,'pass_id':pid,'message':'Pass details updated'}
        else:raise error('Unknown thali action')
        db.execute('UPDATE thali_passes SET revision=revision+1 WHERE id=?',(pid,))
    if pid is not None:
        bill=thali_billing.sync(db,pid,actor,data.get('reason') or 'Payment corrected')
        result['token']=thali_billing.token(pid)
        result['bill_number']=bill['number'] if bill else None
    db.execute('INSERT INTO thali_requests(request_key,actor_id,signature,result) VALUES(?,?,?,?)',(key,actor['id'],signature,json.dumps(result)))
    return result


def collection_methods(db,start,end):
    first=(datetime.fromisoformat(start)+timedelta(hours=5,minutes=30)).date().isoformat()
    last=(datetime.fromisoformat(end)+timedelta(hours=5,minutes=30)).date().isoformat()
    return {r['method']:r['net'] for r in db.execute('SELECT method,SUM(amount_paise) AS net FROM thali_payments WHERE paid_on>=? AND paid_on<? GROUP BY method',(first,last))}


def audit_problems(db):
    problems=[]
    for r in db.execute(SELECT):
        p=dict(r)
        if p['used']>p['quota'] or not 0<=p['received_paise']<=p['price_paise']:
            problems.append((p['id'],'Quota or receipt balance is outside its valid range'))
    for r in db.execute('''SELECT a.pass_id FROM thali_attendance a JOIN thali_passes p ON p.id=a.pass_id
      WHERE a.customer_id!=p.customer_id OR a.service_day<p.start_day
      OR (p.schedule!='both' AND a.meal!=p.schedule)'''):
        problems.append((r[0],'Attendance does not match the customer, start date or included meal'))
    for r in db.execute('''SELECT r.pass_id FROM thali_payments r LEFT JOIN thali_payments o ON o.id=r.reversed_id
      WHERE r.kind='reversal' AND (o.id IS NULL OR o.kind!='payment' OR o.pass_id!=r.pass_id OR
      o.method!=r.method OR o.paid_on!=r.paid_on OR o.amount_paise!=-r.amount_paise)'''):
        problems.append((r[0],'Receipt reversal does not match its original payment'))
    for r in db.execute('''SELECT p.id FROM thali_passes p JOIN thali_passes n ON n.previous_id=p.id
      LEFT JOIN (SELECT pass_id,COUNT(*) AS used FROM thali_attendance WHERE voided_at IS NULL GROUP BY pass_id) a ON a.pass_id=p.id
      WHERE n.customer_id!=p.customer_id OR (p.stage!='closed' AND COALESCE(a.used,0)<p.quota)'''):
        problems.append((r[0],'Renewal is linked to an incomplete or different customer pass'))
    return problems+thali_billing.audit_problems(db)
