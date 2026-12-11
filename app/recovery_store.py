"""Verified SQLite snapshots and encrypted, versioned second copies.
No cloud API is implied: a synced-folder copy is not proof of provider upload.
"""
from pathlib import Path
from datetime import datetime,timezone
from contextlib import contextmanager
import base64,ctypes,hashlib,io,json,os,shutil,sqlite3,subprocess,sys,tempfile,threading,time,uuid,zipfile
PRODUCT='3moms-hotel';SCHEMA=1

def now():return datetime.now(timezone.utc).isoformat(timespec='seconds')
def read(path,default=None):
    try:
        value=json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return value if isinstance(value,dict) else ({} if default is None else default)
    except (OSError,ValueError):return {} if default is None else default

def atomic(path,data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.backup-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def write(path,data):atomic(path,json.dumps(data,indent=2).encode())
def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def protect(raw,decode=False):
    if os.name!='nt':return raw # Test/non-Windows mode; file permissions enforced below.
    class Blob(ctypes.Structure):_fields_=[('size',ctypes.c_ulong),('data',ctypes.POINTER(ctypes.c_ubyte))]
    buf=ctypes.create_string_buffer(raw);source=Blob(len(raw),ctypes.cast(buf,ctypes.POINTER(ctypes.c_ubyte)));result=Blob()
    cp=ctypes.windll.crypt32;kp=ctypes.windll.kernel32
    cp.CryptProtectData.argtypes=[ctypes.POINTER(Blob),ctypes.c_wchar_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_ulong,ctypes.POINTER(Blob)]
    cp.CryptUnprotectData.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_ulong,ctypes.POINTER(Blob)]
    kp.LocalFree.argtypes=[ctypes.c_void_p];kp.LocalFree.restype=ctypes.c_void_p
    if decode:ok=ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(source),None,None,None,None,1,ctypes.byref(result))
    else:ok=ctypes.windll.crypt32.CryptProtectData(ctypes.byref(source),'Restaurant backup key',None,None,None,1,ctypes.byref(result))
    if not ok:raise RuntimeError('Windows could not protect/unlock the recovery key for this Windows user.')
    try:return ctypes.string_at(result.data,result.size)
    finally:ctypes.windll.kernel32.LocalFree(result.data)

def save_key(root,key):
    path=Path(root)/'recovery-key.dat';atomic(path,protect(key));os.chmod(path,0o600)

def key_for(root):
    from cryptography.fernet import Fernet
    raw=protect((Path(root)/'recovery-key.dat').read_bytes(),True);Fernet(raw);return raw

@contextmanager
def lock(root):
    p=Path(root)/'backup-worker.lock';f=p.open('a+b');f.seek(0);f.write(b'0');f.flush();f.seek(0)
    try:
        try:
            if os.name=='nt':
                import msvcrt;msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl;fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:raise RuntimeError('A backup is already running. Check its status instead of starting another.')
        yield
    finally:f.close()

def local_backup(root):
    root=Path(root);db=root/'hotel.db';folder=root/'backups'/'automatic';folder.mkdir(parents=True,exist_ok=True)
    status=root/'backup-status.json';previous=read(status)
    if not db.is_file():raise RuntimeError('Restaurant database not found.')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ');dest=folder/f'hotel-{stamp}.db';partial=dest.with_suffix('.partial')
    try:
        if shutil.disk_usage(folder).free<max(db.stat().st_size*3,50*1024*1024):raise RuntimeError('Not enough free space for a verified local backup.')
        source=sqlite3.connect(db,timeout=15);target=sqlite3.connect(partial)
        try:
            source.backup(target,pages=128,sleep=.05)
            if target.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise RuntimeError('Local backup integrity check failed.')
        finally:target.close();source.close()
        os.replace(partial,dest)
        files=sorted(folder.glob('hotel-*.db'),key=lambda p:p.stat().st_mtime,reverse=True);keep=set(files[:48]);days=set()
        for p in files[48:]:
            day=datetime.fromtimestamp(p.stat().st_mtime,timezone.utc).date()
            if day not in days and len(days)<30:days.add(day);keep.add(p)
        for p in files:
            if p not in keep:p.unlink()
        write(status,{'ok':True,'last_success':now(),'retained':len(keep),'file':dest.name,'sha256':digest(dest)})
        return dest
    except Exception as e:
        partial.unlink(missing_ok=True);write(status,{'ok':False,'last_success':previous.get('last_success'),'remote_verified_at':previous.get('remote_verified_at'),'error':str(e)});raise

