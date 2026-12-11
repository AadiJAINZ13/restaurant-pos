import uuid as _service_uuid
import time as _service_time
SERVICE_SESSION=_service_uuid.uuid4().hex
SERVICE_GENERATION=int(_service_time.time()*1000)
"""Ready notifications and waiter handover tracking, including dish-level handovers."""
import hashlib
import json
import re
from recipes import line_info


def init_service(db):
    if 'guest_count' not in {r[1] for r in db.execute('PRAGMA table_info(visits)')}:db.execute('ALTER TABLE visits ADD COLUMN guest_count INTEGER CHECK(guest_count IS NULL OR guest_count BETWEEN 1 AND 100)')
    ticket_columns={r[1] for r in db.execute('PRAGMA table_info(tickets)')}
    for name,sql in [('cancelled_at','TEXT'),('ready_at','TEXT'),('served_at','TEXT'),('served_role','TEXT'),('ready_cycle','INTEGER NOT NULL DEFAULT 0')]:
        if name not in ticket_columns:db.execute(f'ALTER TABLE tickets ADD COLUMN {name} {sql}')
    line_columns={r[1] for r in db.execute('PRAGMA table_info(lines)')}
    added_line_status='service_status' not in line_columns
    for name,sql in [('service_status',"TEXT NOT NULL DEFAULT 'pending'"),('ready_at','TEXT'),('served_at','TEXT'),('served_role','TEXT'),('ready_cycle','INTEGER NOT NULL DEFAULT 0')]:
        if name not in line_columns:db.execute(f'ALTER TABLE lines ADD COLUMN {name} {sql}')
    if added_line_status:
        db.execute("UPDATE lines SET service_status='ready',ready_at=(SELECT ready_at FROM tickets WHERE tickets.id=lines.ticket_id),ready_cycle=1 WHERE ticket_id IN (SELECT id FROM tickets WHERE status='ready') AND qty>0")
        db.execute("UPDATE lines SET service_status='served',served_at=(SELECT served_at FROM tickets WHERE tickets.id=lines.ticket_id),served_role=(SELECT served_role FROM tickets WHERE tickets.id=lines.ticket_id),ready_cycle=1 WHERE ticket_id IN (SELECT id FROM tickets WHERE status='served') AND qty>0")
        db.execute("UPDATE lines SET service_status='cancelled' WHERE qty=0 OR ticket_id IN (SELECT id FROM tickets WHERE status='cancelled')")
    db.execute("UPDATE tickets SET cancelled_at=(SELECT MAX(a.created_at) FROM order_audit a WHERE a.visit_id=tickets.visit_id AND (a.ticket_id=tickets.id OR a.ticket_id IS NULL) AND a.kind IN ('line','cancel')) WHERE status='cancelled' AND cancelled_at IS NULL")
    db.executescript('''CREATE TABLE IF NOT EXISTS service_meta (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
    INSERT OR IGNORE INTO service_meta(id,revision) VALUES(1,0);
    CREATE TABLE IF NOT EXISTS service_requests (
        request_key TEXT PRIMARY KEY, signature TEXT NOT NULL, response TEXT NOT NULL
    ); CREATE INDEX IF NOT EXISTS service_status ON tickets(status,served_at);
    CREATE INDEX IF NOT EXISTS line_service_status ON lines(service_status,ready_at);''')
    for table in ('tickets','lines','order_audit'):
        for action in ('INSERT','UPDATE','DELETE'):
            db.execute(f'CREATE TRIGGER IF NOT EXISTS service_{table}_{action.lower()} AFTER {action} ON {table} BEGIN UPDATE service_meta SET revision=revision+1 WHERE id=1; END')
    db.execute('CREATE TRIGGER IF NOT EXISTS service_visit_guests AFTER UPDATE OF guest_count ON visits BEGIN UPDATE service_meta SET revision=revision+1 WHERE id=1; END')
    db.execute('CREATE TRIGGER IF NOT EXISTS service_visit_status AFTER UPDATE OF status ON visits BEGIN UPDATE service_meta SET revision=revision+1 WHERE id=1; END')


