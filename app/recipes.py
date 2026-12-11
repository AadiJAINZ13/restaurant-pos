"""Versioned per-portion recipes and atomic stock use at preparation start."""
import hashlib
import json
import re
from inventory import integer, text, unit, quantity, ingredient


def init_recipes(db):
    db.executescript('''
      CREATE TABLE IF NOT EXISTS recipes (
        item_id INTEGER PRIMARY KEY REFERENCES menu(id), enabled INTEGER NOT NULL DEFAULT 1,
        version INTEGER NOT NULL DEFAULT 1, note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
      );
      CREATE TABLE IF NOT EXISTS recipe_components (
        item_id INTEGER NOT NULL REFERENCES recipes(item_id), ingredient_id INTEGER NOT NULL REFERENCES inventory_ingredients(id),
        per_base INTEGER NOT NULL CHECK(per_base>0), PRIMARY KEY(item_id,ingredient_id)
      );
      CREATE TABLE IF NOT EXISTS recipe_line_state (
        line_id INTEGER PRIMARY KEY REFERENCES lines(id), item_id INTEGER NOT NULL,
        recipe_version INTEGER, components TEXT NOT NULL, credited_qty INTEGER NOT NULL DEFAULT 0 CHECK(credited_qty>=0)
      );
      CREATE TABLE IF NOT EXISTS recipe_requests (
        request_key TEXT PRIMARY KEY, signature TEXT NOT NULL, response TEXT NOT NULL
      );
    ''')
    cols={r[1] for r in db.execute('PRAGMA table_info(inventory_moves)')}
    for name,definition in [('waste_base','INTEGER NOT NULL DEFAULT 0'),('line_id','INTEGER'),('ticket_id','INTEGER')]:
        if name not in cols:db.execute(f'ALTER TABLE inventory_moves ADD COLUMN {name} {definition}')
    # Recipe-credit changes must also invalidate the live kitchen service snapshot.
    for action in ('INSERT','UPDATE','DELETE'):
        db.execute(f'CREATE TRIGGER IF NOT EXISTS recipe_service_{action.lower()} AFTER {action} ON recipe_line_state BEGIN UPDATE service_meta SET revision=revision+1 WHERE id=1; END')


def capture_recipe(db,line_id,item_id):
    recipe=db.execute('SELECT * FROM recipes WHERE item_id=? AND enabled=1',(item_id,)).fetchone()
    components=[dict(r) for r in db.execute('SELECT c.ingredient_id,c.per_base,i.name,i.dimension FROM recipe_components c JOIN inventory_ingredients i ON i.id=c.ingredient_id WHERE c.item_id=? ORDER BY c.ingredient_id',(item_id,))] if recipe else []
    db.execute('INSERT INTO recipe_line_state(line_id,item_id,recipe_version,components,credited_qty) VALUES(?,?,?,?,0) ON CONFLICT(line_id) DO UPDATE SET item_id=excluded.item_id,recipe_version=excluded.recipe_version,components=excluded.components,credited_qty=0',
               (line_id,item_id,recipe['version'] if recipe else None,json.dumps(components)))


def line_info(db,line):
    saved=db.execute('SELECT * FROM recipe_line_state WHERE line_id=?',(line['id'],)).fetchone()
    mode='legacy_manual' if not saved else 'recipe' if json.loads(saved['components']) else 'manual'
    credited=saved['credited_qty'] if saved else 0
    return {'stock_mode':mode,'stock_credited_qty':credited,'recipe_extra_qty':max(0,line['qty']-credited) if mode=='recipe' else None}


def record_stock(db,line_id,ticket_id,iid,delta,waste,note,role):
    row=db.execute('SELECT * FROM inventory_ingredients WHERE id=?',(iid,)).fetchone()
    balance=row['on_hand_base']+delta
    db.execute('UPDATE inventory_ingredients SET on_hand_base=?,version=version+1 WHERE id=?',(balance,iid))
    db.execute('INSERT INTO inventory_moves(ingredient_id,kind,delta_base,balance_after,note,role,waste_base,line_id,ticket_id) VALUES(?,?,?,?,?,?,?,?,?)',
               (iid,'recipe_waste' if waste else 'recipe_use',delta,balance,note,role,waste,line_id,ticket_id))


def consume_ticket(db,ticket_id,role,error):
    lines=db.execute('SELECT * FROM lines WHERE ticket_id=? AND qty>0 ORDER BY id',(ticket_id,)).fetchall()
    needs={};plans=[]
    for line in lines:
        saved=db.execute('SELECT * FROM recipe_line_state WHERE line_id=?',(line['id'],)).fetchone()
        if not saved:continue # Pre-upgrade tickets remain manual; never retroactively deduct.
        components=json.loads(saved['components'])
        if not components:continue
        extra=max(0,line['qty']-saved['credited_qty'])
        if not extra:continue
        plans.append((line,components,extra))
        for c in components:needs[c['ingredient_id']]=needs.get(c['ingredient_id'],0)+c['per_base']*extra
    shortages=[]
    for iid,needed in needs.items():
        row=ingredient(db,iid,error)
        if row['on_hand_base']<needed:
            base_unit={'mass':'g','volume':'ml','count':'pcs'}[row['dimension']]
            shortages.append(f"{row['name']}: need {needed} {base_unit}, available {row['on_hand_base']} {base_unit}")
    if shortages:raise error('Not enough stock to start preparation. '+'; '.join(shortages),409)
    for line,components,extra in plans:
        for c in components:
            record_stock(db,line['id'],ticket_id,c['ingredient_id'],-c['per_base']*extra,0,f"Recipe usage: ticket #{ticket_id}, line #{line['id']}, {extra} additional portion(s)",role)
        db.execute('UPDATE recipe_line_state SET credited_qty=? WHERE line_id=?',(line['qty'],line['id']))


