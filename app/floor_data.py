"""Basic table configuration and one-time retirement of the old booking ledger."""
def init_floor(db):
    db.execute("CREATE TABLE IF NOT EXISTS restaurant_tables(id INTEGER PRIMARY KEY CHECK(id BETWEEN 1 AND 100),capacity INTEGER NOT NULL DEFAULT 4 CHECK(capacity BETWEEN 1 AND 100),operational_status TEXT NOT NULL DEFAULT 'available' CHECK(operational_status IN ('available','cleaning','unavailable')),expected_free_at TEXT,revision INTEGER NOT NULL DEFAULT 1)")
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'reservations' not in tables:return
    # Empty seating shells are not food orders. Release only those with no money,
    # invoice or positive item; retain all actual dining orders and paid history.
    if 'reservation_id' in {r[1] for r in db.execute('PRAGMA table_info(visits)')}:
        empty=[r[0] for r in db.execute("SELECT v.id FROM visits v WHERE v.status='open' AND v.reservation_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=v.id AND l.qty>0) AND NOT EXISTS(SELECT 1 FROM invoices WHERE visit_id=v.id) AND NOT EXISTS(SELECT 1 FROM bill_receipts WHERE visit_id=v.id) AND NOT EXISTS(SELECT 1 FROM bill_accounts WHERE visit_id=v.id)")]
        from access import audit
        for vid in empty:
            db.execute("UPDATE visits SET status='cancelled',total_paise=0,closed_at=CURRENT_TIMESTAMP,revision=revision+1 WHERE id=?",(vid,))
            db.execute("UPDATE tickets SET status='cancelled',cancelled_at=CURRENT_TIMESTAMP WHERE visit_id=?",(vid,))
            audit(db,{'id':None,'name':'System update','role':'system'},'empty_booking_seating_released',{'visit_id':vid},'retired-empty-seating:'+str(vid))
    for name in ('reservation_history','reservation_requests','reservation_settings','reservations'):
        if name in tables:
            archive='archived_'+name
            if archive in tables:raise RuntimeError('Both old and archived booking ledgers exist. No automatic overwrite.')
            db.execute('ALTER TABLE '+name+' RENAME TO '+archive)
    # Booking overlap rules are no longer part of table ordering.
    db.execute('DROP TRIGGER IF EXISTS reservation_overlap_insert')
    db.execute('DROP TRIGGER IF EXISTS reservation_overlap_update')

def tables(db):
    return [dict(r) for r in db.execute('SELECT id,capacity,operational_status FROM restaurant_tables ORDER BY id')]

def guard_table(db,table,error):
    row=db.execute('SELECT operational_status FROM restaurant_tables WHERE id=?',(table,)).fetchone()
    if row and row['operational_status']!='available':raise error('Table '+str(table)+' is '+row['operational_status'],409)
