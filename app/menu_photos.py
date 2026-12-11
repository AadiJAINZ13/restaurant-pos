"""Owner-uploaded menu JPEGs, stored inside the existing backed-up SQLite DB."""
import base64,binascii,hashlib,struct
MAX_BYTES=240000

def init(db):
 init_uploads(db)
 db.execute('''CREATE TABLE IF NOT EXISTS menu_photos(item_id INTEGER PRIMARY KEY REFERENCES menu(id),data BLOB NOT NULL,sha TEXT NOT NULL,fit TEXT NOT NULL CHECK(fit IN ('cover','contain')),updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')

def validate(value,error):
 if not isinstance(value,str) or len(value)>MAX_BYTES*4//3+4:raise error('Choose a smaller photo. Maximum saved size is 240 KB.')
 try:raw=base64.b64decode(value,validate=True)
 except (ValueError,binascii.Error):raise error('Invalid photo data. Choose the image again.')
 if not 100<=len(raw)<=MAX_BYTES or not raw.startswith(b'\xff\xd8') or not raw.endswith(b'\xff\xd9'):raise error('Choose a valid JPEG photo.')
 pos=2;dimensions=None;saw_scan=False
 try:
  while pos<len(raw)-2:
   if raw[pos]!=255:raise ValueError()
   while raw[pos]==255:pos+=1
   mark=raw[pos];pos+=1
   if mark in (0xd8,0xd9,0x00):raise ValueError()
   size=struct.unpack('>H',raw[pos:pos+2])[0]
   if size<2 or pos+size>len(raw):raise ValueError()
   if mark in (0xc0,0xc1,0xc2):
    if dimensions or size<8:raise ValueError()
    height,width=struct.unpack('>HH',raw[pos+3:pos+7]);dimensions=(width,height)
   if mark==0xda:saw_scan=True;break
   pos+=size
  if not dimensions or not saw_scan or not all(1<=n<=1024 for n in dimensions):raise ValueError()
 except (ValueError,IndexError,struct.error):raise error('Photo could not be validated. Choose a JPEG, PNG or WebP in the upload form.')
 return raw

def write(db,item_id,data,error):
 if 'photo' not in data and 'photo_fit' not in data:return
 current=db.execute('SELECT * FROM menu_photos WHERE item_id=?',(item_id,)).fetchone()
 fit=data.get('photo_fit',current['fit'] if current else 'cover')
 if fit not in ('cover','contain'):raise error('Choose Fill or Fit for the dish photo.')
 if 'photo' in data and data['photo'] is None:
  db.execute('DELETE FROM menu_photos WHERE item_id=?',(item_id,));return
 if 'photo' in data:raw=validate(data['photo'],error)
 elif current:raw=current['data']
 else:return
 sha=hashlib.sha256(raw).hexdigest()
 db.execute('''INSERT INTO menu_photos(item_id,data,sha,fit) VALUES(?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET data=excluded.data,sha=excluded.sha,fit=excluded.fit,updated_at=CURRENT_TIMESTAMP''',(item_id,raw,sha,fit))

def get(db,params,error):
 raw=params.get('id',[''])[0];version=params.get('v',[''])[0]
 if not raw.isdigit() or not 1<=int(raw)<=1000000000:raise error('Invalid menu photo',404)
 row=db.execute('SELECT * FROM menu_photos WHERE item_id=?',(int(raw),)).fetchone()
 if not row or version!=row['sha']:raise error('Menu photo is no longer available. Refresh the menu.',404)
 return row['data']

def init_uploads(db):
 db.execute('''CREATE TABLE IF NOT EXISTS menu_photo_uploads(id TEXT PRIMARY KEY,actor_id INTEGER NOT NULL,total INTEGER NOT NULL,parts INTEGER NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
 db.execute('''CREATE TABLE IF NOT EXISTS menu_photo_chunks(upload_id TEXT NOT NULL REFERENCES menu_photo_uploads(id) ON DELETE CASCADE,part INTEGER NOT NULL,content TEXT NOT NULL,PRIMARY KEY(upload_id,part))''')

def stage(db,data,actor,error):
 import re
 key=data.get('upload_id');part=data.get('part');parts=data.get('parts');total=data.get('total');content=data.get('content')
 if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9-]{16,64}',key):raise error('Invalid photo upload. Choose the photo again.')
 if type(parts) is not int or not 1<=parts<=18 or type(total) is not int or not 100<=total<=320000 or parts!=(total+17999)//18000 or type(part) is not int or not 0<=part<parts:raise error('Invalid photo upload size.')
 expected=18000 if part<parts-1 else total-18000*(parts-1)
 if not isinstance(content,str) or len(content)!=expected or not re.fullmatch(r'[A-Za-z0-9+/=]+',content):raise error('Invalid photo upload part.')
 db.execute("DELETE FROM menu_photo_uploads WHERE created_at<datetime('now','-1 day')")
 row=db.execute('SELECT * FROM menu_photo_uploads WHERE id=?',(key,)).fetchone()
 if row and (row['actor_id']!=actor['id'] or row['total']!=total or row['parts']!=parts):raise error('Photo upload does not match this account or file.',409)
 if not row:
  if db.execute('SELECT COUNT(*) FROM menu_photo_uploads WHERE actor_id=?',(actor['id'],)).fetchone()[0]>=10:raise error('Too many unsaved photo uploads. Save another open photo first or try again later.',409)
  db.execute('INSERT INTO menu_photo_uploads(id,actor_id,total,parts) VALUES(?,?,?,?)',(key,actor['id'],total,parts))
 old=db.execute('SELECT content FROM menu_photo_chunks WHERE upload_id=? AND part=?',(key,part)).fetchone()
 if old and old['content']!=content:raise error('Photo part changed. Choose the photo again.',409)
 db.execute('INSERT OR IGNORE INTO menu_photo_chunks(upload_id,part,content) VALUES(?,?,?)',(key,part,content))
 return {'ok':True,'upload_id':key,'part':part}

def resolve(db,key,actor_id,error):
 if not isinstance(key,str):raise error('Invalid uploaded photo.')
 row=db.execute("SELECT * FROM menu_photo_uploads WHERE id=? AND actor_id=? AND created_at>=datetime('now','-1 day')",(key,actor_id)).fetchone()
 if not row:raise error('Photo upload expired or belongs to another account. Choose the photo again.',409)
 parts=[r[0] for r in db.execute('SELECT content FROM menu_photo_chunks WHERE upload_id=? ORDER BY part',(key,))]
 content=''.join(parts)
 if len(parts)!=row['parts'] or len(content)!=row['total']:raise error('Photo upload is incomplete. Choose the photo again.',409)
 return content