def destination(root):
    root=Path(root).resolve();config=read(root/'backup-config.json');raw=config.get('destination','')
    if not raw:raise RuntimeError('Second copy is not configured. Run Backup Setup on the restaurant PC.')
    folder=Path(raw).expanduser().resolve()
    if not folder.is_dir():raise RuntimeError('Backup location is unavailable. Reconnect the drive or check the synced folder.')
    if folder==root or root in folder.parents:raise RuntimeError('Choose a backup folder outside the live app folder.')
    instance=read(root/'hotel-settings.json').get('install_id')
    if not isinstance(instance,str) or not instance:raise RuntimeError('Restaurant installation identity is missing.')
    dest=folder/('3Moms-'+instance);dest.mkdir(exist_ok=True)
    return dest

def encrypted_write(path,payload,key):
    from cryptography.fernet import Fernet
    token=Fernet(key).encrypt(payload);atomic(path,token)
    # Read the destination back, authenticate and compare with the source payload.
    if Fernet(key).decrypt(Path(path).read_bytes())!=payload:raise RuntimeError('Second-copy verification failed.')

def archive_bytes(files,metadata):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z:
        for name,data in files.items():z.writestr(name,data)
        z.writestr('backup-manifest.json',json.dumps(metadata))
    return out.getvalue()

def app_files(root):
    root=Path(root);release=read(root/'release.json');files={}
    for name,checksum in release.get('files',{}).items():
        if Path(name).name!=name or name in ('hotel.db','hotel-settings.json','recovery-key.dat','backup-config.json'):raise RuntimeError('Unsafe release file list.')
        p=root/name
        if digest(p)!=checksum:raise RuntimeError('Application file changed: '+name+'. Finish the app update before backing up.')
        files[name]=p.read_bytes()
    if not files:raise RuntimeError('Application release manifest is missing.')
    files['release.json']=(root/'release.json').read_bytes()
    return files

def mirror(root,snapshot,code_root=None):
    root=Path(root);path=root/'backup-copy-status.json';previous=read(path)
    try:
        dest=destination(root);key=key_for(root);code=app_files(code_root or root)
        fingerprint=hashlib.sha256(code['release.json']).hexdigest();bundle=dest/('app-'+fingerprint+'.happbackup')
        if not bundle.exists():encrypted_write(bundle,archive_bytes(code,{'format':SCHEMA,'product':PRODUCT,'kind':'application','fingerprint':fingerprint}),key)
        else:
            existing=decode_archive(bundle,key)
            if existing[0].get('fingerprint')!=fingerprint:raise RuntimeError('Application recovery bundle does not match this release.')
        settings=(root/'hotel-settings.json').read_bytes()
        payload={'hotel.db':Path(snapshot).read_bytes(),'hotel-settings.json':settings}
        if (root/'DEMO-MODE.json').exists():payload['DEMO-MODE.json']=(root/'DEMO-MODE.json').read_bytes()
        meta={'format':SCHEMA,'product':PRODUCT,'kind':'database','created_at':now(),'snapshot_at':datetime.fromtimestamp(Path(snapshot).stat().st_mtime,timezone.utc).isoformat(timespec='seconds'),'app_bundle':bundle.name,'fingerprint':fingerprint,'database_sha256':hashlib.sha256(payload['hotel.db']).hexdigest()}
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ');copy=dest/('hotel-'+stamp+'.hbackup')
        encrypted_write(copy,archive_bytes(payload,meta),key)
        verify(copy,key)
        prune_copies(dest,key)
        write(path,{'ok':True,'last_success':now(),'file':copy.name,'destination':str(dest),'sha256':digest(copy),'sync_verified':False,'remote_verified_at':previous.get('remote_verified_at')})
        return copy
    except Exception as e:
        write(path,{'ok':False,'last_success':previous.get('last_success'),'remote_verified_at':previous.get('remote_verified_at'),'error':str(e)});raise

