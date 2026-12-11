"""Manual ingredient stock with exact units and an append-only movement ledger."""
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

IST=timezone(timedelta(hours=5,minutes=30))
UNITS={'kg':('mass',1000),'g':('mass',1),'L':('volume',1000),'ml':('volume',1),'pcs':('count',1)}


def init_inventory(db):
    db.executescript('''
      CREATE TABLE IF NOT EXISTS inventory_ingredients (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
        category TEXT NOT NULL, dimension TEXT NOT NULL, unit TEXT NOT NULL,
        min_base INTEGER NOT NULL CHECK(min_base>=0), on_hand_base INTEGER NOT NULL DEFAULT 0 CHECK(on_hand_base>=0),
        version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
      );
      CREATE TABLE IF NOT EXISTS inventory_receipts (
        id INTEGER PRIMARY KEY, purchase_date TEXT NOT NULL, supplier TEXT NOT NULL,
        phone TEXT NOT NULL DEFAULT '', reference TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
        total_paise INTEGER NOT NULL CHECK(total_paise>=0), status TEXT NOT NULL DEFAULT 'posted',
        cancel_reason TEXT, cancelled_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
      );
      CREATE TABLE IF NOT EXISTS inventory_receipt_lines (
        id INTEGER PRIMARY KEY, receipt_id INTEGER NOT NULL REFERENCES inventory_receipts(id),
        ingredient_id INTEGER NOT NULL REFERENCES inventory_ingredients(id), name TEXT NOT NULL,
        qty_base INTEGER NOT NULL CHECK(qty_base>0), entered_unit TEXT NOT NULL,
        total_paise INTEGER NOT NULL CHECK(total_paise>=0)
      );
      CREATE TABLE IF NOT EXISTS inventory_moves (
        id INTEGER PRIMARY KEY, ingredient_id INTEGER NOT NULL REFERENCES inventory_ingredients(id),
        kind TEXT NOT NULL, delta_base INTEGER NOT NULL, balance_after INTEGER NOT NULL CHECK(balance_after>=0),
        receipt_id INTEGER REFERENCES inventory_receipts(id), note TEXT NOT NULL, role TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
      );
      CREATE INDEX IF NOT EXISTS inventory_history ON inventory_moves(ingredient_id,id);
      CREATE TABLE IF NOT EXISTS inventory_requests (
        request_key TEXT PRIMARY KEY, signature TEXT NOT NULL, response TEXT NOT NULL
      );
    ''')


def text(data,key,limit,error,required=False,minlen=1):
    value=data.get(key,'')
    if not isinstance(value,str) or len(value.strip())>limit or (required and len(value.strip())<minlen):
        raise error('Enter a valid '+key.replace('_',' '))
    return value.strip()


def integer(value,label,error,low=0,high=10000000000):
    if isinstance(value,bool) or not isinstance(value,int) or not low<=value<=high:
        raise error('Enter a valid '+label)
    return value


def unit(value,error,dimension=None):
    if not isinstance(value,str) or value not in UNITS:raise error('Choose kg, g, L, ml or pcs')
    if dimension and UNITS[value][0]!=dimension:raise error('Units must match this ingredient: weight, volume or pieces')
    return value


def quantity(value,u,error,positive=False):
    if not isinstance(value,str) or not re.fullmatch(r'\d{1,12}(?:\.\d{1,3})?',value.strip()):
        raise error('Enter a quantity with at most 3 decimal places')
    try:
        base=Decimal(value.strip())*UNITS[u][1]
        if base!=base.to_integral_value() or not (1 if positive else 0)<=base<=1000000000:raise InvalidOperation()
    except (InvalidOperation,ValueError):raise error('Use whole grams, whole ml or whole pieces; kg/L allow 3 decimals')
    return int(base)


def ingredient(db,iid,error):
    integer(iid,'ingredient ID',error,1)
    row=db.execute('SELECT * FROM inventory_ingredients WHERE id=?',(iid,)).fetchone()
    if not row:raise error('Ingredient not found',404)
    return dict(row)


def check_version(data,row,error):
    v=integer(data.get('version'),'stock revision',error,1)
    if v!=row['version']:raise error('Stock changed. Close this form, refresh and review the latest quantity',409)


def move(db,row,kind,delta,note,receipt=None):
    balance=row['on_hand_base']+delta
    db.execute('UPDATE inventory_ingredients SET on_hand_base=?,version=version+1 WHERE id=?',(balance,row['id']))
    db.execute('INSERT INTO inventory_moves(ingredient_id,kind,delta_base,balance_after,receipt_id,note,role) VALUES(?,?,?,?,?,?,?)',
               (row['id'],kind,delta,balance,receipt,note,'manager'))


