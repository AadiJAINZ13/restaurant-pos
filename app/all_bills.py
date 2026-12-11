"""Read-only, namespaced invoice history. Does not record sales or receipts."""
import base64,json

def history(db,params,error):
    v=lambda k,d='':params.get(k,[d])[0]
    kind=v('order_type','all');q=v('q').strip();raw=v('cursor');lim=v('limit','25')
    if kind not in ('all','dine_in','parcel','thali','thali_voided','swiggy','zomato'):raise error('Invalid order type')
    if len(q)>80 or not lim.isdigit() or not 1<=int(lim)<=100:raise error('Invalid history search or page size')
    cursor=None
    if raw:
        try:
            if len(raw)>300:raise ValueError()
            cursor=json.loads(base64.urlsafe_b64decode(raw.encode()))
            if not isinstance(cursor,list) or len(cursor)!=3 or not isinstance(cursor[0],str) or len(cursor[0])>40 or type(cursor[1]) is not int or cursor[1] not in (0,1,2) or type(cursor[2]) is not int or cursor[2]<1:raise ValueError()
        except Exception:raise error('Invalid history cursor')
    # Union uses saved snapshots; no synthetic dining visit is created for a pass.
    sql="""WITH records AS (
    SELECT v.id,0 AS source,'visit:'||v.id AS record_key,v.order_type,v.table_no,v.closed_at AS issued_at,
    '#'||v.id AS bill_number,p.token AS parcel_token,p.customer_name,p.phone,v.payment,v.total_paise,
    CASE WHEN v.payment IN ('Cash','UPI','Card') AND NOT EXISTS(SELECT 1 FROM bill_accounts a WHERE a.visit_id=v.id) THEN v.total_paise ELSE COALESCE((SELECT SUM(amount_paise) FROM bill_receipts WHERE visit_id=v.id),0) END AS received_paise,'finalized' AS bill_status
    FROM visits v LEFT JOIN parcels p ON p.visit_id=v.id WHERE v.status='closed' AND NOT EXISTS(SELECT 1 FROM online_orders o WHERE o.visit_id=v.id)
    UNION ALL
    SELECT b.id,1,'thali:'||b.id,'thali',NULL,b.issued_at,b.number,json_extract(b.snapshot,'$.token'),json_extract(b.snapshot,'$.customer.name'),json_extract(b.snapshot,'$.customer.phone'),
    (SELECT group_concat(key,' + ') FROM json_each(b.snapshot,'$.methods')),json_extract(b.snapshot,'$.total_paise'),json_extract(b.snapshot,'$.received_paise'),
    CASE WHEN EXISTS(SELECT 1 FROM thali_bill_events e WHERE e.bill_id=b.id) THEN 'voided' ELSE 'paid' END
    FROM thali_bills b JOIN thali_passes p ON p.id=b.pass_id
    WHERE EXISTS(SELECT 1 FROM thali_bill_events e WHERE e.bill_id=b.id) OR (p.voided_at IS NULL AND p.price_paise=(SELECT COALESCE(SUM(amount_paise),0) FROM thali_payments WHERE pass_id=p.id))
    UNION ALL
    SELECT o.visit_id,2,'online:'||o.visit_id,o.channel,NULL,o.created_at,
    'ON-'||o.visit_id,o.external_id,'','', 'Platform collected',o.customer_total,0,
    CASE WHEN o.stage='cancelled' THEN 'cancelled' WHEN o.stage='handed' THEN 'handed over' ELSE 'in progress' END
    FROM online_orders o
    ) SELECT * FROM records WHERE """
    where=[];args=[]
    if kind=='thali_voided':where += ["order_type='thali' AND bill_status='voided'"]
    else:
        where += ["bill_status!='voided'"]
        if kind!='all':where+=['order_type=?'];args+=[kind]
    if q:
        where += ["(lower(bill_number)=lower(?) OR CAST(id AS TEXT)=? OR instr(lower(COALESCE(parcel_token,'')||' '||COALESCE(customer_name,'')||' '||COALESCE(phone,'')),lower(?))>0)"];args += [q,q,q]
    if cursor:where+=['(issued_at,source,id)<(?,?,?)'];args+=cursor
    rows=[dict(r) for r in db.execute(sql+' AND '.join(where)+' ORDER BY issued_at DESC,source DESC,id DESC LIMIT ?',args+[int(lim)+1])]
    more=len(rows)>int(lim);rows=rows[:int(lim)]
    for r in rows:r['balance_paise']=0 if r['source']==2 else max(0,r['total_paise']-r['received_paise'])
    last=rows[-1] if more else None
    nxt=base64.urlsafe_b64encode(json.dumps([last['issued_at'],last['source'],last['id']]).encode()).decode() if last else None
    return {'items':rows,'next_cursor':nxt}

# online-billing-records-v1

def online_record(db,vid,error):
    row=db.execute('SELECT visit_id,channel,external_id,stage,customer_total,subtotal,finance_state,created_at,handed_at,cancelled_at FROM online_orders WHERE visit_id=?',(vid,)).fetchone()
    if row is None:raise error('Platform order not found',404)
    result=dict(row)
    result['lines']=[dict(r) for r in db.execute('SELECT l.name,l.qty,l.unit_paise,l.note FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=? ORDER BY l.id',(vid,))]
    return result