def prune_copies(folder,key):
    files=sorted(Path(folder).glob('hotel-*.hbackup'),reverse=True);keep=set(files[:12]);days=set()
    for p in files[12:]:
        day=p.name[6:14]
        if day not in days and len(days)<14:days.add(day);keep.add(p)
    for p in files:
        if p not in keep:p.unlink()
    # Keep all application bundles: retained historical data may need older code.

def decode_archive(path,key):
    from cryptography.fernet import Fernet,InvalidToken
    try:raw=Fernet(key).decrypt(Path(path).read_bytes())
    except InvalidToken:raise RuntimeError('Wrong recovery key or damaged/tampered backup.')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names=z.namelist()
        if len(names)!=len(set(names)) or any(Path(n).name!=n or '/' in n or '\\' in n or ':' in n for n in names):raise RuntimeError('Unsafe backup paths.')
        if sum(i.file_size for i in z.infolist())>1024*1024*1024:raise RuntimeError('Backup exceeds the recovery tool size limit (1 GB).')
        files={n:z.read(n) for n in names};meta=json.loads(files.pop('backup-manifest.json'))
    if meta.get('format')!=SCHEMA or meta.get('product')!=PRODUCT:raise RuntimeError('Unsupported backup format.')
    return meta,files

def verify(path,key):
    meta,files=decode_archive(path,key)
    if meta.get('kind')!='database' or set(files)-{'hotel.db','hotel-settings.json','DEMO-MODE.json'}:raise RuntimeError('Not a restaurant database backup.')
    if hashlib.sha256(files['hotel.db']).hexdigest()!=meta['database_sha256']:raise RuntimeError('Database checksum does not match.')
    bundle_name=meta['app_bundle']
    if Path(bundle_name).name!=bundle_name or not bundle_name.endswith('.happbackup'):raise RuntimeError('Invalid application bundle reference.')
    app_meta,code=decode_archive(Path(path).parent/bundle_name,key)
    if app_meta.get('kind')!='application' or app_meta.get('fingerprint')!=meta['fingerprint']:raise RuntimeError('Wrong application recovery bundle.')
    release=json.loads(code['release.json'])
    if hashlib.sha256(code['release.json']).hexdigest()!=meta['fingerprint']:raise RuntimeError('Application bundle checksum mismatch.')
    for n,h in release['files'].items():
        if n not in code or hashlib.sha256(code[n]).hexdigest()!=h:raise RuntimeError('Application backup file is missing or damaged: '+n)
    if set(code)!=set(release['files'])|{'release.json'}:raise RuntimeError('Unexpected application backup file.')
    with tempfile.TemporaryDirectory() as tmp:
        dbpath=Path(tmp)/'hotel.db';dbpath.write_bytes(files['hotel.db']);db=sqlite3.connect(dbpath)
        try:
            if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise RuntimeError('Restored database integrity check failed.')
            if db.execute('PRAGMA foreign_key_check').fetchone():raise RuntimeError('Restored database foreign-key check failed.')
            summary={name:db.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] for name in ('visits','menu','bill_receipts','bill_accounts')}
        finally:db.close()
    return meta,files,code,summary