def _change_pending(db,visit_id,ticket_id):
    return bool(db.execute("SELECT 1 FROM order_audit WHERE visit_id=? AND (ticket_id=? OR ticket_id IS NULL) AND kind IN ('line','cancel') AND kitchen_ack_at IS NULL",(visit_id,ticket_id)).fetchone())


def _request(db,data,role,error):
    key=data.get('request_key')
    if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9-]{16,64}',key):raise error('Refresh the service screen and try again')
    sig=hashlib.sha256((role+json.dumps(data,sort_keys=True)).encode()).hexdigest()
    prev=db.execute('SELECT * FROM service_requests WHERE request_key=?',(key,)).fetchone()
    if prev:
        if prev['signature']!=sig:raise error('Request key already used',409)
        return key,sig,json.loads(prev['response'])
    return key,sig,None


def _save_request(db,key,sig,result):
    db.execute('INSERT INTO service_requests(request_key,signature,response) VALUES(?,?,?)',(key,sig,json.dumps(result)))
    return result


def _integer(value,label,error,minimum=0):
    if isinstance(value,bool) or not isinstance(value,int) or value<minimum:raise error('Choose a valid '+label)
    return value


def _recompute_ticket(db,ticket_id,role=None):
    ticket=db.execute('SELECT status FROM tickets WHERE id=?',(ticket_id,)).fetchone()
    counts={r['service_status']:r['n'] for r in db.execute('SELECT service_status,COUNT(*) AS n FROM lines WHERE ticket_id=? AND qty>0 GROUP BY service_status',(ticket_id,))}
    if not counts:
        db.execute("UPDATE tickets SET status='cancelled',cancelled_at=COALESCE(cancelled_at,CURRENT_TIMESTAMP) WHERE id=?",(ticket_id,))
        return 'cancelled'
    if counts.get('pending',0):
        status='new' if ticket['status']=='new' else 'preparing'
        db.execute("UPDATE tickets SET status=?,served_at=NULL,served_role=NULL WHERE id=?",(status,ticket_id))
    elif counts.get('ready',0):
        status='ready'
        if ticket['status']!='ready':
            db.execute("UPDATE tickets SET status='ready',ready_at=CURRENT_TIMESTAMP,served_at=NULL,served_role=NULL,ready_cycle=ready_cycle+1 WHERE id=?",(ticket_id,))
        else:db.execute("UPDATE tickets SET served_at=NULL,served_role=NULL WHERE id=?",(ticket_id,))
    else:
        status='served'
        db.execute("UPDATE tickets SET status='served',served_at=CURRENT_TIMESTAMP,served_role=? WHERE id=?",(role or 'staff',ticket_id))
    return status


