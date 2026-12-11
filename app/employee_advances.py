"""Dated, immutable salary-advance records. Corrections append a void event."""

def init(db):
 db.executescript('''
 CREATE TABLE IF NOT EXISTS employee_advances(id INTEGER PRIMARY KEY,employee_id INTEGER NOT NULL REFERENCES employees(id),month TEXT NOT NULL,paid_on TEXT NOT NULL,amount_paise INTEGER NOT NULL CHECK(amount_paise>0),method TEXT NOT NULL CHECK(method IN ('Cash','UPI','Bank')),note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
 CREATE INDEX IF NOT EXISTS employee_advances_month ON employee_advances(employee_id,month,id);
 CREATE TABLE IF NOT EXISTS employee_advance_voids(advance_id INTEGER PRIMARY KEY REFERENCES employee_advances(id),reason TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
 CREATE TRIGGER IF NOT EXISTS advances_no_update BEFORE UPDATE ON employee_advances BEGIN SELECT RAISE(ABORT,'Advance entries are immutable'); END;
 CREATE TRIGGER IF NOT EXISTS advances_no_delete BEFORE DELETE ON employee_advances BEGIN SELECT RAISE(ABORT,'Advance entries are immutable'); END;
 CREATE TRIGGER IF NOT EXISTS advance_voids_no_update BEFORE UPDATE ON employee_advance_voids BEGIN SELECT RAISE(ABORT,'Advance corrections are immutable'); END;
 CREATE TRIGGER IF NOT EXISTS advance_voids_no_delete BEFORE DELETE ON employee_advance_voids BEGIN SELECT RAISE(ABORT,'Advance corrections are immutable'); END;
 ''')

def rows(db,eid,month):
 return [dict(r) for r in db.execute('''SELECT a.*,v.reason AS void_reason,v.created_at AS voided_at FROM employee_advances a LEFT JOIN employee_advance_voids v ON v.advance_id=a.id WHERE a.employee_id=? AND a.month=? ORDER BY a.paid_on,a.id''',(eid,month))]

def mutate(db,path,data,emp,row,error):
 from staff import amount,parse_day,today,fail
 if row['month']>today().strftime('%Y-%m'):raise error('Choose this month or an earlier unpaid salary month.')
 if path=='/api/salary-advance':
  day=parse_day(data.get('paid_on'),error).isoformat()
  if day>today().isoformat() or day<emp['joined']:raise error('Choose an actual payment date on or after joining; future dates are not allowed.')
  method=data.get('method');note=data.get('note','')
  if method not in ('Cash','UPI','Bank'):raise error('Choose Cash, UPI or Bank.')
  if not isinstance(note,str) or len(note.strip())>160:raise error('Note must be under 160 characters.')
  received=amount(data.get('amount_paise'),error,True)
  if row.get('advance_paise',0)+received+row['deduction_paise']>row['base_paise']+row['bonus_paise']:raise error('Already-paid amounts would exceed this month\'s base salary plus bonus. Review the month and amount.',409)
  rid=db.execute('INSERT INTO employee_advances(employee_id,month,paid_on,amount_paise,method,note) VALUES(?,?,?,?,?,?)',(emp['id'],row['month'],day,received,method,note.strip())).lastrowid
  return {'ok':True,'id':rid,'employee_id':emp['id'],'month':row['month'],'day':day,'received_paise':received,'message':'Salary advance recorded once. The remaining salary is updated.'}
 reason=data.get('reason');rid=data.get('advance_id')
 if type(rid) is not int or not isinstance(reason,str) or not 3<=len(reason.strip())<=160:raise error('Choose an advance and enter a correction reason (3–160 characters).')
 if not db.execute('SELECT 1 FROM employee_advances WHERE id=? AND employee_id=? AND month=?',(rid,emp['id'],row['month'])).fetchone():raise error('Advance not found.',404)
 if db.execute('SELECT 1 FROM employee_advance_voids WHERE advance_id=?',(rid,)).fetchone():raise error('This advance has already been corrected.',409)
 db.execute('INSERT INTO employee_advance_voids(advance_id,reason) VALUES(?,?)',(rid,reason.strip()))
 return {'ok':True,'id':rid,'employee_id':emp['id'],'month':row['month'],'message':'Advance entry corrected. The original stays in history; no bank refund was made.'}
