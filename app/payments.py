"""Customer receivables and immutable money receipts; invoice date != receipt date."""
import re
from datetime import date,datetime,timezone,timedelta

def init_payments(db):
 db.executescript('''CREATE TABLE IF NOT EXISTS bill_accounts(visit_id INTEGER PRIMARY KEY REFERENCES visits(id),customer_name TEXT NOT NULL,phone TEXT NOT NULL,due_date TEXT NOT NULL DEFAULT '',revision INTEGER NOT NULL DEFAULT 1);
 CREATE TABLE IF NOT EXISTS bill_receipts(id INTEGER PRIMARY KEY,visit_id INTEGER NOT NULL REFERENCES visits(id),method TEXT NOT NULL CHECK(method IN ('Cash','UPI','Card')),amount_paise INTEGER NOT NULL CHECK(amount_paise>0),request_key TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,UNIQUE(request_key,method));
 CREATE INDEX IF NOT EXISTS bill_receipts_bill ON bill_receipts(visit_id,id);
 CREATE INDEX IF NOT EXISTS bill_receipts_time ON bill_receipts(created_at);
 CREATE TRIGGER IF NOT EXISTS receipts_no_update BEFORE UPDATE ON bill_receipts BEGIN SELECT RAISE(ABORT,'Receipts are immutable'); END;
 CREATE TRIGGER IF NOT EXISTS receipts_no_delete BEFORE DELETE ON bill_receipts BEGIN SELECT RAISE(ABORT,'Receipts are immutable'); END;''')

def portions(data,total,error,legacy=False):
 rows=data.get('payments')
 if rows is None:
  if not legacy:raise error('Enter payment amounts')
  rows=[{'method':data.get('payment'),'amount_paise':total}] if total else []
 if not isinstance(rows,list) or len(rows)>3:raise error('Use Cash, UPI and Card once each')
 out=[];seen=set()
 for r in rows:
  if not isinstance(r,dict) or r.get('method') not in ('Cash','UPI','Card') or r['method'] in seen:raise error('Choose each payment method only once')
  amount=r.get('amount_paise')
  if type(amount) is not int or not 1<=amount<=10000000000:raise error('Payment must be a positive paise amount')
  seen.add(r['method']);out.append({'method':r['method'],'amount_paise':amount})
 if sum(r['amount_paise'] for r in out)>total:raise error('Payments exceed the amount due',409)
 return out

def received(db,vid):
 return db.execute('SELECT COALESCE(SUM(amount_paise),0) FROM bill_receipts WHERE visit_id=?',(vid,)).fetchone()[0]

def due_customer(data,error):
 c=data.get('customer',{});name=c.get('name','') if isinstance(c,dict) else '';phone=data.get('due_phone','');due=data.get('due_date','')
 if not isinstance(name,str) or not 2<=len(name.strip())<=120:raise error('Customer name is required for a due bill')
 if not isinstance(phone,str) or not re.fullmatch(r'\+?\d{7,15}',phone.strip()):raise error('Enter a customer phone number (7–15 digits)')
 if not isinstance(due,str):raise error('Invalid due date')
 if due:
  try:d=date.fromisoformat(due)
  except ValueError:raise error('Enter due date as YYYY-MM-DD')
  if not 2000<=d.year<=2100:raise error('Invalid due date')
 return name.strip(),phone.strip(),due

def record_initial(db,vid,total,data,rows,error):
 paid=sum(r['amount_paise'] for r in rows);due=total-paid
 if due:
  if data.get('allow_due') is not True:raise error('Confirm that the unpaid balance is customer credit')
  name,phone,day=due_customer(data,error)
 else:name,phone,day='','',''
 db.execute('INSERT INTO bill_accounts(visit_id,customer_name,phone,due_date) VALUES(?,?,?,?)',(vid,name,phone,day))
 add_receipts(db,vid,rows,data['request_key'])
 return due

def add_receipts(db,vid,rows,key):
 for r in rows:db.execute('INSERT INTO bill_receipts(visit_id,method,amount_paise,request_key) VALUES(?,?,?,?)',(vid,r['method'],r['amount_paise'],key))