def inventory_state(db,role,params,error):
    db.execute('BEGIN')
    try:
        items=[dict(x) for x in db.execute('SELECT * FROM inventory_ingredients ORDER BY category,name,id')]
        for x in items:x['stock_status']='out' if x['on_hand_base']==0 else 'low' if x['on_hand_base']<=x['min_base'] else 'healthy'
        summary={'ingredients':len(items),'low':sum(x['stock_status']=='low' for x in items),'out':sum(x['stock_status']=='out' for x in items)}
        today=datetime.now(IST).date().isoformat()
        result={'ingredients':items,'summary':summary,'today':today,'month':today[:7], 'read_only':role!='manager'}
        if role!='manager':return result
        summary['month_purchase_paise']=db.execute("SELECT COALESCE(SUM(total_paise),0) FROM inventory_receipts WHERE status='posted' AND substr(purchase_date,1,7)=?",(today[:7],)).fetchone()[0]
        iid=params.get('ingredient_id',[''])[0]
        before=params.get('before_move',[''])[0]
        receipt_id=params.get('receipt_id',[''])[0]
        try:
            iid=int(iid) if iid else None;before=int(before) if before else None;receipt_id=int(receipt_id) if receipt_id else None
            if any(x is not None and x<1 for x in (iid,before,receipt_id)):raise ValueError()
        except ValueError:raise error('Use valid positive numeric record IDs')
        sql='SELECT m.*,i.name,i.unit,i.dimension FROM inventory_moves m JOIN inventory_ingredients i ON i.id=m.ingredient_id WHERE 1=1'
        args=[]
        if iid:sql+=' AND m.ingredient_id=?';args.append(iid)
        if before:sql+=' AND m.id<?';args.append(before)
        entries=[dict(x) for x in db.execute(sql+' ORDER BY m.id DESC LIMIT 51',args)]
        result['moves']=entries[:50]
        result['next_move']=entries[49]['id'] if len(entries)>50 else None
        receipts=[dict(x) for x in db.execute('SELECT * FROM inventory_receipts'+(' WHERE id=?' if receipt_id else '')+' ORDER BY id DESC LIMIT 50',(receipt_id,) if receipt_id else ())]
        for r in receipts:r['lines']=[dict(x) for x in db.execute('SELECT * FROM inventory_receipt_lines WHERE receipt_id=? ORDER BY id',(r['id'],))]
        result['receipts']=receipts
        return result
    finally:db.rollback()


