"""Dining guest arrivals: count each visit once, by arrival day in India time."""
from datetime import date,datetime,time,timedelta,timezone
IST=timezone(timedelta(hours=5,minutes=30))
def report(db,params,error):
    try:
        first=date.fromisoformat(params.get('start',[''])[0]);last=date.fromisoformat(params.get('end',[''])[0])
        if first>last or (last-first).days>366 or first.year<2000:raise ValueError()
    except (ValueError,TypeError,IndexError):raise error('Choose a valid guest-analysis range of up to 367 days.')
    def bound(day):return datetime.combine(day,time(),IST).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    rows={r['day']:dict(r) for r in db.execute("""SELECT date(v.created_at,'+5 hours','+30 minutes') AS day,
      COUNT(*) AS visits,COALESCE(SUM(v.guest_count),0) AS guests,
      SUM(CASE WHEN v.guest_count IS NULL THEN 1 ELSE 0 END) AS missing
      FROM visits v WHERE v.order_type='dine_in' AND v.status IN ('open','closed')
      AND v.created_at>=? AND v.created_at<?
      AND EXISTS(SELECT 1 FROM tickets t JOIN lines l ON l.ticket_id=t.id WHERE t.visit_id=v.id AND l.qty>0)
      GROUP BY day""",(bound(first),bound(last+timedelta(days=1))))}
    days=[rows.get((first+timedelta(days=n)).isoformat(),{'day':(first+timedelta(days=n)).isoformat(),'visits':0,'guests':0,'missing':0}) for n in range((last-first).days+1)]
    total=sum(r['guests'] for r in days);visits=sum(r['visits'] for r in days);missing=sum(r['missing'] for r in days)
    peak=max(days,key=lambda r:r['guests']) if total else None
    return {'start':first.isoformat(),'end':last.isoformat(),'timezone':'Asia/Kolkata','guests':total,'visits':visits,'missing':missing,'average_daily':round(total/len(days),1),'peak':peak,'days':days,'basis':'Recorded guest count per dining visit, by arrival date. Repeat orders on the same bill count once. Parcels, cancelled visits and empty seatings are excluded. These are guest visits, not unique people.'}
