"""Atomic, replay-safe manager records with optimistic conflict checks."""
from reliability import replay, save
import menu_photos
from staff import staff_mutate
from billing import write_config, write_discount

PATHS = ('menu', 'employees', 'attendance', 'salary', 'salary-paid','salary-advance','salary-advance-void','billing-settings','bill-discount')


def init_internal(db):
    for table in ('menu', 'employees', 'attendance', 'salaries'):
        if 'revision' not in {r[1] for r in db.execute(f'PRAGMA table_info({table})')}:
            db.execute(f'ALTER TABLE {table} ADD COLUMN revision INTEGER NOT NULL DEFAULT 1')


def revision(data, current, error):
    if type(data.get('expected_revision')) is not int or data['expected_revision'] != current:
        raise error('This record changed. Close this form, refresh and review the latest values.', 409)


def menu_write(db, data, error, actor_id=None):
    name, category, price = data.get('name'), data.get('category'), data.get('price_paise')
    if not isinstance(name,str) or not name.strip() or len(name.strip())>80:
        raise error('Enter a menu name up to 80 characters')
    if not isinstance(category,str) or not category.strip() or len(category.strip())>40:
        raise error('Enter a category up to 40 characters')
    if type(price) is not int or not 0<=price<=10000000:
        raise error('Enter a valid price')
    iid=data.get('id')
    if iid is None:
        iid=db.execute('INSERT INTO menu(name,category,price_paise) VALUES(?,?,?)',(name.strip(),category.strip(),price)).lastrowid
    else:
        if type(iid) is not int or iid<1:raise error('Invalid menu item')
        row=db.execute('SELECT * FROM menu WHERE id=?',(iid,)).fetchone()
        if not row:raise error('Menu item not found',404)
        revision(data,row['revision'],error)
        if type(data.get('available')) is not bool:raise error('Choose available or unavailable')
        db.execute('UPDATE menu SET name=?,category=?,price_paise=?,available=?,revision=revision+1 WHERE id=?',
                   (name.strip(),category.strip(),price,int(data['available']),iid))
    if 'photo_upload' in data:
        data={**data,'photo':menu_photos.resolve(db,data['photo_upload'],actor_id,error)}
    menu_photos.write(db,iid,data,error)
    if 'photo_upload' in data:db.execute('DELETE FROM menu_photo_uploads WHERE id=?',(data['photo_upload'],))
    return {'ok':True,'id':iid,'message':'Menu item saved'}


def record_write(db, payload, role, error, actor_id=None):
    if role=='cashier' and payload.get('path')!='menu':raise error('Manager record access required',403)
    prior=replay(db,'record',payload,role,error)
    if prior is not None:return prior
    path=payload.get('path');data=payload.get('data')
    if path not in PATHS or not isinstance(data,dict):raise error('Invalid record change')
    if path=='billing-settings':result=write_config(db,data,error)
    elif path=='bill-discount':result=write_discount(db,data,error)
    elif path=='menu':result=menu_write(db,data,error,actor_id)
    else:
        result=staff_mutate(db,'/api/'+path,data,error)
        if path=='employees':
            db.execute('UPDATE staff_accounts SET name=(SELECT name FROM employees WHERE id=?) WHERE employee_id=?',(result['id'],result['id']))
        for key in ('employee_id','day','month'):
            if key in data:result[key]=data[key]
        if path=='salary-paid':result['net_paise']=data['expected_net_paise']
        result['message']={'employees':'Employee saved','attendance':'Attendance saved','salary':'Salary draft saved','salary-advance':'Salary advance recorded once','salary-advance-void':'Advance corrected; original entry retained','salary-paid':'Salary payment recorded once'}[path]
    result['record_path']=path
    return save(db,'record',payload,result,role,error)
