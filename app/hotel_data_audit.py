"""Read-only consistency audit. No application import, migrations, repairs or credentials."""
import argparse
import calendar
from contextlib import closing
from datetime import datetime, timezone, timedelta
import html
import json
from pathlib import Path
import sqlite3
import sys

IST=timezone(timedelta(hours=5,minutes=30))
METHODS=('Cash','UPI','Card','Bank')
UNITS={'present':2,'half_day':1,'paid_leave':2,'weekly_off':2,'absent':0}


def connect_readonly(path):
    path=Path(path).resolve()
    if not path.is_file():raise FileNotFoundError('Existing hotel.db not found: '+str(path))
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=10)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    return db


def audit_database(path):
    report={'audit_version':'1.0','time_ist':datetime.now(IST).isoformat(timespec='seconds'),'database':Path(path).name,
            'status':'ERROR','sections':[],'issues':[],'scope':'Database consistency only; not proof of physical stock, cash receipt or bank settlement.'}
    def issue(section,code,record,expected,actual):
        report['issues'].append({'section':section,'code':code,'record':str(record),'expected':expected,'actual':actual})
    def check(section,code,record,expected,actual):
        if expected!=actual:issue(section,code,record,expected,actual)
    try:
      with closing(connect_readonly(path)) as db:
        db.execute('BEGIN')
        integrity=[r[0] for r in db.execute('PRAGMA quick_check')]
        if integrity!=['ok']:
            issue('Storage','SQLITE_INTEGRITY','database','ok',integrity)
            return report
        fk=list(db.execute('PRAGMA foreign_key_check'))
        for row in fk:issue('Storage','FOREIGN_KEY',f'{row[0]} row {row[1]}','valid reference',row[2])
        report['sections'].append({'name':'Storage','status':'MISMATCH' if fk else 'OK','checked':1})
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        def section(name,required,fn):
            missing=set(required)-tables
            if missing:
                report['sections'].append({'name':name,'status':'SKIPPED','checked':0,'reason':'Missing tables: '+', '.join(sorted(missing))});return
            before=len(report['issues'])
            try:
                count=fn(db,name)
                report['sections'].append({'name':name,'status':'MISMATCH' if len(report['issues'])>before else 'OK','checked':count})
            except (sqlite3.Error,TypeError,ValueError,KeyError,OverflowError) as error:
                report['sections'].append({'name':name,'status':'ERROR','checked':0,'reason':str(error)})
        def bills(db,s):
            from online_orders import audit_online
            online_ids={r[0] for r in db.execute('SELECT visit_id FROM online_orders')}
            online_invalid=set(audit_online(db))
            rows=list(db.execute('''SELECT v.*,COALESCE(SUM(l.qty*l.unit_paise),0) AS line_total,
                COUNT(l.id) AS line_count FROM visits v LEFT JOIN tickets t ON t.visit_id=v.id
                LEFT JOIN lines l ON l.ticket_id=t.id GROUP BY v.id'''))
            for r in rows:
                if r['id'] in online_ids:
                    from online_orders import audit_online
                    if r['id'] in online_invalid:issue(s,'ONLINE_ORDER_INVALID',r['id'],'consistent online order','invalid')
                    continue
                key='Bill #'+str(r['id'])
                if r['status'] not in ('open','closed','cancelled'):issue(s,'BILL_STATUS',key,'open/closed/cancelled',r['status'])
                if r['status']=='closed':
                    if not r['line_count'] or r['line_total']<=0:issue(s,'EMPTY_PAID_BILL',key,'positive original bill value',r['line_total'])
                    has_invoices=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoices'").fetchone()
                    inv=db.execute('SELECT snapshot FROM invoices WHERE visit_id=?',(r['id'],)).fetchone() if has_invoices else None
                    if inv:
                        saved=json.loads(inv[0]);check(s,'BILL_SUBTOTAL_MISMATCH',key,r['line_total']+saved.get('packing_paise',0),saved['subtotal_paise'])
                        check(s,'BILL_TOTAL_MISMATCH',key,saved['total_paise'],r['total_paise'])
                        check(s,'BILL_TAX_COMPONENTS',key,saved['total_paise'],saved['taxable_paise']+saved['cgst_paise']+saved['sgst_paise'])
                    else:check(s,'BILL_TOTAL_MISMATCH',key,r['line_total'],r['total_paise'])
                    if r['closed_at'] is None or r['payment'] not in ('Cash','UPI','Card','Split','Due'):issue(s,'BILL_PAYMENT_METADATA',key,'close time + payment method','missing/invalid')
                if r['status']=='cancelled':
                    check(s,'CANCELLED_BILL_TOTAL',key,0,r['total_paise']);check(s,'CANCELLED_BILL_LINES',key,0,r['line_total'])
                if r['status']=='open' and (not r['line_count'] or r['line_total']<=0):
                    issue(s,'EMPTY_OPEN_BILL',key,'positive active item value',r['line_total'])
            for r in db.execute('SELECT id,qty,unit_paise FROM lines WHERE qty<0 OR unit_paise<0'):issue(s,'INVALID_BILL_LINE',r['id'],'nonnegative quantity/price',dict(r))
            for r in db.execute("SELECT t.id,SUM(l.qty) AS qty FROM tickets t JOIN lines l ON l.ticket_id=t.id WHERE t.status='cancelled' GROUP BY t.id HAVING SUM(l.qty)!=0"):issue(s,'CANCELLED_TICKET_QUANTITY',r['id'],0,r['qty'])
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bill_accounts'").fetchone():
                for a in db.execute("SELECT a.*,v.status,v.total_paise,(SELECT COALESCE(SUM(amount_paise),0) FROM bill_receipts r WHERE r.visit_id=a.visit_id) AS received FROM bill_accounts a JOIN visits v ON v.id=a.visit_id"):
                    if a['status']!='closed' or not 0<=a['received']<=a['total_paise']:issue(s,'PAYMENT_LEDGER_BALANCE',a['visit_id'],'closed invoice, received within total',dict(a))
                    if a['received']<a['total_paise'] and (not a['customer_name'] or not a['phone']):issue(s,'DUE_CUSTOMER_MISSING',a['visit_id'],'customer name and phone','missing')
            return len(rows)
        def refunds(db,s):
            count=0
            for r in db.execute('SELECT * FROM bill_refunds'):
                count+=1
                if r['amount_paise']<=0 or r['method'] not in METHODS:issue(s,'INVALID_REFUND',r['id'],'positive amount + valid method','invalid')
            for r in db.execute('''SELECT v.id,v.status,v.total_paise,SUM(r.amount_paise) AS refunded FROM visits v
                JOIN bill_refunds r ON r.visit_id=v.id GROUP BY v.id'''):
                if r['status']!='closed':issue(s,'REFUND_UNPAID_BILL',r['id'],'closed',r['status'])
                if r['refunded']>(r['total_paise'] or 0):issue(s,'REFUND_OVERPAID',r['id'],'at most '+str(r['total_paise'])+' paise',r['refunded'])
            return count
        def stock(db,s):
            ingredients=list(db.execute('SELECT id,on_hand_base FROM inventory_ingredients'))
            for r in ingredients:
                running=0
                for m in db.execute('SELECT id,delta_base,balance_after FROM inventory_moves WHERE ingredient_id=? ORDER BY id',(r['id'],)):
                    running+=m['delta_base'];check(s,'STOCK_LEDGER_CHAIN','Movement #'+str(m['id']),running,m['balance_after'])
                    if running<0:issue(s,'NEGATIVE_STOCK_HISTORY',m['id'],'nonnegative balance',running)
                check(s,'STOCK_BALANCE_MISMATCH','Ingredient #'+str(r['id']),running,r['on_hand_base'])
            for r in db.execute('SELECT r.id,r.total_paise,r.status,COALESCE(SUM(l.total_paise),0) AS lines FROM inventory_receipts r LEFT JOIN inventory_receipt_lines l ON l.receipt_id=r.id GROUP BY r.id'):
                check(s,'PURCHASE_TOTAL_MISMATCH','Receipt #'+str(r['id']),r['lines'],r['total_paise'])
                if r['status'] not in ('posted','cancelled'):issue(s,'PURCHASE_STATUS',r['id'],'posted/cancelled',r['status']);continue
                for l in db.execute('SELECT ingredient_id,SUM(qty_base) AS qty FROM inventory_receipt_lines WHERE receipt_id=? GROUP BY ingredient_id',(r['id'],)):
                    moves={x['kind']:x['qty'] for x in db.execute("SELECT kind,SUM(delta_base) AS qty FROM inventory_moves WHERE receipt_id=? AND ingredient_id=? AND kind IN ('purchase','purchase_cancel') GROUP BY kind",(r['id'],l['ingredient_id']))}
                    key=f"Receipt #{r['id']} ingredient #{l['ingredient_id']}"
                    check(s,'PURCHASE_STOCK_MISMATCH',key,l['qty'],moves.get('purchase',0))
                    check(s,'PURCHASE_REVERSAL_MISMATCH',key,-l['qty'] if r['status']=='cancelled' else 0,moves.get('purchase_cancel',0))
            return len(ingredients)
        def salaries(db,s):
            rows=list(db.execute('SELECT * FROM salaries WHERE paid_at IS NOT NULL'))
            for r in rows:
                key=f"Employee #{r['employee_id']} / {r['month']}"
                try:
                    p=json.loads(r['snapshot'])
                    if not isinstance(p,dict):raise ValueError('Snapshot must be an object')
                    y,m=map(int,r['month'].split('-'));days=calendar.monthrange(y,m)[1]
                    required=('employee_id','base_paise','bonus_paise','deduction_paise','earned_paise','net_paise','paid_day_units','month_days','eligible_days','marked_days','unmarked_days')
                    if any(type(p.get(k)) is not int or p[k]<0 for k in required):raise ValueError('Invalid snapshot fields')
                    counts=p.get('counts')
                    if not isinstance(counts,dict) or set(counts)!=set(UNITS) or any(type(v) is not int or v<0 for v in counts.values()):raise ValueError('Invalid attendance counts')
                except (ValueError,TypeError,KeyError):issue(s,'SALARY_SNAPSHOT_INVALID',key,'valid paid snapshot','missing/malformed');continue
                for field in ('employee_id','month','base_paise','bonus_paise','deduction_paise','paid_at','payment'):
                    check(s,'SALARY_SNAPSHOT_FIELD',key+' '+field,r[field],p.get(field))
                check(s,'SALARY_MONTH_DAYS',key,days,p['month_days'])
                earned=(p['base_paise']*p['paid_day_units']+days)//(days*2)
                check(s,'SALARY_EARNINGS_MISMATCH',key,earned,p['earned_paise'])
                check(s,'SALARY_SNAPSHOT_TOTAL_MISMATCH',key,max(0,earned+p['bonus_paise']-p['deduction_paise']),p['net_paise'])
                check(s,'SALARY_MARKED_DAYS',key,sum(counts.values()),p['marked_days'])
                check(s,'SALARY_DAY_UNITS',key,sum(counts[k]*UNITS[k] for k in UNITS),p['paid_day_units'])
                if p['eligible_days']<=0 or p['eligible_days']>days or p['marked_days']!=p['eligible_days'] or p['unmarked_days']!=0:issue(s,'SALARY_INCOMPLETE_ATTENDANCE',key,'all eligible days marked',p['marked_days'])
                actual={k:0 for k in UNITS}
                for mark in db.execute('SELECT status FROM attendance WHERE employee_id=? AND substr(day,1,7)=?',(r['employee_id'],r['month'])):
                    if mark['status'] not in actual:issue(s,'ATTENDANCE_STATUS',key,'known status',mark['status'])
                    else:actual[mark['status']]+=1
                check(s,'PAID_ATTENDANCE_CHANGED',key,counts,actual)
                if r['payment'] not in ('Cash','UPI','Bank'):issue(s,'SALARY_PAYMENT_METHOD',key,'Cash/UPI/Bank',r['payment'])
            return len(rows)
        def parties(db,s):
            rows=list(db.execute('SELECT * FROM bulk_orders'))
            for r in rows:
                key='Party #'+str(r['id']);total=db.execute('SELECT COALESCE(SUM(qty*unit_paise),0) FROM bulk_lines WHERE order_id=?',(r['id'],)).fetchone()[0]
                check(s,'BULK_TOTAL_MISMATCH',key,total,r['total_paise']);net=0
                for p in db.execute('SELECT * FROM bulk_payments WHERE order_id=? ORDER BY id',(r['id'],)):
                    if p['kind'] not in ('payment','refund') or p['amount_paise']<=0 or p['method'] not in METHODS:issue(s,'BULK_PAYMENT_INVALID',p['id'],'positive payment/refund + valid method','invalid');continue
                    net+=p['amount_paise'] if p['kind']=='payment' else -p['amount_paise']
                    if net<0:issue(s,'BULK_REFUND_EXCEEDS_RECEIVED',p['id'],'nonnegative received balance',net)
                if net<0 or net>r['total_paise']:issue(s,'BULK_RECEIVED_RANGE',key,'0 to '+str(r['total_paise']),net)
                if r['status']=='cancelled':check(s,'BULK_CANCELLED_DEPOSIT',key,0,net)
                elif r['status']=='completed':check(s,'BULK_COMPLETION_UNPAID',key,r['total_paise'],net)
                elif r['status'] not in ('draft','confirmed','preparing','ready'):issue(s,'BULK_STATUS',key,'known status',r['status'])
                try:
                    if datetime.fromisoformat(r['prep_at'])>datetime.fromisoformat(r['due_at']):issue(s,'BULK_DEADLINE_ORDER',key,'prep before fulfillment','reversed')
                except (TypeError,ValueError):issue(s,'BULK_DEADLINE_INVALID',key,'valid deadlines','invalid')
            for line in db.execute('SELECT id,qty,unit_paise FROM bulk_lines WHERE qty<=0 OR unit_paise<=0'):issue(s,'BULK_LINE_INVALID',line['id'],'positive quantity and price',dict(line))
            return len(rows)
        def thali_passes(db,s):
            from thali import audit_problems
            for pid,detail in audit_problems(db):issue(s,'THALI_LEDGER_INVALID',pid,'consistent allowance and receipts',detail)
            return db.execute('SELECT COUNT(*) FROM thali_passes').fetchone()[0]
        section('Thali passes',('thali_passes','thali_attendance','thali_payments'),thali_passes)
        section('Bills',('visits','tickets','lines'),bills)
        section('Refunds',('visits','bill_refunds'),refunds)
        section('Stock',('inventory_ingredients','inventory_moves','inventory_receipts','inventory_receipt_lines'),stock)
        section('Salary',('salaries','attendance'),salaries)
        section('Bulk orders',('bulk_orders','bulk_lines','bulk_payments'),parties)

        db.rollback()
        if any(s['status']=='ERROR' for s in report['sections']):report['status']='ERROR'
        elif report['issues']:report['status']='MISMATCH'
        elif any(s['status']=='SKIPPED' for s in report['sections']):report['status']='INCOMPLETE'
        else:report['status']='OK'
    except (sqlite3.Error,OSError) as error:report['error']=str(error)
    return report