def inventory_mutate(db,path,data,error):
    key=data.get('request_key')
    if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9-]{16,64}',key):raise error('Refresh the form and try again')
    sig=hashlib.sha256((path+json.dumps(data,sort_keys=True)).encode()).hexdigest()
    old=db.execute('SELECT * FROM inventory_requests WHERE request_key=?',(key,)).fetchone()
    if old:
        if old['signature']!=sig:raise error('Request key already used for a different action',409)
        return json.loads(old['response'])
    if path=='/api/inventory-ingredient':
        name=' '.join(text(data,'name',80,error,True).split())
        category=text(data,'category',40,error,True)
        u=unit(data.get('unit'),error)
        minimum=quantity(data.get('minimum'),u,error)
        name_key=name.casefold()
        iid=data.get('id')
        duplicate=db.execute('SELECT id FROM inventory_ingredients WHERE name_key=?',(name_key,)).fetchone()
        if duplicate and duplicate['id']!=iid:raise error('An ingredient with this name already exists',409)
        if iid is None:
            opening=quantity(data.get('opening','0'),u,error)
            iid=db.execute('INSERT INTO inventory_ingredients(name,name_key,category,dimension,unit,min_base) VALUES(?,?,?,?,?,?)',(name,name_key,category,UNITS[u][0],u,minimum)).lastrowid
            if opening:move(db,ingredient(db,iid,error),'opening',opening,'Opening physical stock')
        else:
            row=ingredient(db,iid,error);check_version(data,row,error);unit(u,error,row['dimension'])
            db.execute('UPDATE inventory_ingredients SET name=?,name_key=?,category=?,unit=?,min_base=?,version=version+1 WHERE id=?',(name,name_key,category,u,minimum,iid))
        result={'ok':True,'id':iid,'message':'Ingredient saved'}
    elif path=='/api/inventory-purchase':
        supplier=text(data,'supplier',80,error,True)
        phone=text(data,'phone',24,error)
        if phone and (not re.fullmatch(r'[+0-9 ()-]{7,24}',phone) or len(re.sub(r'\D','',phone))<7):raise error('Enter a valid supplier phone or leave it blank')
        reference=text(data,'reference',80,error)
        note=text(data,'note',240,error)
        try:
            raw=data.get('purchase_date');purchase_date=date.fromisoformat(raw)
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',raw) or purchase_date.year<2000 or purchase_date>datetime.now(IST).date():raise ValueError()
        except (ValueError,TypeError):raise error('Choose a purchase date from year 2000 through today (IST)')
        lines=data.get('lines')
        if not isinstance(lines,list) or not 1<=len(lines)<=30:raise error('Add between 1 and 30 purchase items')
        prepared=[];seen=set();total=0
        for l in lines:
            if not isinstance(l,dict):raise error('Invalid purchase line')
            row=ingredient(db,l.get('ingredient_id'),error)
            if row['id'] in seen:raise error('Combine repeated quantities of the same ingredient into one line')
            seen.add(row['id'])
            u=unit(l.get('unit'),error,row['dimension']);qty=quantity(l.get('quantity'),u,error,True)
            cost=integer(l.get('total_paise'),'item purchase total',error,0,100000000)
            if row['on_hand_base']+qty>1000000000:raise error('This stock quantity is too large')
            total+=cost
            if total>1000000000:raise error('Purchase total is too large')
            prepared.append((row,u,qty,cost))
        rid=db.execute('INSERT INTO inventory_receipts(purchase_date,supplier,phone,reference,note,total_paise) VALUES(?,?,?,?,?,?)',(purchase_date.isoformat(),supplier,phone,reference,note,total)).lastrowid
        for row,u,qty,cost in prepared:
            db.execute('INSERT INTO inventory_receipt_lines(receipt_id,ingredient_id,name,qty_base,entered_unit,total_paise) VALUES(?,?,?,?,?,?)',(rid,row['id'],row['name'],qty,u,cost))
            move(db,row,'purchase',qty,'Purchase entry #'+str(rid),rid)
        result={'ok':True,'id':rid,'message':'Purchase recorded; stock updated'}
    elif path=='/api/inventory-move':
        row=ingredient(db,data.get('ingredient_id'),error);check_version(data,row,error)
        kind=data.get('kind')
        if kind not in ('usage','wastage','count'):raise error('Choose usage, wastage or physical count')
        u=unit(data.get('unit'),error,row['dimension'])
        qty=quantity(data.get('quantity'),u,error,kind!='count')
        why=text(data,'note',240,error,True,3)
        delta=qty-row['on_hand_base'] if kind=='count' else -qty
        if row['on_hand_base']+delta<0:raise error('Stock cannot go below zero. Review the available quantity',409)
        if not delta:raise error('Physical count matches current stock; no adjustment needed',409)
        move(db,row,kind,delta,why)
        result={'ok':True,'message':'Stock movement recorded'}
    elif path=='/api/inventory-cancel-purchase':
        rid=integer(data.get('receipt_id'),'purchase entry ID',error,1)
        why=text(data,'note',240,error,True,3)
        receipt=db.execute('SELECT * FROM inventory_receipts WHERE id=?',(rid,)).fetchone()
        if not receipt or receipt['status']!='posted':raise error('Purchase entry is missing or already cancelled',409)
        lines=db.execute('SELECT * FROM inventory_receipt_lines WHERE receipt_id=?',(rid,)).fetchall()
        prepared=[]
        for l in lines:
            row=ingredient(db,l['ingredient_id'],error)
            if row['on_hand_base']<l['qty_base']:raise error('Cannot reverse this purchase: some stock has been used. Review the physical count instead',409)
            prepared.append((row,l['qty_base']))
        for row,qty in prepared:move(db,row,'purchase_cancel',-qty,why,rid)
        db.execute("UPDATE inventory_receipts SET status='cancelled',cancel_reason=?,cancelled_at=CURRENT_TIMESTAMP WHERE id=?",(why,rid))
        result={'ok':True,'message':'Purchase entry reversed; stock history retained'}
    else:raise error('Not found',404)
    db.execute('INSERT INTO inventory_requests(request_key,signature,response) VALUES(?,?,?)',(key,sig,json.dumps(result)))
    return result
