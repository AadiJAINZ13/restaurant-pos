"""Manual marketplace orders. Operational tickets reuse kitchen and recipe services."""
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from recipes import capture_recipe, cancel_visit_recipe
from access import audit

IST = timezone(timedelta(hours=5, minutes=30))
CHANNELS = ('swiggy', 'zomato')

def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS online_orders(
      visit_id INTEGER PRIMARY KEY REFERENCES visits(id), channel TEXT NOT NULL,
      external_id TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'active',
      customer_total INTEGER NOT NULL, finance TEXT, finance_state TEXT NOT NULL DEFAULT 'pending',
      subtotal INTEGER NOT NULL, notes TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
      created_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      handed_at TEXT, cancelled_at TEXT, cancellation_reason TEXT NOT NULL DEFAULT '',
      UNIQUE(channel,external_id));
    CREATE TABLE IF NOT EXISTS online_issues(
      id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES online_orders(visit_id),
      kind TEXT NOT NULL, note TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
      created_by INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      resolved_by INTEGER, resolved_at TEXT, resolution TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS online_issue_visit ON online_issues(visit_id,status);
    CREATE TABLE IF NOT EXISTS online_prices(
      channel TEXT NOT NULL, item_id INTEGER NOT NULL REFERENCES menu(id),
      price INTEGER NOT NULL, aliases TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
      PRIMARY KEY(channel,item_id));
    CREATE TABLE IF NOT EXISTS online_requests(
      request_key TEXT PRIMARY KEY, actor_id INTEGER NOT NULL, signature TEXT NOT NULL, result TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS online_settlements(
      id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES online_orders(visit_id),
      reference TEXT NOT NULL, received INTEGER NOT NULL, deductions INTEGER NOT NULL,
      settled_on TEXT NOT NULL, note TEXT NOT NULL, actor_id INTEGER NOT NULL,
      reversed_id INTEGER REFERENCES online_settlements(id), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(visit_id,reference), UNIQUE(reversed_id));
    CREATE TABLE IF NOT EXISTS online_history(
      id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES online_orders(visit_id),
      action TEXT NOT NULL, actor_id INTEGER NOT NULL, details TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE INDEX IF NOT EXISTS online_created ON online_orders(created_at,visit_id);
    CREATE INDEX IF NOT EXISTS online_settled ON online_settlements(settled_on,visit_id);
    """)

    columns={r[1] for r in db.execute('PRAGMA table_info(online_orders)')}
    for name,sql in [('prep_minutes','INTEGER'),('due_at','TEXT'),('rider_name',"TEXT NOT NULL DEFAULT ''"),('rider_arrived_at','TEXT'),('packing_record','TEXT')]:
        if name not in columns:db.execute('ALTER TABLE online_orders ADD COLUMN '+name+' '+sql)
    for event in ('INSERT','UPDATE'):
        db.execute('CREATE TRIGGER IF NOT EXISTS online_service_'+event.lower()+' AFTER '+event+' ON online_orders BEGIN UPDATE service_meta SET revision=revision+1 WHERE id=1; END')

def number(value, label, error, low=0, high=100000000):
    if type(value) is not int or not low <= value <= high:
        raise error('Enter a valid '+label)
    return value

def text(value, label, error, limit=120, required=False):
    if not isinstance(value,str) or len(value.strip()) > limit or (required and not value.strip()):
        raise error('Enter a valid '+label)
    return value.strip()

def channel(value,error):
    if value not in CHANNELS:raise error('Choose Swiggy or Zomato')
    return value

def find(db,vid,error):
    row=db.execute('SELECT * FROM online_orders WHERE visit_id=?',(number(vid,'order',error,1),)).fetchone()
    if not row:raise error('Online order not found',404)
    return dict(row)

def guard(db,vid,error):
    if db.execute('SELECT 1 FROM online_orders WHERE visit_id=?',(vid,)).fetchone():
        raise error('Open Online orders to update this platform order.',409)

def history(db,vid,action,actor,details):
    db.execute('INSERT INTO online_history(visit_id,action,actor_id,details) VALUES(?,?,?,?)',
               (vid,action,actor['id'],json.dumps(details)))
    audit(db,actor,'online_'+action,{'visit_id':vid,**details})

def validate_finance(raw,subtotal,customer_total,error):
    if not isinstance(raw,dict):raise error('Enter the platform price breakdown')
    keys=('restaurant_discount','platform_discount','packing','tax','platform_charges','merchant_amount')
    f={k:number(raw.get(k),k.replace('_',' '),error) for k in keys}
    if f['restaurant_discount']+f['platform_discount']>subtotal+f['packing']+f['tax']:
        raise error('Discounts exceed the food, packing and tax amount')
    calculated=subtotal+f['packing']+f['tax']+f['platform_charges']-f['restaurant_discount']-f['platform_discount']
    if calculated!=customer_total:raise error('Price breakdown does not match the customer order total',409)
    f['note']=text(raw.get('note',''),'verification note',error,500)
    # Merchant entitlement comes from the merchant record, including its tax treatment.
    return f

def financial_row(db,o):
    f=json.loads(o['finance']) if o['finance'] else None
    paid=db.execute('SELECT COALESCE(SUM(received),0),COALESCE(SUM(deductions),0) FROM online_settlements WHERE visit_id=?',(o['visit_id'],)).fetchone()
    o.update(finance=f,bank_received=paid[0],deductions=paid[1],
             outstanding=f['merchant_amount']-paid[0]-paid[1] if f else None)
    return o

def dispatch_state(db,vid):
    o=db.execute('SELECT o.stage,v.status AS visit_status FROM online_orders o JOIN visits v ON v.id=o.visit_id WHERE o.visit_id=?',(vid,)).fetchone()
    tickets=[dict(t) for t in db.execute("SELECT id,status FROM tickets WHERE visit_id=? ORDER BY id",(vid,))]
    live=[t for t in tickets if t['status'] in ('new','preparing','ready') and o['visit_status'] in ('open','closed')]
    state=o['stage'] if o['stage']!='active' else 'in_kitchen_queue' if live else 'needs_review'
    return {'state':state,'order_status':o['stage'],'visit_status':o['visit_status'],'tickets':tickets,'active_ticket_ids':[t['id'] for t in live]}

def duplicate_matches(db,vid,data):
    saved=db.execute('SELECT stage,customer_total,notes FROM online_orders WHERE visit_id=?',(vid,)).fetchone()
    if saved['stage']!='active':return None
    items=data.get('items')
    if not isinstance(items,list) or type(data.get('customer_total')) is not int:return False
    try:
        if any(not isinstance(l,dict) or any(type(l.get(k)) is not int for k in ('id','qty','price')) or not isinstance(l.get('note',''),str) for l in items):return False
        proposed=sorted((l['id'],l['qty'],l['price'],l.get('note','').strip()) for l in items)
        actual=sorted((l['item_id'],l['qty'],l['unit_paise'],l['note']) for l in db.execute('SELECT l.* FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND l.qty>0',(vid,)))
        return proposed==actual and saved['customer_total']==data['customer_total'] and saved['notes']==str(data.get('notes','')).strip()
    except (KeyError,TypeError):return False

def order(db,o,detail=False):
    o=financial_row(db,dict(o))
    o['dispatch']=dispatch_state(db,o['visit_id'])
    o['lines']=[dict(r) for r in db.execute("""SELECT l.*,t.status AS ticket_status FROM lines l
        JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? ORDER BY l.id""",(o['visit_id'],))]
    o['ready']=any(l['qty']>0 for l in o['lines']) and all(l['service_status'] in ('ready','served') for l in o['lines'] if l['qty']>0) and o['stage']=='active'
    o['open_issues']=db.execute("SELECT COUNT(*) FROM online_issues WHERE visit_id=? AND status='open'",(o['visit_id'],)).fetchone()[0]
    o['packing_record']=json.loads(o['packing_record']) if o['packing_record'] else None
    if detail:
        o['issues']=[dict(r) for r in db.execute('SELECT * FROM online_issues WHERE visit_id=? ORDER BY id DESC',(o['visit_id'],))]
        o['history']=[dict(r) for r in db.execute('SELECT * FROM online_history WHERE visit_id=? ORDER BY id',(o['visit_id'],))]
        o['settlements']=[dict(r) for r in db.execute('SELECT * FROM online_settlements WHERE visit_id=? ORDER BY id',(o['visit_id'],))]
    return o

def listing(db,params,error):
    def val(k,default=''):return params.get(k,[default])[0]
    scope=val('channel','all');status=val('status','active');q=text(val('q'),'search',error,80)
    if scope not in ('all',*CHANNELS) or status not in ('all','active','handed','cancelled','pending','unsettled','ready','cooking','late','rider','issues'):raise error('Invalid online filter')
    where=[];args=[]
    if scope!='all':where.append('channel=?');args.append(scope)
    if status in ('active','handed','cancelled'):where.append('stage=?');args.append(status)
    ready_sql="EXISTS(SELECT 1 FROM tickets t JOIN lines l ON l.ticket_id=t.id WHERE t.visit_id=online_orders.visit_id AND l.qty>0) AND NOT EXISTS(SELECT 1 FROM tickets t JOIN lines l ON l.ticket_id=t.id WHERE t.visit_id=online_orders.visit_id AND l.qty>0 AND l.service_status NOT IN ('ready','served'))"
    if status in ('ready','cooking','late','rider'):
        where.append("stage='active'")
    if status=='ready':where.append('('+ready_sql+')')
    if status=='cooking':where.append('NOT ('+ready_sql+')')
    if status=='late':where.append("due_at IS NOT NULL AND due_at<CURRENT_TIMESTAMP AND NOT ("+ready_sql+')')
    if status=='rider':where.append('rider_arrived_at IS NOT NULL')
    if status=='issues':where.append("EXISTS(SELECT 1 FROM online_issues i WHERE i.visit_id=online_orders.visit_id AND i.status='open')")
    exact=val('external_id')
    if exact:where.append('external_id=?');args.append(text(exact,'platform order ID',error,80).upper())
    if status=='pending':where.append("finance_state='pending'")
    if q:where.append("(instr(lower(external_id),lower(?))>0 OR CAST(visit_id AS TEXT)=?)");args.extend([q,q])
    sort=val('sort','newest')
    if sort not in ('oldest','newest'):raise error('Choose a valid sort')
    cursor=val('after' if sort=='oldest' else 'before')
    if cursor:where.append('visit_id>? ' if sort=='oldest' else 'visit_id<?');args.append(number(int(cursor),'cursor',error,1))
    if status=='unsettled':
        where.append("""(finance_state='pending' OR
          json_extract(finance,'$.merchant_amount') != COALESCE((SELECT SUM(received+deductions)
          FROM online_settlements s WHERE s.visit_id=online_orders.visit_id),0))""")
    rows=list(db.execute('SELECT * FROM online_orders'+(' WHERE '+' AND '.join(where) if where else '')+(' ORDER BY visit_id ASC LIMIT 51' if sort=='oldest' else ' ORDER BY visit_id DESC LIMIT 51'),args))
    return {'orders':[order(db,r) for r in rows[:50]],'after' if sort=='oldest' else 'before':rows[49]['visit_id'] if len(rows)>50 else None}

def report(db,params,error):
    today=datetime.now(IST).date()
    first=date.fromisoformat(params.get('start',[str(today)])[0])
    last=date.fromisoformat(params.get('end',[str(today)])[0])
    if first>last or last>today or (last-first).days>365:raise error('Select up to 366 days, ending today or earlier')
    def bound(d):return datetime.combine(d,datetime.min.time(),IST).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    result=[]
    for c in CHANNELS:
        rows=[{**dict(r),'finance':json.loads(r['finance']) if r['finance'] else None} for r in db.execute('SELECT * FROM online_orders WHERE channel=? AND created_at>=? AND created_at<?',(c,bound(first),bound(last+timedelta(days=1))))]
        sums=db.execute("""SELECT COALESCE(SUM(s.received),0),COALESCE(SUM(s.deductions),0)
            FROM online_settlements s JOIN online_orders o ON o.visit_id=s.visit_id
            WHERE o.channel=? AND s.settled_on>=? AND s.settled_on<=?""",(c,str(first),str(last))).fetchone()
        balances=db.execute("""SELECT COALESCE(SUM(CASE WHEN o.finance IS NOT NULL THEN json_extract(o.finance,'$.merchant_amount')-COALESCE(s.allocated,0) ELSE 0 END),0),
          COALESCE(SUM(CASE WHEN o.finance_state='pending' THEN 1 ELSE 0 END),0),
          COALESCE(SUM(CASE WHEN o.finance IS NOT NULL THEN 1 ELSE 0 END),0)
          FROM online_orders o LEFT JOIN (SELECT visit_id,SUM(received+deductions) AS allocated FROM online_settlements GROUP BY visit_id) s ON s.visit_id=o.visit_id WHERE o.channel=?""",(c,)).fetchone()
        result.append({'channel':c,'orders':len(rows),
          'customer_order_total':sum(r['customer_total'] for r in rows if r['stage']!='cancelled'),
          'item_subtotal':sum(r['subtotal'] for r in rows if r['stage']!='cancelled'),
          'cancelled_customer_total':sum(r['customer_total'] for r in rows if r['stage']=='cancelled'),
          'active_orders':sum(r['stage']=='active' for r in rows),
          'handed_orders':sum(r['stage']=='handed' for r in rows),
          'handed_customer_total':sum(r['customer_total'] for r in rows if r['stage']=='handed'),
          'verified_count':sum(r['finance'] is not None for r in rows),
          'verified_all':balances[2],
          'cancelled':sum(r['stage']=='cancelled' for r in rows),
          'pending':sum(r['finance_state']=='pending' for r in rows),
          'merchant_amount':sum(r['finance']['merchant_amount'] for r in rows if r['finance']),
          'restaurant_discount':sum(r['finance']['restaurant_discount'] for r in rows if r['finance']),
          'platform_discount':sum(r['finance']['platform_discount'] for r in rows if r['finance']),
          'received':sums[0],'deductions':sums[1],
          'outstanding':balances[0],
          'unverified_all':balances[1]})
    dishes=[dict(r) for r in db.execute("""SELECT o.channel,l.item_id,l.name,SUM(l.qty) AS quantity FROM online_orders o
       JOIN tickets t ON t.visit_id=o.visit_id JOIN lines l ON l.ticket_id=t.id WHERE o.stage!='cancelled'
       AND o.created_at>=? AND o.created_at<? GROUP BY o.channel,l.item_id,l.name ORDER BY quantity DESC LIMIT 20""",(bound(first),bound(last+timedelta(days=1))))]
    return {'start':str(first),'end':str(last),'channels':result,'top_items':dishes}

def mutate(db,data,actor,error):
    if actor['role'] not in ('manager','cashier'):raise error('Manager or cashier access required',403)
    key=text(data.get('request_key'),'request key',error,64,True)
    if not re.fullmatch(r'[A-Za-z0-9-]{16,64}',key):raise error('A unique request key is required')
    signature=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
    prior=db.execute('SELECT * FROM online_requests WHERE request_key=?',(key,)).fetchone()
    if prior:
        if prior['actor_id']!=actor['id'] or prior['signature']!=signature:raise error('Request key already used',409)
        return json.loads(prior['result'])
    action=data.get('action')
    if action in ('price','finance','settle','reverse','cancel','resolve_issue') and actor['role']!='manager':
        raise error('Manager access required for this action',403)
    if action=='price':
        c=channel(data.get('channel'),error);iid=number(data.get('item_id'),'dish',error,1)
        if not db.execute('SELECT 1 FROM menu WHERE id=?',(iid,)).fetchone():raise error('Dish not found')
        old=db.execute('SELECT * FROM online_prices WHERE channel=? AND item_id=?',(c,iid)).fetchone()
        if data.get('revision')!=(old['revision'] if old else 0):raise error('Price changed. Refresh.',409)
        price=number(data.get('price'),'price',error,1)
        aliases=text(data.get('aliases',''),'search aliases',error,300)
        db.execute("""INSERT INTO online_prices(channel,item_id,price,aliases) VALUES(?,?,?,?)
          ON CONFLICT(channel,item_id) DO UPDATE SET price=excluded.price,aliases=excluded.aliases,revision=online_prices.revision+1""",(c,iid,price,aliases))
        audit(db,actor,'online_price',{'channel':c,'item_id':iid,'price':price})
        result={'ok':True,'message':'Platform price saved'}
    elif action in ('create','edit'):
        c=channel(data.get('channel'),error)
        external=text(data.get('external_id'),'platform order ID',error,80,True).upper()
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9 -]{0,79}',external):raise error('Use the platform order ID exactly as shown')
        editing=None
        if action=='edit':
            editing=find(db,data.get('visit_id'),error)
            if type(data.get('revision')) is not int or editing['revision']!=data.get('revision'):raise error('Order changed. Refresh before editing.',409)
            if editing['stage']!='active' or db.execute("SELECT 1 FROM tickets WHERE visit_id=? AND status NOT IN ('new','cancelled')",(editing['visit_id'],)).fetchone():raise error('Kitchen has started. Item edits are locked. Report an issue and coordinate with the manager and platform support.',409)
            if c!=editing['channel'] or external!=editing['external_id']:raise error('The platform and order ID cannot change',409)
        duplicate=db.execute('SELECT visit_id FROM online_orders WHERE channel=? AND external_id=?',(c,external)).fetchone()
        if duplicate and not editing:
            result={'ok':True,'visit_id':duplicate[0],'duplicate':True,'payload_matches':duplicate_matches(db,duplicate[0],data),'dispatch':dispatch_state(db,duplicate[0]),'message':'Existing order found. Review its current status; no new ticket was created.'}
        else:
            items=data.get('items')
            if not isinstance(items,list) or not 1<=len(items)<=50:raise error('Choose 1–50 dishes')
            prepared=[];subtotal=0
            for item in items:
                if not isinstance(item,dict):raise error('Invalid item')
                iid=number(item.get('id'),'dish',error,1);qty=number(item.get('qty'),'quantity',error,1,100)
                price=number(item.get('price'),'unit price',error,0);note=text(item.get('note',''),'cooking note',error,120)
                menu=db.execute('SELECT * FROM menu WHERE id=?',(iid,)).fetchone()
                if not menu:raise error('This dish is no longer in the menu. Refresh and review the order.',409)
                if not menu['available']:raise error(menu['name']+' is currently unavailable. Remove it or ask the manager to update availability.',409)
                prepared.append((menu,qty,price,note));subtotal+=qty*price
            if subtotal>100000000:raise error('Order amount is too large')
            customer=number(data.get('customer_total'),'customer total',error)
            notes=text(data.get('notes',''),'order notes',error,500)
            prep=number(data.get('prep_minutes',20),'preparation minutes',error,5,180)
            if editing:
                vid=editing['visit_id']
                before=order(db,editing)
                db.execute("UPDATE lines SET qty=0,service_status='cancelled' WHERE ticket_id IN (SELECT id FROM tickets WHERE visit_id=?)",(vid,))
                db.execute("UPDATE tickets SET status='cancelled',cancelled_at=CURRENT_TIMESTAMP WHERE visit_id=?",(vid,))
                db.execute("UPDATE online_orders SET customer_total=?,subtotal=?,notes=?,finance=NULL,finance_state='pending',revision=revision+1 WHERE visit_id=?",(customer,subtotal,notes,vid))
                history(db,vid,'edited_before_preparation',actor,{'before':before})
            else:
                vid=db.execute("INSERT INTO visits(table_no,order_type) VALUES(0,'parcel')").lastrowid
                db.execute('INSERT INTO online_orders(visit_id,channel,external_id,customer_total,subtotal,notes,created_by) VALUES(?,?,?,?,?,?,?)',(vid,c,external,customer,subtotal,notes,actor['id']))
            if not editing:db.execute("UPDATE online_orders SET prep_minutes=?,due_at=datetime('now',?) WHERE visit_id=?",(prep,'+'+str(prep)+' minutes',vid))
            tid=db.execute('INSERT INTO tickets(visit_id) VALUES(?)',(vid,)).lastrowid
            for menu,qty,price,note in prepared:
                lid=db.execute('INSERT INTO lines(ticket_id,item_id,name,qty,unit_paise,note) VALUES(?,?,?,?,?,?)',(tid,menu['id'],menu['name'],qty,price,note)).lastrowid
                capture_recipe(db,lid,menu['id'])
            history(db,vid,'revised_ticket' if editing else 'created',actor,{'channel':c,'external_id':external,'subtotal':subtotal,'customer_total':customer,'notes':notes,'items':[{'id':m['id'],'name':m['name'],'qty':q,'unit_price':p,'note':n} for m,q,p,n in prepared]})
            result={'ok':True,'visit_id':vid,'ticket_id':tid,'dispatch':dispatch_state(db,vid),'message':'Order saved and sent to kitchen. Price breakdown pending.'}
    else:
        o=find(db,data.get('visit_id'),error);vid=o['visit_id']
        if type(data.get('revision')) is not int or data['revision']!=o['revision']:raise error('Order changed. Refresh before continuing.',409)
        if action=='handover':
            if o['stage']!='active':raise error('Order was already handed over or cancelled',409)
            ready=order(db,o)
            if not ready['ready']:raise error('Kitchen must mark every dish ready before pickup',409)
            checks=data.get('packed_lines')
            if not isinstance(checks,list) or not checks or any(not isinstance(l,dict) or type(l.get('id')) is not int or type(l.get('qty')) is not int for l in checks):raise error('Review the packing checklist before handover',409)
            actual=sorted((l['id'],l['qty']) for l in ready['lines'] if l['qty']>0)
            if sorted((l['id'],l['qty']) for l in checks)!=actual or data.get('matched_order') is not True:raise error('Check every item and match the order ID with the rider',409)
            bags=number(data.get('bags',1),'bag count',error,1,20)
            rider=text(data.get('rider_name',o['rider_name']),'rider name',error,80)
            record={'items':checks,'matched_order':True,'bags':bags,'rider':rider,'checked_by':actor['id']}
            db.execute('UPDATE online_orders SET packing_record=?,rider_name=? WHERE visit_id=?',(json.dumps(record),rider,vid))
            history(db,vid,'packing_checked',actor,record)
            db.execute("UPDATE online_orders SET stage='handed',handed_at=CURRENT_TIMESTAMP WHERE visit_id=?",(vid,))
            db.execute("UPDATE visits SET status='closed',closed_at=CURRENT_TIMESTAMP,payment='Due',total_paise=0,revision=revision+1 WHERE id=?",(vid,))
            db.execute("UPDATE lines SET service_status='served',served_at=CURRENT_TIMESTAMP,served_role=? WHERE qty>0 AND ticket_id IN (SELECT id FROM tickets WHERE visit_id=?)",(actor['role'],vid))
            db.execute("UPDATE tickets SET status='served',served_at=CURRENT_TIMESTAMP,served_role=? WHERE visit_id=? AND status!='cancelled'",(actor['role'],vid))
        elif action in ('timing','rider','notes'):
            if o['stage']!='active':raise error('This order is no longer active',409)
            if action=='timing':
                minutes=number(data.get('minutes'),'remaining preparation minutes',error,5,180)
                reason=text(data.get('reason'),'delay reason',error,240,True)
                db.execute("UPDATE online_orders SET due_at=datetime('now',?),prep_minutes=? WHERE visit_id=?",('+'+str(minutes)+' minutes',minutes,vid))
                history(db,vid,'preparation_time_changed',actor,{'previous_due':o['due_at'],'remaining_minutes':minutes,'reason':reason})
            elif action=='rider':
                if type(data.get('arrived')) is not bool:raise error('Choose rider arrival status')
                name=text(data.get('rider_name',''),'rider name',error,80)
                if data['arrived']:db.execute('UPDATE online_orders SET rider_name=?,rider_arrived_at=COALESCE(rider_arrived_at,CURRENT_TIMESTAMP) WHERE visit_id=?',(name,vid))
                else:
                    reason=text(data.get('reason'),'arrival correction reason',error,240,True)
                    db.execute('UPDATE online_orders SET rider_name=?,rider_arrived_at=NULL WHERE visit_id=?',(name,vid))
                history(db,vid,'rider_arrival_changed',actor,{'arrived':data['arrived'],'rider':name,'previous_arrival':o['rider_arrived_at'],'reason':data.get('reason','')})
            else:
                note=text(data.get('notes',''),'packing notes',error,500)
                db.execute('UPDATE online_orders SET notes=? WHERE visit_id=?',(note,vid))
                history(db,vid,'packing_note_changed',actor,{'before':o['notes'],'after':note})
        elif action=='issue':
            kind=data.get('kind')
            if kind not in ('unavailable_item','rider_delay','missing_item','refund_request','other'):raise error('Choose an issue type')
            note=text(data.get('note'),'issue details',error,500,True)
            iid=db.execute('INSERT INTO online_issues(visit_id,kind,note,created_by) VALUES(?,?,?,?)',(vid,kind,note,actor['id'])).lastrowid
            history(db,vid,'issue_reported',actor,{'issue_id':iid,'kind':kind,'note':note})
        elif action=='resolve_issue':
            iid=number(data.get('issue_id'),'issue',error,1)
            reason=text(data.get('resolution'),'resolution',error,500,True)
            if not db.execute("UPDATE online_issues SET status='resolved',resolution=?,resolved_by=?,resolved_at=CURRENT_TIMESTAMP WHERE id=? AND visit_id=? AND status='open'",(reason,actor['id'],iid,vid)).rowcount:raise error('Issue already resolved or not found',409)
            history(db,vid,'issue_resolved',actor,{'issue_id':iid,'resolution':reason})
        elif action=='finance':
            customer=number(data.get('customer_total'),'customer total',error)
            f=validate_finance(data.get('finance'),o['subtotal'],customer,error)
            reason=text(data.get('reason'),'change reason',error,240,True)
            db.execute("UPDATE online_orders SET customer_total=?,finance=?,finance_state='verified' WHERE visit_id=?",(customer,json.dumps(f),vid))
            history(db,vid,'finance_revision',actor,{'before':o['finance'],'after':f,'reason':reason})
        elif action=='cancel':
            if o['stage']=='cancelled':raise error('Order already cancelled',409)
            reason=text(data.get('reason'),'cancellation reason',error,240,True)
            if o['stage']=='active':
                from order_control import audit as kitchen_audit
                before=order(db,o)['lines']
                kitchen_audit(db,{'id':vid},'cancel',o['channel'].upper()+' '+o['external_id']+': '+reason,before,{'status':'cancelled'})
                cancel_visit_recipe(db,vid,reason)
                db.execute("UPDATE lines SET qty=0,service_status='cancelled' WHERE ticket_id IN (SELECT id FROM tickets WHERE visit_id=?)",(vid,))
                db.execute("UPDATE tickets SET status='cancelled',cancelled_at=CURRENT_TIMESTAMP WHERE visit_id=?",(vid,))
                db.execute("UPDATE visits SET status='cancelled',closed_at=CURRENT_TIMESTAMP,total_paise=0,revision=revision+1 WHERE id=?",(vid,))
            db.execute("UPDATE online_orders SET stage='cancelled',cancelled_at=CURRENT_TIMESTAMP,cancellation_reason=?,finance_state='pending',finance=NULL WHERE visit_id=?",(reason,vid))
            # Any compensation/reversal is verified against the platform after cancellation.
            history(db,vid,'cancelled',actor,{'reason':reason,'previous_stage':o['stage'],'previous_finance':o['finance']})
        elif action=='settle':
            if o['finance_state']!='verified':raise error('Verify the price breakdown first',409)
            amount=number(data.get('received'),'bank amount',error);deductions=number(data.get('deductions'),'deductions',error)
            if amount+deductions==0:raise error('Enter bank amount or deductions')
            remaining=financial_row(db,o)['outstanding']
            if amount+deductions>remaining:raise error('Settlement exceeds the remaining platform amount. Review the breakdown.',409)
            reference=text(data.get('reference'),'payout reference',error,100,True)
            if db.execute('SELECT 1 FROM online_settlements WHERE visit_id=? AND reference=?',(vid,reference)).fetchone():raise error('This payout reference is already recorded for this order',409)
            day=date.fromisoformat(data.get('settled_on',''))
            if day>datetime.now(IST).date() or day<date(2000,1,1):raise error('Choose a valid bank receipt date')
            note=text(data.get('note',''),'settlement note',error,500,True)
            db.execute('INSERT INTO online_settlements(visit_id,reference,received,deductions,settled_on,note,actor_id) VALUES(?,?,?,?,?,?,?)',(vid,reference,amount,deductions,str(day),note,actor['id']))
        elif action=='reverse':
            sid=number(data.get('settlement_id'),'settlement',error,1)
            s=db.execute('SELECT * FROM online_settlements WHERE id=? AND visit_id=?',(sid,vid)).fetchone()
            if not s or s['reversed_id'] or db.execute('SELECT 1 FROM online_settlements WHERE reversed_id=?',(sid,)).fetchone():raise error('Settlement already reversed or unavailable',409)
            note=text(data.get('reason'),'reversal reason',error,500,True)
            db.execute('INSERT INTO online_settlements(visit_id,reference,received,deductions,settled_on,note,actor_id,reversed_id) VALUES(?,?,?,?,?,?,?,?)',(vid,'REV-'+str(sid),-s['received'],-s['deductions'],s['settled_on'],note,actor['id'],sid))
        else:raise error('Unknown online order action')
        db.execute('UPDATE online_orders SET revision=revision+1 WHERE visit_id=?',(vid,))
        history(db,vid,action,actor,{'request_key':key})
        result={'ok':True,'visit_id':vid,'message':'Online order updated'}
    db.execute('INSERT INTO online_requests VALUES(?,?,?,?)',(key,actor['id'],signature,json.dumps(result)))
    return result

def audit_online(db):
    problems=[]
    for r in db.execute('SELECT o.*,v.status AS visit_status FROM online_orders o JOIN visits v ON v.id=o.visit_id'):
        actual=db.execute('SELECT COALESCE(SUM(l.qty*l.unit_paise),0) FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=?',(r['visit_id'],)).fetchone()[0]
        if r['stage']!='cancelled' and actual!=r['subtotal']:problems.append(r['visit_id'])
        if (r['finance_state']=='pending') != (r['finance'] is None):problems.append(r['visit_id'])
        if r['stage']=='handed' and r['visit_status']!='closed':problems.append(r['visit_id'])
        if r['finance_state']=='verified':
            try:validate_finance(json.loads(r['finance']),r['subtotal'],r['customer_total'],ValueError)
            except (ValueError,TypeError):problems.append(r['visit_id'])
    return problems
