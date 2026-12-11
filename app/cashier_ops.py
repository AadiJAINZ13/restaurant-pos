"""Read-only operational projection. No amounts, customers, salaries or settlements."""
def snapshot(db):
    tables=[dict(r) for r in db.execute('SELECT id,capacity,operational_status FROM restaurant_tables ORDER BY id')]
    sessions={r['table_id']:dict(r) for r in db.execute("SELECT table_id,phase FROM table_service_sessions WHERE phase IN ('seated','cleaning')")}
    tickets=[dict(r) for r in db.execute("""SELECT t.id,t.visit_id,t.status,t.created_at,v.table_no,v.order_type,
        o.channel,o.external_id FROM tickets t JOIN visits v ON v.id=t.visit_id
        LEFT JOIN online_orders o ON o.visit_id=v.id
        WHERE (t.status IN ('new','preparing','ready') OR (t.status='served' AND v.status='open')) AND v.status!='cancelled' ORDER BY CASE WHEN t.status='served' THEN 1 ELSE 0 END,t.created_at,t.id LIMIT 200""")]
    for t in tickets:
        t['lines']=[dict(r) for r in db.execute('SELECT id,name,qty,service_status,ready_cycle FROM lines WHERE ticket_id=? AND qty>0 ORDER BY id',(t['id'],))]
    active_tables={r['table_no'] for r in db.execute("SELECT table_no FROM visits WHERE status='open' AND order_type='dine_in'")}
    for t in tables:t['phase']=sessions.get(t['id'],{}).get('phase') or ('seated' if t['id'] in active_tables else t['operational_status'])
    online=[dict(r) for r in db.execute("SELECT visit_id,channel,external_id,stage,created_at,due_at FROM online_orders WHERE stage='active' ORDER BY created_at,visit_id LIMIT 200")]
    from service import SERVICE_SESSION
    return {'service_session':SERVICE_SESSION,'tables':tables,'tickets':tickets,'online':online,'limit':200,'read_only':True}
