"""Read-only shared invoice history and outlet overview; never mix sales with receipts."""
from datetime import datetime,timedelta,timezone
from billing import quote
from outlet_collections import breakdown
IST=timezone(timedelta(hours=5,minutes=30))

def history(db,params,error):
    def value(key,default=''):
        v=params.get(key,[default]);return v[0] if isinstance(v,list) else v
    kind=value('order_type','all');query=value('q').strip();raw=value('before_id');limit_raw=value('limit','25')
    if kind not in ('all','dine_in','parcel'):raise error('Invalid order type')
    if len(query)>80:raise error('Search must be 80 characters or fewer')
    if raw and (not raw.isdigit() or not 1<=int(raw)<=1000000000):raise error('Invalid invoice cursor')
    if not limit_raw.isdigit() or not 1<=int(limit_raw)<=100:raise error('Invalid history page size')
    limit=int(limit_raw);where=["v.status='closed'", "v.id NOT IN (SELECT visit_id FROM online_orders)"];args=[]
    if kind!='all':where.append('v.order_type=?');args.append(kind)
    if raw:where.append('v.id<?');args.append(int(raw))
    if query:
        escaped=query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
        where.append("(CAST(v.id AS TEXT)=? OR p.token LIKE ? ESCAPE '\\' OR p.customer_name LIKE ? ESCAPE '\\' OR p.phone LIKE ? ESCAPE '\\')")
        args.extend([query]+['%'+escaped+'%']*3)
    rows=[dict(r) for r in db.execute("SELECT v.id,v.table_no,v.order_type,v.closed_at,v.payment,v.total_paise,p.token AS parcel_token,p.customer_name,CASE WHEN v.payment IN ('Cash','UPI','Card') AND NOT EXISTS(SELECT 1 FROM bill_accounts a WHERE a.visit_id=v.id) THEN v.total_paise ELSE COALESCE((SELECT SUM(amount_paise) FROM bill_receipts WHERE visit_id=v.id),0) END AS received_paise FROM visits v LEFT JOIN parcels p ON p.visit_id=v.id WHERE "+' AND '.join(where)+' ORDER BY v.id DESC LIMIT ?',args+[limit+1])]
    more=len(rows)>limit;rows=rows[:limit]
    for row in rows:row['balance_paise']=max(0,row['total_paise']-row['received_paise'])
    return {'items':rows,'next_before_id':rows[-1]['id'] if more and rows else None}

def overview(db,visits,now=None):
    today=(now or datetime.now(timezone.utc)).astimezone(IST).date()
    start=datetime.combine(today,datetime.min.time(),IST).astimezone(timezone.utc)
    end=start+timedelta(days=1);bounds=(start.strftime('%Y-%m-%d %H:%M:%S'),end.strftime('%Y-%m-%d %H:%M:%S'))
    sale=db.execute("SELECT COUNT(*) AS bills,COALESCE(SUM(total_paise),0) AS gross,COALESCE(SUM(CASE WHEN order_type='parcel' THEN 1 ELSE 0 END),0) AS parcel_bills FROM visits WHERE id NOT IN (SELECT visit_id FROM online_orders) AND status='closed' AND closed_at>=? AND closed_at<?",bounds).fetchone()
    refund=db.execute('SELECT COALESCE(SUM(amount_paise),0) FROM bill_refunds WHERE created_at>=? AND created_at<?',bounds).fetchone()[0]
    collections=breakdown(db,*bounds)
    methods=collections["methods"]
    open_parcel_value=0;unpaid=0
    for row in db.execute("SELECT * FROM visits WHERE id NOT IN (SELECT visit_id FROM online_orders) AND status='open' AND order_type='parcel'"):
        open_parcel_value+=quote(db,row)['total_paise'];unpaid+=1
    active=db.execute("SELECT COUNT(*) FROM parcels WHERE stage NOT IN ('handed_over','cancelled')").fetchone()[0]
    return {'day':today.isoformat(),'timezone':'Asia/Kolkata','today_bills':sale['bills'],'today_parcel_bills':sale['parcel_bills'],'today_net_sales_paise':sale['gross']-refund,'today_received_paise':sum(methods.values()),'methods':methods,'collections':collections,'active_parcels':active,'unpaid_parcels':unpaid,'open_bill_paise':open_parcel_value+sum(v['total_paise'] for v in visits)}