def render_html(report):
    esc=lambda x:html.escape(str(x),quote=True)
    sections=''.join('<tr><td>'+esc(s['name'])+'</td><td>'+esc(s['status'])+'</td><td>'+esc(s['checked'])+'</td><td>'+esc(s.get('reason',''))+'</td></tr>' for s in report['sections'])
    issues=''.join('<tr>'+''.join('<td>'+esc(i[k])+'</td>' for k in ('section','code','record','expected','actual'))+'</tr>' for i in report['issues'])
    return '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Hotel data audit</title><style>body{font:15px system-ui;margin:0;background:#f6f7f2;color:#20362b}main{max-width:1200px;margin:40px auto;padding:24px}section{background:white;border:1px solid #dee4d9;border-radius:16px;padding:24px;margin:20px 0;overflow:auto}h1{font-size:32px}.status{font-size:24px;font-weight:700;color:''' + ('#285c40' if report['status']=='OK' else '#a03e25') + '''}table{width:100%;border-collapse:collapse;text-align:left}th,td{border-bottom:1px solid #e8ebe4;padding:12px;vertical-align:top;font-size:13px}p{line-height:1.7}small{color:#69786b}</style><main><small>3 MOM'S KITCHEN · READ-ONLY AUDIT</small><h1>Existing records, checked.</h1><p>'''+esc(report['time_ist'])+'</p><section><div class="status">'+esc(report['status'])+'</div><p>'+str(len(report['issues']))+' finding(s). '+esc(report.get('error',''))+'</p><small>One consistent database snapshot. No application records were edited.</small></section><section><h2>Coverage</h2><table><tr><th>Area</th><th>Status</th><th>Records checked</th><th>Details</th></tr>'+sections+'</table></section><section><h2>Findings</h2><table><tr><th>Area</th><th>Check</th><th>Record</th><th>Expected</th><th>Actual</th></tr>'+issues+'</table><p>'+('No mismatches detected in completed checks.' if not issues else 'Review these records before deciding on any correction.')+'</p></section><p>'+esc(report['scope'])+'</p><p>An OK result means the implemented consistency checks passed. Missing tables/columns are reported as incomplete/error, not assumed healthy. Keep this report private; it contains business amounts.</p></main></html>'


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',type=Path,default=Path.home()/'Desktop'/'Hotel management')
    parser.add_argument('--output',type=Path)
    args=parser.parse_args();project=args.project.expanduser().resolve()
    report=audit_database(project/'hotel.db')
    folder=args.output.expanduser().resolve() if args.output else project/'audit-reports'
    folder.mkdir(parents=True,exist_ok=True)
    stem='hotel-audit-'+datetime.now(IST).strftime('%Y%m%d-%H%M%S-%f')
    json_path=folder/(stem+'.json');html_path=folder/(stem+'.html')
    json_path.write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
    html_path.write_text(render_html(report),encoding='utf-8')
    print('AUDIT RESULT:',report['status'])
    for s in report['sections']:print(f"{s['name']}: {s['status']} | checked={s['checked']}"+((' | '+s['reason']) if s.get('reason') else ''))
    print('Findings:',len(report['issues']))
    if report.get('error'):print('ERROR:',report['error'])
    print('REPORT:',html_path)
    print('JSON:',json_path)
    print('No database records were edited.')
    return 0 if report['status']=='OK' else 2 if report['status'] in ('MISMATCH','INCOMPLETE') else 3

if __name__=='__main__':
    try:sys.exit(main())
    except OSError as error:print('AUDIT FAILED:',error,file=sys.stderr);sys.exit(3)
