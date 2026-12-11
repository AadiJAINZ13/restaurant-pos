"""Actual collections by receipt date. Party advances stay outside invoice sales."""
from payments import receipt_methods
from parcels import SalesScope

METHODS = ('Cash', 'UPI', 'Card', 'Bank')

def breakdown(db, start, end):
    sources = {}
    for kind in ('dine_in', 'parcel'):
        amounts = {method: 0 for method in METHODS}
        for row in receipt_methods(SalesScope(db, kind), start, end):
            if row['method'] in amounts:
                amounts[row['method']] += row['net_paise']
        sources[kind] = amounts
    party = dict.fromkeys(METHODS, 0)
    for row in db.execute("""
        SELECT method, SUM(CASE WHEN kind='refund' THEN -amount_paise ELSE amount_paise END) AS net
        FROM bulk_payments WHERE created_at >= ? AND created_at < ? GROUP BY method
    """, (start, end)):
        party[row['method']] = row['net']
    sources['party'] = party
    from datetime import datetime, timedelta
    first=(datetime.fromisoformat(start)+timedelta(hours=5,minutes=30)).date().isoformat()
    last=(datetime.fromisoformat(end)+timedelta(hours=5,minutes=30)).date().isoformat()
    for channel in ('swiggy','zomato'):
        amount=db.execute('SELECT COALESCE(SUM(s.received),0) FROM online_settlements s JOIN online_orders o ON o.visit_id=s.visit_id WHERE o.channel=? AND settled_on>=? AND settled_on<?',(channel,first,last)).fetchone()[0]
        sources[channel]={**dict.fromkeys(METHODS,0),'Bank':amount}
    from thali import collection_methods
    sources['thali']={**dict.fromkeys(METHODS,0),**collection_methods(db,start,end)}
    methods = {method: sum(values[method] for values in sources.values()) for method in METHODS}
    return {'sources': sources, 'methods': methods, 'total_paise': sum(methods.values())}
