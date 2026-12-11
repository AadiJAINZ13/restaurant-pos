"""Physical table turnover, separate from bill closure and customer credit.
All mutations/reconciliation run inside the app's existing writer transaction.
"""
import hashlib,json,re

def init(db):
 db.executescript('''CREATE TABLE IF NOT EXISTS table_service_sessions(visit_id INTEGER PRIMARY KEY REFERENCES visits(id),table_id INTEGER NOT NULL,phase TEXT NOT NULL DEFAULT 'seated' CHECK(phase IN ('seated','cleaning','released')),revision INTEGER NOT NULL DEFAULT 1,departed_at TEXT,departed_by INTEGER,cleaned_at TEXT,cleaned_by INTEGER);
 CREATE UNIQUE INDEX IF NOT EXISTS one_active_table_service ON table_service_sessions(table_id) WHERE phase IN ('seated','cleaning');
 CREATE TABLE IF NOT EXISTS floor_requests(request_key TEXT PRIMARY KEY,signature TEXT NOT NULL,actor_id INTEGER NOT NULL,result TEXT NOT NULL);
 ''')
 reconcile(db)

def pending(db,table):
 return bool(db.execute("SELECT 1 FROM visits v JOIN tickets t ON t.visit_id=v.id JOIN lines l ON l.ticket_id=t.id WHERE v.table_no=? AND v.order_type='dine_in' AND v.status!='cancelled' AND t.status!='cancelled' AND l.qty>0 AND l.service_status IN ('pending','ready') LIMIT 1",(table,)).fetchone())

def reconcile(db):
 # On upgrade register open tables and closed tables with real food outstanding.
 # Do not turn historical, already-finished bills into occupied tables.
 rows=db.execute("SELECT v.id,v.table_no FROM visits v WHERE v.order_type='dine_in' AND (v.status='open' OR (v.status='closed' AND EXISTS(SELECT 1 FROM tickets t JOIN lines l ON l.ticket_id=t.id WHERE t.visit_id=v.id AND t.status!='cancelled' AND l.qty>0 AND l.service_status IN ('pending','ready')))) AND EXISTS(SELECT 1 FROM tickets t JOIN lines l ON l.ticket_id=t.id WHERE t.visit_id=v.id AND l.qty>0) ORDER BY CASE WHEN v.status='open' THEN 0 ELSE 1 END,v.id DESC").fetchall()
 for v in rows:
  db.execute('INSERT OR IGNORE INTO restaurant_tables(id) VALUES(?)',(v['table_no'],))
  if not db.execute('SELECT 1 FROM table_service_sessions WHERE visit_id=?',(v['id'],)).fetchone() and not db.execute("SELECT 1 FROM table_service_sessions WHERE table_id=? AND phase!='released'",(v['table_no'],)).fetchone():
   db.execute('INSERT INTO table_service_sessions(visit_id,table_id) VALUES(?,?)',(v['id'],v['table_no']))

def snapshot(db):
 out=[]
 for t in db.execute('SELECT * FROM restaurant_tables ORDER BY id'):
  s=db.execute("SELECT s.*,v.status AS bill_status,v.guest_count FROM table_service_sessions s JOIN visits v ON v.id=s.visit_id WHERE s.table_id=? AND s.phase!='released'",(t['id'],)).fetchone()
  row={'table_id':t['id'],'visit_id':s['visit_id'] if s else None,'revision':s['revision'] if s else t['revision'],'phase':s['phase'] if s else t['operational_status'],'bill_status':s['bill_status'] if s else None,'guest_count':s['guest_count'] if s else None}
  reason=''
  if s and s['phase']=='seated':
   if s['bill_status']=='open':reason='Finalize the bill or save customer Due before releasing this table.'
   elif pending(db,t['id']):reason='Food is still cooking or waiting to be served.'
   elif db.execute("SELECT 1 FROM order_audit a JOIN visits v ON v.id=a.visit_id WHERE v.table_no=? AND a.kind IN ('line','cancel') AND a.kitchen_ack_at IS NULL",(t['id'],)).fetchone():reason='Kitchen must acknowledge the order change first.'
  if row['phase']=='cleaning' and (db.execute("SELECT 1 FROM visits WHERE table_no=? AND order_type='dine_in' AND status='open'",(t['id'],)).fetchone() or pending(db,t['id'])):reason='Active bill or pending food still belongs to this table.'
  row['departure_blocked']=reason
  row['operational_status']=t['operational_status'];out.append(row)
 return out