def waste_credit(db,line,saved,qty,why):
    if not qty:return
    for c in json.loads(saved['components']):
        waste=c['per_base']*qty
        record_stock(db,line['id'],line['ticket_id'],c['ingredient_id'],0,waste,
                     f"Recipe-estimated waste: {qty} prepared/started portion(s) removed. Stock already deducted. {why}"[:500],'manager')


def correct_line_recipe(db,before,after,remake,why):
    saved=db.execute('SELECT * FROM recipe_line_state WHERE line_id=?',(before['id'],)).fetchone()
    replacement=before['item_id']!=after['item_id']
    if not saved:
        # Old orders stay manual unless a replacement/remake creates a fresh physical dish.
        if (replacement or remake) and after['qty']>0:capture_recipe(db,before['id'],after['item_id'])
        return
    if replacement or remake:
        waste_credit(db,before,saved,saved['credited_qty'],why)
        if after['qty']>0:capture_recipe(db,before['id'],after['item_id'])
        else:db.execute('UPDATE recipe_line_state SET credited_qty=0 WHERE line_id=?',(before['id'],))
    else:
        removed=max(0,saved['credited_qty']-after['qty'])
        waste_credit(db,before,saved,removed,why)
        if removed:db.execute('UPDATE recipe_line_state SET credited_qty=? WHERE line_id=?',(after['qty'],before['id']))


def cancel_visit_recipe(db,visit_id,why):
    for line in db.execute('SELECT l.* FROM lines l JOIN tickets t ON t.id=l.ticket_id WHERE t.visit_id=?',(visit_id,)).fetchall():
        saved=db.execute('SELECT * FROM recipe_line_state WHERE line_id=?',(line['id'],)).fetchone()
        if saved:
            waste_credit(db,line,saved,saved['credited_qty'],why)
            db.execute('UPDATE recipe_line_state SET credited_qty=0 WHERE line_id=?',(line['id'],))


def recipe_state(db):
    db.execute('BEGIN')
    try:
        ingredients=[dict(r) for r in db.execute('SELECT id,name,category,dimension,unit,on_hand_base FROM inventory_ingredients ORDER BY name')]
        items=[]
        for row in db.execute('SELECT m.id,m.name,m.category,COALESCE(r.enabled,0) AS enabled,COALESCE(r.version,0) AS recipe_version,COALESCE(r.note,\'\') AS recipe_note FROM menu m LEFT JOIN recipes r ON r.item_id=m.id ORDER BY m.category,m.name'):
            item=dict(row)
            item['components']=[dict(c) for c in db.execute('SELECT c.*,i.name,i.dimension,i.unit,i.on_hand_base FROM recipe_components c JOIN inventory_ingredients i ON i.id=c.ingredient_id WHERE c.item_id=? ORDER BY i.name',(item['id'],))]
            item['current_portion_capacity']=min((c['on_hand_base']//c['per_base'] for c in item['components']),default=0) if item['enabled'] else None
            items.append(item)
        return {'items':items,'ingredients':ingredients,'enabled_count':sum(bool(i['enabled']) for i in items)}
    finally:db.rollback()


def recipe_save(db,data,error):
    key=data.get('request_key')
    if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9-]{16,64}',key):raise error('Refresh recipe form and try again')
    sig=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
    prev=db.execute('SELECT * FROM recipe_requests WHERE request_key=?',(key,)).fetchone()
    if prev:
        if prev['signature']!=sig:raise error('Request key already used',409)
        return json.loads(prev['response'])
    item_id=integer(data.get('item_id'),'menu item',error,1)
    if not db.execute('SELECT 1 FROM menu WHERE id=?',(item_id,)).fetchone():raise error('Menu item not found',404)
    old=db.execute('SELECT * FROM recipes WHERE item_id=?',(item_id,)).fetchone()
    version=integer(data.get('version'),'recipe revision',error)
    if version!=(old['version'] if old else 0):raise error('Recipe changed. Refresh before editing',409)
    enabled=data.get('enabled')
    if not isinstance(enabled,bool):raise error('Choose enabled or disabled')
    note=text(data,'note',240,error)
    components=data.get('components')
    if not isinstance(components,list) or not 1<=len(components)<=40:raise error('Add between 1 and 40 ingredients')
    seen=set();prepared=[]
    for c in components:
        if not isinstance(c,dict):raise error('Invalid recipe component')
        ing=ingredient(db,c.get('ingredient_id'),error)
        if ing['id'] in seen:raise error('Use each ingredient once; combine its per-portion quantity')
        seen.add(ing['id']);u=unit(c.get('unit'),error,ing['dimension']);qty=quantity(c.get('quantity'),u,error,True)
        prepared.append((item_id,ing['id'],qty))
    db.execute('INSERT INTO recipes(item_id,enabled,note) VALUES(?,?,?) ON CONFLICT(item_id) DO UPDATE SET enabled=excluded.enabled,note=excluded.note,version=recipes.version+1,updated_at=CURRENT_TIMESTAMP',(item_id,int(enabled),note))
    db.execute('DELETE FROM recipe_components WHERE item_id=?',(item_id,))
    db.executemany('INSERT INTO recipe_components(item_id,ingredient_id,per_base) VALUES(?,?,?)',prepared)
    result={'ok':True,'message':'Recipe saved. Applies to future table order items only'}
    db.execute('INSERT INTO recipe_requests(request_key,signature,response) VALUES(?,?,?)',(key,sig,json.dumps(result)))
    return result