def account(db,vid,error,history=True):
 v=db.execute('SELECT * FROM visits WHERE id=?',(vid,)).fetchone();a=db.execute('SELECT * FROM bill_accounts WHERE visit_id=?',(vid,)).fetchone()
 if not v or not a:raise error('Due bill not found',404)
 receipts=[dict(r) for r in db.execute('SELECT * FROM bill_receipts WHERE visit_id=? ORDER BY id',(vid,))] if history else [];paid=received(db,vid)
 return {**dict(a),'table_no':v['table_no'],'invoice_total_paise':v['total_paise'],'received_paise':paid,'balance_paise':v['total_paise']-paid,'receipts':receipts}

def settle_due(db,data,role,error):
 from reliability import replay,save,integer
 prior=replay(db,'due',data,role,error)
 if prior is not None:return prior
 vid=integer(data.get('visit_id'),'bill ID',error);a=account(db,vid,error,False)
 if type(data.get('expected_revision')) is not int or data['expected_revision']!=a['revision']:raise error('Due balance changed. Refresh before collecting.',409)
 rows=portions(data,a['balance_paise'],error)
 if not rows:raise error('Enter an amount received')
 if type(data.get('expected_balance_paise')) is not int or data['expected_balance_paise']!=a['balance_paise']:raise error('Balance changed. Refresh before collecting.',409)
 add_receipts(db,vid,rows,data['request_key']);db.execute('UPDATE bill_accounts SET revision=revision+1 WHERE visit_id=?',(vid,))
 return save(db,'due',data,{'ok':True,'visit_id':vid,'received_paise':sum(r['amount_paise'] for r in rows),'balance_paise':a['balance_paise']-sum(r['amount_paise'] for r in rows),'message':'Due collection recorded once'},role,error)

def due_report(db):
 rows=[]
 for v in db.execute('SELECT a.visit_id FROM bill_accounts a JOIN visits v ON v.id=a.visit_id WHERE length(a.customer_name)>0 ORDER BY CASE WHEN a.due_date=\'\' THEN 1 ELSE 0 END,a.due_date,a.visit_id'):
  rows.append(account(db,v[0],lambda message,status=400:ValueError(message),False))
 today=datetime.now(timezone(timedelta(hours=5,minutes=30))).date().isoformat()
 for a in rows:a['overdue']=bool(a['balance_paise'] and a['due_date'] and a['due_date']<today)
 return {'accounts':rows,'outstanding_paise':sum(r['balance_paise'] for r in rows),'server_today':today}

def receipt_methods(db,start,end):
 # Legacy fully-paid bills have no account/receipt ledger. They remain in actual collections exactly once.
 rows=db.execute('''SELECT method,COUNT(DISTINCT visit_id) AS bills,SUM(amount_paise) AS total_paise FROM (
 SELECT r.visit_id,r.method,r.amount_paise FROM bill_receipts r WHERE r.created_at>=? AND r.created_at<?
 UNION ALL SELECT v.id,v.payment,v.total_paise FROM visits v WHERE v.status='closed' AND v.closed_at>=? AND v.closed_at<? AND NOT EXISTS(SELECT 1 FROM bill_accounts a WHERE a.visit_id=v.id)
 ) GROUP BY method''',(start,end,start,end))
 out=[dict(r) for r in rows];total=sum(r['total_paise'] for r in out)
 refunds={r['method']:r['amount'] for r in db.execute('SELECT method,SUM(amount_paise) AS amount FROM bill_refunds WHERE created_at>=? AND created_at<? GROUP BY method',(start,end))}
 for method in refunds:
  if not any(r['method']==method for r in out):out.append({'method':method,'bills':0,'total_paise':0})
 for r in out:r['refund_paise']=refunds.get(r['method'],0);r['net_paise']=r['total_paise']-r['refund_paise']
 for r in out:r['share_pct']=round(r['total_paise']/total*100,1) if total else 0;r['average_paise']=r['total_paise']//r['bills'] if r['bills'] else 0
 return out


def outstanding_total(db):
 return db.execute("SELECT COALESCE(SUM(v.total_paise-COALESCE(r.paid,0)),0) FROM bill_accounts a JOIN visits v ON v.id=a.visit_id LEFT JOIN (SELECT visit_id,SUM(amount_paise) AS paid FROM bill_receipts GROUP BY visit_id) r ON r.visit_id=a.visit_id").fetchone()[0]