def guard(db,table,error):
 row=db.execute("SELECT s.visit_id,v.status FROM table_service_sessions s JOIN visits v ON v.id=s.visit_id WHERE s.table_id=? AND s.phase!='released'",(table,)).fetchone()
 if row:
  phase=db.execute('SELECT phase FROM table_service_sessions WHERE visit_id=?',(row['visit_id'],)).fetchone()[0]
  if phase=='cleaning':raise error('Table needs cleaning. Use Mark clean on Tables before seating new guests.',409)
  if row['status']!='open':raise error('Customer is still seated. Use Customer left, then Mark clean before starting a new table bill.',409)

def mutate(db,data,actor,error):
 if actor['role'] not in ('manager','waiter','cashier'):raise error('Table service access required',403)
 key=data.get('request_key')
 if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9-]{16,64}',key):raise error('A unique request key is required')
 signature=hashlib.sha256(json.dumps(data,sort_keys=True,separators=(',',':')).encode()).hexdigest()
 prior=db.execute('SELECT * FROM floor_requests WHERE request_key=?',(key,)).fetchone()
 if prior:
  if prior['actor_id']!=actor['id'] or prior['signature']!=signature:raise error('This request key was used for a different action',409)
  return json.loads(prior['result'])
 tid=data.get('table_id');revision=data.get('expected_revision');vid=data.get('expected_visit_id')
 if type(tid) is not int or not 1<=tid<=100 or type(revision) is not int or revision<1 or (vid is not None and type(vid) is not int):raise error('Invalid table context')
 current=next((t for t in snapshot(db) if t['table_id']==tid),None)
 if not current or current['revision']!=revision or current['visit_id']!=vid:raise error('Table changed on another device. Refresh before acting.',409)
 if current['operational_status']=='unavailable':raise error('This table is unavailable for maintenance.',409)
 action=data.get('action')
 if action=='depart' and current['phase']=='seated':
  if current['departure_blocked']:raise error(current['departure_blocked'],409)
  db.execute("UPDATE table_service_sessions SET phase='cleaning',revision=revision+1,departed_at=CURRENT_TIMESTAMP,departed_by=? WHERE visit_id=?",(actor['id'],vid))
  db.execute("UPDATE restaurant_tables SET operational_status='cleaning',revision=revision+1 WHERE id=?",(tid,));message='Customer departure recorded. Table needs cleaning.'
 elif action=='clean' and current['phase']=='cleaning':
  if db.execute("SELECT 1 FROM visits WHERE table_no=? AND order_type='dine_in' AND status='open'",(tid,)).fetchone() or pending(db,tid):raise error('Active bill or pending food still belongs to this table.',409)
  if vid is not None:db.execute("UPDATE table_service_sessions SET phase='released',revision=revision+1,cleaned_at=CURRENT_TIMESTAMP,cleaned_by=? WHERE visit_id=?",(actor['id'],vid))
  db.execute("UPDATE restaurant_tables SET operational_status='available',revision=revision+1 WHERE id=?",(tid,));message='Table is clean and available.'
 else:raise error('This action no longer matches the table state. Refresh.',409)
 result={'ok':True,'table_id':tid,'message':message}
 db.execute('INSERT INTO floor_requests VALUES(?,?,?,?)',(key,signature,actor['id'],json.dumps(result)))
 from access import audit
 audit(db,actor,'table_'+action,{'table_id':tid,'visit_id':vid},'table-turnover:'+key)
 return result
