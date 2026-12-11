"""Double-click launcher: one supervisor, health-gated browser open, crash restart and backups."""
from pathlib import Path
from datetime import datetime, timezone
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
import urllib.error
import webbrowser
from reliability import VERSION, PRODUCT, settings, verify_frontend
from hotel_data_audit import audit_database

ROOT=Path(__file__).resolve().parent
FLAG=ROOT/'hotel-update.flag'


def write_status(path, data):
    """Replace a small status file atomically so the web server never reads half JSON."""
    path=Path(path);temp=path.with_name(path.name+'.tmp')
    temp.write_text(json.dumps(data,separators=(',',':')),encoding='utf-8')
    os.replace(temp,path)


def prune_automatic_backups(folder, keep_recent=48, keep_daily=30):
    """Bound automatic backup growth while keeping recent and daily recovery points."""
    files=sorted(Path(folder).glob('hotel-*.db'),key=lambda p:p.stat().st_mtime,reverse=True)
    keep=set(files[:keep_recent]);daily=set()
    for path in files[keep_recent:]:
        day=datetime.fromtimestamp(path.stat().st_mtime,timezone.utc).date().isoformat()
        if day not in daily and len(daily)<keep_daily:
            daily.add(day);keep.add(path)
    removed=0
    for path in files:
        if path not in keep:
            path.unlink();removed+=1
    return removed


def run_data_audit(root=ROOT):
    """Run the existing read-only business consistency audit and publish only its summary."""
    status_path=Path(root)/'audit-status.json'
    try:
        report=audit_database(Path(root)/'hotel.db')
        status={'ok':report['status']=='OK','status':report['status'],'checked_at':datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'issues':len(report.get('issues',[])),'sections':len(report.get('sections',[]))}
        if report.get('error'):status['error']='Data consistency audit could not complete.'
        write_status(status_path,status)
        print(f"Data consistency audit: {status['status']} ({status['issues']} finding(s)).",flush=True)
        return status
    except Exception:
        status={'ok':False,'status':'ERROR','checked_at':datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'issues':0,'sections':0,'error':'Data consistency audit could not complete.'}
        write_status(status_path,status)
        print('Data consistency audit could not complete. Manager warning enabled.',flush=True)
        return status


def lock_launcher():
    f=(ROOT/'hotel-launcher.lock').open('a+b')
    f.seek(0)
    if not f.read(1):f.write(b'0');f.flush()
    f.seek(0)
    try:
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        return f
    except OSError:f.close();return None


def probe(port):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=2) as r:return json.load(r)
    except (OSError,ValueError):return None


def backup_database(root=ROOT):
    from recovery_store import local_backup,start_job
    dest=local_backup(root)
    # The second copy runs out of process so a disconnected drive cannot stop POS.
    try:start_job(root,dest)
    except Exception as e:print('Second-copy worker could not start: '+str(e),flush=True)
    print('Verified local backup saved.',flush=True)
    return dest


def main():
    config=settings(ROOT);port=int(config['port'] if (ROOT/'DEMO-MODE.json').exists() else os.environ.get('HOTEL_PORT',config['port']));url=f'http://localhost:{port}/?v={VERSION}'
    if FLAG.exists():raise SystemExit('An update is in progress or was interrupted. Run INSTALL-UPDATE.cmd again to finish safely.')
    verify_frontend(ROOT)
    existing=probe(port)
    if existing:
        if existing.get('product')==PRODUCT and existing.get('install_id')==config['install_id'] and existing.get('version')==VERSION and existing.get('healthy'):
            webbrowser.open(url);print('Hotel app is already running. Use your personal Login ID and PIN.');
            if not existing.get('supervised'):print('This server was started manually. Automatic restart/backups require Start Hotel.cmd after stopping the manual server.')
            return
        raise SystemExit(f'Port {port} belongs to a different or older app. Run the verified updater; do not start another copy.')
    lock=lock_launcher()
    if lock is None:
        for _ in range(20):
            ready=probe(port)
            if ready and ready.get('install_id')==config['install_id'] and ready.get('version')==VERSION and ready.get('healthy'):
                webbrowser.open(url);return
            time.sleep(.5)
        raise SystemExit('Another launcher is starting. Check its window; a second server was not started.')
    env=os.environ.copy();env['HOTEL_PORT']=str(port);env['HOTEL_SUPERVISED']='1'
    env.setdefault('HOTEL_MANAGER_PIN','211874') # First migration only; saved account PINs take precedence.
    failures=0;child=None;next_backup=time.monotonic()+300;next_audit=time.monotonic()+21600
    try:
        try:backup_database()
        except Exception as e:raise RuntimeError('Backup failed. Server not started. Check disk/folder permissions and try again.') from e
        run_data_audit()
        while not FLAG.exists():
            child=subprocess.Popen([sys.executable,str(ROOT/'app.py')],cwd=ROOT,env=env)
            ready=None
            for _ in range(40):
                if FLAG.exists() or child.poll() is not None:break
                ready=probe(port)
                if ready and ready.get('product')==PRODUCT and ready.get('version')==VERSION and ready.get('install_id')==config['install_id'] and ready.get('healthy'):break
                time.sleep(.25)
            if not ready or not ready.get('healthy') or ready.get('product')!=PRODUCT or ready.get('version')!=VERSION or ready.get('install_id')!=config['install_id']:
                if child.poll() is None:child.terminate();child.wait(timeout=10)
                failures+=1
                if failures>=3:raise RuntimeError('Server failed its startup health check three times. Check the errors above; no new server was opened.')
                if FLAG.exists():break
                time.sleep(2);continue
            if failures==0:webbrowser.open(url)
            print(f'Hotel v{VERSION} healthy. Keep this window open. Ctrl+C stops the app.',flush=True)
            started=time.monotonic()
            while child.poll() is None and not FLAG.exists():
                if time.monotonic()>=next_backup:
                    try:backup_database()
                    except Exception:print('Automatic backup failed. Check disk/folder permissions.',flush=True)
                    next_backup=time.monotonic()+300
                if time.monotonic()>=next_audit:
                    run_data_audit();next_audit=time.monotonic()+21600
                time.sleep(1)
            if FLAG.exists():break
            if child.returncode==0:break
            failures=1 if time.monotonic()-started>=60 else failures+1
            if failures>=3:raise RuntimeError('Server crashed repeatedly. Check the errors above; automatic restarts stopped.')
            print('Server stopped unexpectedly; restarting the SAME installation...',flush=True);time.sleep(2)
    except KeyboardInterrupt:print('\nStopping hotel app...',flush=True)
    finally:
        if child and child.poll() is None:
            child.terminate()
            try:child.wait(timeout=10)
            except subprocess.TimeoutExpired:child.kill();child.wait()
        lock.close()


if __name__=='__main__':
    try:main()
    except Exception as e:print('STARTUP FAILED:',e);sys.exit(1)