def service_state(db):
    db.execute('BEGIN')
    try:
        revision=db.execute('SELECT revision FROM service_meta WHERE id=1').fetchone()[0]
        rows=db.execute("""SELECT t.*,v.table_no,v.guest_count,v.order_type,p.token AS parcel_token,p.stage AS parcel_stage,p.notes AS packing_notes,p.pickup_at,v.status AS bill_status FROM tickets t
            JOIN visits v ON v.id=t.visit_id LEFT JOIN parcels p ON p.visit_id=v.id WHERE v.status IN ('open','closed')
            AND t.status IN ('new','preparing','ready') ORDER BY t.id""").fetchall()
        served=db.execute("""SELECT t.*,v.table_no,v.guest_count,v.order_type,p.token AS parcel_token,p.stage AS parcel_stage,p.notes AS packing_notes,p.pickup_at,v.status AS bill_status FROM tickets t
            JOIN visits v ON v.id=t.visit_id LEFT JOIN parcels p ON p.visit_id=v.id WHERE t.status='served'
            AND t.served_at>=datetime('now','-24 hours') ORDER BY t.served_at DESC,t.id DESC LIMIT 100""").fetchall()
        cancelled=db.execute("""SELECT t.*,v.table_no,v.guest_count,v.order_type,p.token AS parcel_token,p.stage AS parcel_stage,p.notes AS packing_notes,p.pickup_at,v.status AS bill_status FROM tickets t JOIN visits v ON v.id=t.visit_id LEFT JOIN parcels p ON p.visit_id=v.id
            WHERE t.status='cancelled' AND t.cancelled_at>=datetime('now','-24 hours') ORDER BY t.cancelled_at DESC,t.id DESC LIMIT 100""").fetchall()
        tickets=[];ready_count=0
        for row in list(rows)+list(served)+list(cancelled):
            t=dict(row);lines=[]
            online=db.execute('SELECT channel,external_id,notes,due_at,rider_arrived_at FROM online_orders WHERE visit_id=?',(t['visit_id'],)).fetchone()
            if online:t.update(online_channel=online['channel'],online_id=online['external_id'],online_notes=online['notes'],online_due_at=online['due_at'],online_rider_arrived=online['rider_arrived_at'])
            for line in db.execute('SELECT id,name,qty,note,service_status,ready_at,served_at,served_role,ready_cycle FROM lines WHERE ticket_id=? ORDER BY id',(t['id'],)):
                if line['qty']<=0:continue
                item=dict(line);item.update(line_info(db,line));lines.append(item)
            t['lines']=lines
            t['ready_item_count']=sum(l['service_status']=='ready' for l in lines)
            t['pending_item_count']=sum(l['service_status']=='pending' for l in lines)
            t['served_item_count']=sum(l['service_status']=='served' for l in lines)
            t['has_ready_items']=t['ready_item_count']>0
            ready_count+=t['ready_item_count']
            t['change_pending']=_change_pending(db,t['visit_id'],t['id'])
            tickets.append(t)
        from order_control import changes
        return {'service_session':SERVICE_SESSION,'server_generation':SERVICE_GENERATION,'kitchen_changes':changes(db),'revision':revision,'tickets':tickets,'ready_count':ready_count,'served_window':'Last 24 hours · latest 100 tickets'}
    finally:db.rollback()


def mark_line_ready(db,data,role,error):
    if role not in ('kitchen','manager'):raise error('Only kitchen or manager can mark a dish ready',403)
    key,sig,prior=_request(db,data,role,error)
    if prior is not None:return prior
    line_id=_integer(data.get('line_id'),'dish',error,1)
    row=db.execute("""SELECT l.*,t.visit_id,t.status AS ticket_status,v.status AS bill_status
        FROM lines l JOIN tickets t ON t.id=l.ticket_id JOIN visits v ON v.id=t.visit_id LEFT JOIN parcels p ON p.visit_id=v.id WHERE l.id=?""",(line_id,)).fetchone()
    if not row or row['qty']<=0 or row['bill_status'] not in ('open','closed'):raise error('Dish is no longer active. Refresh the kitchen',409)
    if row['ticket_status']=='new':raise error('Start preparing this ticket before marking a dish ready',409)
    if row['ticket_status'] not in ('preparing','ready') or row['service_status']!='pending':raise error('Dish status changed. Refresh the kitchen',409)
    if _change_pending(db,row['visit_id'],row['ticket_id']):raise error('Acknowledge the order change before marking food ready',409)
    db.execute("UPDATE lines SET service_status='ready',ready_at=CURRENT_TIMESTAMP,served_at=NULL,served_role=NULL,ready_cycle=ready_cycle+1 WHERE id=?",(line_id,))
    status=_recompute_ticket(db,row['ticket_id'])
    result={'ok':True,'line_id':line_id,'ticket_id':row['ticket_id'],'status':status,'message':row['name']+' is ready; waiter notified'}
    return _save_request(db,key,sig,result)


