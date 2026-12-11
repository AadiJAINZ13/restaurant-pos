"""Payment transition guard. Called under BEGIN IMMEDIATE before any money writes."""
def require_ready(db,visit,error):
    vid=visit['id']
    if db.execute("SELECT 1 FROM order_audit WHERE visit_id=? AND kind IN ('line','cancel') AND kitchen_ack_at IS NULL",(vid,)).fetchone():raise error('Kitchen must acknowledge the order change before billing.',409)
    lines=list(db.execute("SELECT l.service_status,t.status AS ticket_status FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? AND l.qty>0 AND t.status!='cancelled'",(vid,)))
    if not lines:raise error('Add and serve food before finalizing a bill.',409)
    if visit['order_type']=='parcel':
        if any(l['service_status']=='pending' for l in lines):raise error('Parcel food is still being prepared. Record payment after all food is ready.',409)
    elif any(l['service_status']!='served' for l in lines):
        if any(l['service_status']=='pending' for l in lines):raise error('Billing locked: food is still in the kitchen. Finish preparation and serve every dish first.',409)
        raise error('Billing locked: accept and mark every ready dish served first.',409)