def restore_new(path,key,target,port=8040):
    target=Path(target).resolve()
    if target.exists():raise RuntimeError('Restore destination must be a NEW folder. The running app is never overwritten.')
    if not 1024<=port<=65535:raise RuntimeError('Choose a valid local port.')
    meta,files,code,summary=verify(path,key)
    target.parent.mkdir(parents=True,exist_ok=True)
    stage=Path(tempfile.mkdtemp(prefix='.restore-',dir=target.parent))
    try:
        for n,data in {**code,**files}.items():
            if Path(n).name!=n:raise RuntimeError('Unsafe restore file name.')
            (stage/n).write_bytes(data)
        settings=json.loads(files['hotel-settings.json']);settings['install_id']=str(uuid.uuid4());settings['port']=port
        write(stage/'hotel-settings.json',settings)
        demo=stage/'DEMO-MODE.json'
        if demo.exists():
            d=read(demo);d['install_id']=settings['install_id'];write(demo,d)
        db=sqlite3.connect(stage/'hotel.db')
        try:
            with db:
                db.execute('DELETE FROM staff_sessions')
                db.execute('DELETE FROM login_limits')
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'qr_sessions' in tables:
                    for sid, in db.execute('SELECT id FROM qr_sessions').fetchall():
                        db.execute('UPDATE qr_sessions SET ended=1,token=?,join_code=? WHERE id=?',
                                   (uuid.uuid4().hex + uuid.uuid4().hex, 'expired', sid))
                    db.execute("UPDATE qr_proposals SET status='rejected',reason='Restored copy: ask waiter to submit again',reviewed_at=CURRENT_TIMESTAMP WHERE status='pending'")
                    db.execute('UPDATE qr_settings SET enabled=0 WHERE id=1')
        finally:db.close()
        write(stage/'RESTORE-REPORT.json',{'restored_at':now(),'source_created_at':meta.get('snapshot_at',meta['created_at']),'counts':summary,'new_instance':settings['install_id'],'port':port,'note':'Recovery copy. Existing sessions cleared; sign in again. Configure second-copy destination on this PC.'})
        os.replace(stage,target)
    finally:
        if stage.exists():shutil.rmtree(stage)
    return summary

def status(root):
    root=Path(root);local=read(root/'backup-status.json');copy=read(root/'backup-copy-status.json');config=read(root/'backup-config.json');job=read(root/'backup-job.json')
    def age(s):
        try:return max(0,int((datetime.now(timezone.utc)-datetime.fromisoformat(s)).total_seconds()))
        except (ValueError,TypeError):return None
    local_age=age(local.get('last_success'));copy_age=age(copy.get('last_success'));job_age=age(job.get('started_at'))
    return {'local':local,'second_copy':copy,'configured':bool(config.get('destination')),'destination':config.get('destination',''),'kind':config.get('kind','folder'),'local_stale':local_age is None or local_age>900,'copy_stale':bool(config.get('destination')) and (copy_age is None or copy_age>900),'running':job.get('state')=='running' and job_age is not None and job_age<150,'job':job,'root':str(root),'interval_minutes':5}

def start_job(root,source=None,code_root=None):
    root=Path(root)
    if (root/'hotel-update.flag').exists():raise RuntimeError('App update is in progress. Retry after the update finishes.')
    cmd=[sys.executable,str(Path(code_root or root)/'backup_tool.py'),'worker']
    if source:cmd+=['--source',str(source)]
    flags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    p=subprocess.Popen(cmd,cwd=root,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=flags)
    def monitor():
        try:p.wait(timeout=120)
        except subprocess.TimeoutExpired:
            p.kill();p.wait();previous=read(root/'backup-copy-status.json');write(root/'backup-copy-status.json',{'ok':False,'last_success':previous.get('last_success'),'error':'Backup copy timed out. Check the drive/network; the next scheduled attempt will retry.'});write(root/'backup-job.json',{'state':'failed','finished_at':now(),'error':'Backup timed out.'})
    threading.Thread(target=monitor,daemon=True).start()
    return {'accepted':True,'message':'Backup started. Check Backup & Recovery for the result.'}
