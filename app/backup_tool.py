"""Local PC setup, scheduled worker and detached-folder restore. No live overwrite."""
from pathlib import Path
import argparse,json,os,sys,threading
import recovery_store as store
CODE=Path(__file__).resolve().parent
ROOT=Path(os.environ.get("HOTEL_DATA_DIR", CODE)).resolve()

def worker(source=None):
    try:
        with store.lock(ROOT):
            store.write(ROOT/'backup-job.json',{'state':'running','started_at':store.now()})
            def timed_out():
                try:
                    previous=store.read(ROOT/'backup-copy-status.json');store.write(ROOT/'backup-copy-status.json',{'ok':False,'last_success':previous.get('last_success'),'error':'Backup worker timed out. Next scheduled attempt will retry.'})
                    store.write(ROOT/'backup-job.json',{'state':'failed','finished_at':store.now(),'error':'Backup worker timed out.'})
                finally:os._exit(3)
            watchdog=threading.Timer(120,timed_out);watchdog.daemon=True;watchdog.start()
            try:
                if source:
                    source=Path(source).resolve();allowed=(ROOT/'backups'/'automatic').resolve()
                    if source.parent!=allowed or not source.name.startswith('hotel-') or source.suffix!='.db':raise RuntimeError('Invalid local backup snapshot.')
                else:source=store.local_backup(ROOT)
                remote=os.environ.get('HOTEL_BACKUP_REMOTE')
                configured=store.read(ROOT/'backup-config.json').get('destination')
                if remote and not configured:
                    raise RuntimeError('Configure encrypted backup before enabling upload.')
                if configured:
                    copy=store.mirror(ROOT,source,code_root=CODE)
                    if remote:
                        from server_backup import upload
                        upload(ROOT,copy,remote)
                store.write(ROOT/'backup-job.json',{'state':'complete','finished_at':store.now()})
            except Exception as e:
                if os.environ.get('HOTEL_BACKUP_REMOTE'):
                    previous=store.read(ROOT/'backup-copy-status.json')
                    store.write(ROOT/'backup-copy-status.json',{**previous,'ok':False,'error':'Off-server backup failed. Check the Linux backup service log.'})
                store.write(ROOT/'backup-job.json',{'state':'failed','finished_at':store.now(),'error':str(e)});raise
            finally:watchdog.cancel()
    except RuntimeError as e:
        if 'already running' in str(e):return
        raise

def setup():
    # Folder and recovery key selection happen on the restaurant PC, not remotely.
    import tkinter as tk
    from tkinter import filedialog,messagebox,simpledialog
    from cryptography.fernet import Fernet
    win=tk.Tk();win.withdraw()
    try:
        selected=filedialog.askdirectory(title='Choose USB, external drive or synced backup folder',mustexist=True)
        if not selected:return
        folder=Path(selected).resolve()
        if folder==ROOT or ROOT in folder.parents:raise RuntimeError('Choose a folder outside the live app folder.')
        text=str(folder).lower()
        kind='network' if str(folder).startswith('\\\\') else 'synced' if any(n in text for n in ('onedrive','google drive','my drive','googledrive')) else 'folder'
        key=store.key_for(ROOT) if (ROOT/'recovery-key.dat').exists() else Fernet.generate_key()
        keypath=filedialog.asksaveasfilename(title='Save recovery key separately from the backup folder',defaultextension='.hotelkey',initialdir=str(Path.home()/'Desktop'),initialfile='Restaurant-'+store.read(ROOT/'hotel-settings.json').get('install_id','backup')[:8]+'-Recovery-Key.hotelkey',filetypes=[('Recovery key','*.hotelkey')])
        if not keypath:return
        kp=Path(keypath).resolve()
        if kp==folder or folder in kp.parents or kp==ROOT or ROOT in kp.parents:raise RuntimeError('Save the recovery key outside both the app folder and backup folder. Keep a private copy on another device.')
        store.atomic(kp,json.dumps({'format':1,'product':store.PRODUCT,'key':key.decode(),'note':'Private recovery key. Keep separate from backups; do not share screenshots.'}).encode());os.chmod(kp,0o600)
        store.save_key(ROOT,key)
        store.write(ROOT/'backup-config.json',{'destination':str(folder),'kind':kind,'configured_at':store.now()})
        store.start_job(ROOT)
        messagebox.showinfo('Backup setup saved','The first verified copy has started. Check Backup & Recovery in the app.\n\nKeep the recovery key separate and private. A copy on the same PC alone will not protect against losing that PC.\n\nFor synced folders, confirm upload in your sync app.')
    finally:win.destroy()

def recovery_gui():
    import tkinter as tk
    from tkinter import filedialog,messagebox,simpledialog
    win=tk.Tk();win.withdraw()
    try:
        backup=filedialog.askopenfilename(title='Choose encrypted restaurant backup',filetypes=[('Restaurant backup','*.hbackup')])
        if not backup:return
        keyfile=filedialog.askopenfilename(title='Choose your private recovery key',filetypes=[('Recovery key','*.hotelkey')])
        if not keyfile:return
        key=store.read(keyfile).get('key','').encode()
        meta,files,code,counts=store.verify(backup,key)
        if not messagebox.askokcancel('Backup verified',f"Backup date: {meta['created_at']}\nBills: {counts['visits']}\nMenu items: {counts['menu']}\nReceipts: {counts['bill_receipts']}\n\nRestore creates a NEW folder. The current restaurant is never overwritten."):return
        parent=filedialog.askdirectory(title='Choose parent folder for the recovered copy',mustexist=True)
        if not parent:return
        name=simpledialog.askstring('New recovery folder','Name for NEW folder:',initialvalue='Hotel-Recovered')
        if not name:return
        if Path(name).name!=name or '/' in name or '\\' in name or ':' in name or name in ('.','..'):raise RuntimeError('Use a folder name without path separators.')
        target=Path(parent)/name
        port=simpledialog.askinteger('Recovery port','Local port for recovery copy:',initialvalue=8040,minvalue=1024,maxvalue=65535)
        if port is None:return
        store.restore_new(backup,key,target,port)
        messagebox.showinfo('Recovery copy ready',f'Restored to:\n{target}\n\nBills, payments, stock and accounts are included. Existing sessions were cleared; sign in again.\n\nReview RESTORE-REPORT.json before use. Start Hotel.cmd in this NEW folder starts the recovery copy. Configure its second-copy destination separately.')
    finally:win.destroy()

def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['worker','setup','restore','status']);p.add_argument('--source');a=p.parse_args()
    if a.action=='worker':worker(a.source)
    elif a.action=='setup':setup()
    elif a.action=='restore':recovery_gui()
    else:print(json.dumps(store.status(ROOT),indent=2))
if __name__=='__main__':
    try:main()
    except Exception as e:
        print('BACKUP / RECOVERY ERROR:',e)
        if len(sys.argv)>1 and sys.argv[1] in ('setup','restore'):
            try:
                from tkinter import messagebox;messagebox.showerror('Backup / Recovery',str(e))
            except Exception:pass
        raise SystemExit(1)
