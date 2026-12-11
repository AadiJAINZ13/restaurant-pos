"""Read-only online order value and payout analysis; never creates cash receipts."""
import json
from datetime import datetime,timedelta,timezone
IST=timezone(timedelta(hours=5,minutes=30))

def snapshot(db,first,last):
    def bound(day):return datetime.combine(day,datetime.min.time(),IST).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    begin,end=bound(first),bound(last+timedelta(days=1))
    orders=[dict(r) for r in db.execute('SELECT visit_id,channel,stage,customer_total,subtotal,finance,created_at FROM online_orders WHERE created_at>=? AND created_at<?',(begin,end))]
    allocated={r['visit_id']:r['amount'] for r in db.execute('SELECT s.visit_id,SUM(s.received+s.deductions) AS amount FROM online_settlements s JOIN online_orders o ON o.visit_id=s.visit_id WHERE o.created_at>=? AND o.created_at<? GROUP BY s.visit_id',(begin,end))}
    receipts={r['channel']:dict(r) for r in db.execute('SELECT o.channel,SUM(s.received) AS received,SUM(s.deductions) AS deductions FROM online_settlements s JOIN online_orders o ON o.visit_id=s.visit_id WHERE s.settled_on>=? AND s.settled_on<=? GROUP BY o.channel',(str(first),str(last)))}
    days={str(first+timedelta(days=i)):{'day':str(first+timedelta(days=i)),'swiggy':0,'zomato':0,'orders':0} for i in range((last-first).days+1)}
    channels=[]
    for channel in ('swiggy','zomato'):
        rows=[o for o in orders if o['channel']==channel];live=[o for o in rows if o['stage']!='cancelled'];verified=[(o,json.loads(o['finance'])) for o in live if o['finance'] is not None]
        for o in live:
            day=datetime.fromisoformat(o['created_at']).replace(tzinfo=timezone.utc).astimezone(IST).date().isoformat()
            days[day][channel]+=o['customer_total'];days[day]['orders']+=1
        channels.append({'channel':channel,'orders':len(live),'active':sum(o['stage']=='active' for o in live),'handed':sum(o['stage']=='handed' for o in live),
            'order_value_paise':sum(o['customer_total'] for o in live),'handed_value_paise':sum(o['customer_total'] for o in live if o['stage']=='handed'),
            'cancelled':len(rows)-len(live),'cancelled_value_paise':sum(o['customer_total'] for o in rows if o['stage']=='cancelled'),
            'verified':len(verified),'unverified':len(live)-len(verified),
            'merchant_paise':sum(f['merchant_amount'] for o,f in verified),
            'outstanding_paise':sum(f['merchant_amount']-allocated.get(o['visit_id'],0) for o,f in verified),
            'received_paise':receipts.get(channel,{}).get('received',0),'deductions_paise':receipts.get(channel,{}).get('deductions',0)})
    top=[dict(r) for r in db.execute("""SELECT o.channel,l.item_id,l.name,SUM(l.qty) AS quantity,SUM(l.qty*l.unit_paise) AS item_value_paise FROM online_orders o JOIN tickets t ON t.visit_id=o.visit_id JOIN lines l ON l.ticket_id=t.id WHERE o.stage!='cancelled' AND l.qty>0 AND o.created_at>=? AND o.created_at<? GROUP BY o.channel,l.item_id,l.name ORDER BY quantity DESC,item_value_paise DESC,o.channel,l.item_id LIMIT 10""",(begin,end))]
    return {'start':str(first),'end':str(last),'channels':channels,'days':list(days.values()),'top_items':top,'order_value_paise':sum(c['order_value_paise'] for c in channels)}