def mark_line_served(db,data,role,error):
    if role not in ('waiter','manager'):raise error('Only waiter or manager can accept ready food',403)
    key,sig,prior=_request(db,data,role,error)
    if prior is not None:return prior
    line_id=_integer(data.get('line_id'),'ready dish',error,1);cycle=_integer(data.get('ready_cycle'),'ready dish cycle',error)
    row=db.execute("""SELECT l.*,t.visit_id,t.status AS ticket_status,v.status AS bill_status
        FROM lines l JOIN tickets t ON t.id=l.ticket_id JOIN visits v ON v.id=t.visit_id LEFT JOIN parcels p ON p.visit_id=v.id WHERE l.id=?""",(line_id,)).fetchone()
    from online_orders import guard
    if row:guard(db,row['visit_id'],error)
    if row and db.execute("SELECT 1 FROM parcels WHERE visit_id=?",(row['visit_id'],)).fetchone():raise error('Once parcel food is ready, record payment in Billing.',409)
    if not row or row['qty']<=0 or row['bill_status'] not in ('open','closed') or row['service_status']!='ready' or row['ready_cycle']!=cycle:
        raise error('Dish changed or was already accepted. Refresh the ready list',409)
    if _change_pending(db,row['visit_id'],row['ticket_id']):raise error('Kitchen must review the order change before handover',409)
    db.execute("UPDATE lines SET service_status='served',served_at=CURRENT_TIMESTAMP,served_role=? WHERE id=?",(role,line_id))
    status=_recompute_ticket(db,row['ticket_id'],role)
    result={'ok':True,'line_id':line_id,'ticket_id':row['ticket_id'],'status':status,'message':row['name']+' marked served'}
    return _save_request(db,key,sig,result)


def mark_served(db,data,role,error):
    """Backward-compatible whole-ticket handover for tickets whose dishes are all ready."""
    if role not in ('waiter','manager'):raise error('Only waiter or manager can mark food served',403)
    key,sig,prior=_request(db,data,role,error)
    if prior is not None:return prior
    tid=_integer(data.get('ticket_id'),'ready ticket',error,1);cycle=_integer(data.get('ready_cycle'),'ready ticket cycle',error)
    row=db.execute("SELECT t.*,v.status AS bill_status FROM tickets t JOIN visits v ON v.id=t.visit_id LEFT JOIN parcels p ON p.visit_id=v.id WHERE t.id=?",(tid,)).fetchone()
    from online_orders import guard
    if row:guard(db,row['visit_id'],error)
    if row and db.execute("SELECT 1 FROM parcels WHERE visit_id=?",(row['visit_id'],)).fetchone():raise error('Once parcel food is ready, record payment in Billing.',409)
    if not row or row['status']!='ready' or row['ready_cycle']!=cycle or row['bill_status'] not in ('open','closed'):
        raise error('Ticket changed or was already served. Refresh the ready list',409)
    if _change_pending(db,row['visit_id'],tid):raise error('Kitchen must review the order change before handover',409)
    # A ready ticket is the legacy whole-ticket signal. Treat any pre-upgrade
    # pending line on that ticket as ready and hand it over with the ticket.
    db.execute("UPDATE lines SET service_status='served',ready_at=COALESCE(ready_at,CURRENT_TIMESTAMP),served_at=CURRENT_TIMESTAMP,served_role=?,ready_cycle=CASE WHEN ready_cycle<1 THEN 1 ELSE ready_cycle END WHERE ticket_id=? AND qty>0 AND service_status IN ('pending','ready')",(role,tid))
    db.execute("UPDATE tickets SET status='served',served_at=CURRENT_TIMESTAMP,served_role=? WHERE id=?",(role,tid))
    result={'ok':True,'ticket_id':tid,'message':'All ready food marked served'}
    return _save_request(db,key,sig,result)
