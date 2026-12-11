#!/usr/bin/env python3
"""Stage and activate the QR release on the existing single-restaurant Linux deployment."""
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import py_compile
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

PACKAGE = Path(__file__).resolve().parent
PREFIX = Path('/opt/restaurant-pos')
DATA = Path('/var/lib/restaurant-pos')
CURRENT = PREFIX/'current'
PYTHON = PREFIX/'venv/bin/python'
ENV_FILE = Path('/etc/restaurant-pos/restaurant-pos.env')
BACKUP_ROOT = Path('/root/restaurant-pos-qr-update-backups')


def check_files(app, manifest):
    for name, digest in manifest['files'].items():
        target = app/name
        if Path(name).is_absolute() or '..' in Path(name).parts or not target.is_file():
            raise RuntimeError('Missing or invalid release file: '+name)
        if hashlib.sha256(target.read_bytes()).hexdigest()!=digest:
            raise RuntimeError('Unsupported or changed application file: '+name+'. Update stopped before activation.')


def run(command, timeout=180, env=None):
    subprocess.run([str(x) for x in command], check=True, timeout=timeout, env=env)


def service(action, name):
    run(['systemctl',action,name])


def active(name):
    return subprocess.run(['systemctl','is-active','--quiet',name],check=False).returncode==0


def read_environment(path):
    values={}
    for line in path.read_text().splitlines():
        line=line.strip()
        if line and not line.startswith('#') and '=' in line:
            key,value=line.split('=',1)
            values[key]=value.strip().strip('\"\'')
    return values


def switch_release(target):
    temporary=PREFIX/'current-qr-switch'
    if temporary.exists() or temporary.is_symlink():
        temporary.unlink()
    temporary.symlink_to(target, target_is_directory=True)
    os.replace(temporary,CURRENT)


def main():
    if os.geteuid()!=0:
        raise RuntimeError('Run with sudo or in the existing root SSH session.')
    if not CURRENT.is_symlink() or not (DATA/'hotel.db').is_file() or not PYTHON.is_file():
        raise RuntimeError('Expected single-restaurant production installation was not found.')
    old=CURRENT.resolve()
    base=json.loads((PACKAGE/'update/supported-base.json').read_text())
    candidate=json.loads((PACKAGE/'app/release.json').read_text())
    check_files(PACKAGE/'app',candidate)
    current=json.loads((old/'app/release.json').read_text())
    if current['files']==candidate['files']:
        check_files(old/'app',candidate)
        print('QR update is already installed. Open /qr-staff after signing in.')
        return
    qr_base=json.loads((PACKAGE/'update/supported-qr-v1.json').read_text())
    if current['files'] not in (base['files'],qr_base['files']):
        raise RuntimeError('The live release differs from the supported production build. Preserve its changes and review the update first.')
    check_files(old/'app',current)
    settings=read_environment(ENV_FILE)
    if settings.get('HOTEL_DATA_DIR')!=str(DATA) or not settings.get('HOTEL_PUBLIC_ORIGIN'):
        raise RuntimeError('Review live data directory and HTTPS origin before updating.')
    if not active('restaurant-pos.service'):
        raise RuntimeError('The POS service must be healthy before updating.')
    # Add only the new pure-Python QR dependency to the existing managed environment.
    run([PYTHON,'-m','pip','install','qrcode==8.2'])
    run([PYTHON,'-m','pip','check'])
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'-'+str(os.getpid())
    staged=PREFIX/'releases'/('qr-'+stamp)
    staged.mkdir(parents=True)
    shutil.copytree(PACKAGE/'app',staged/'app',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    check_files(staged/'app',candidate)
    for source in (staged/'app').glob('*.py'):
        py_compile.compile(str(source),doraise=True)
    # Exercise additive schema initialization on a consistent clone first.
    with tempfile.TemporaryDirectory(prefix='pos-qr-migration-') as temporary:
        trial=Path(temporary)
        with closing(sqlite3.connect(DATA/'hotel.db')) as source, closing(sqlite3.connect(trial/'hotel.db')) as destination:
            source.backup(destination)
        shutil.copy2(DATA/'hotel-settings.json',trial/'hotel-settings.json')
        env=dict(os.environ,**settings)
        env['HOTEL_DATA_DIR']=str(trial)
        run([PYTHON,'-c','import app; app.init(); print("Trial QR schema migration passed")'],env={**env,'PYTHONPATH':str(staged/'app')})
    timer_was_active=active('restaurant-pos-backup.timer')
    switched=False
    stopped=False
    try:
        if timer_was_active:
            service('stop','restaurant-pos-backup.timer')
        service('start','restaurant-pos-backup.service')
        service('stop','restaurant-pos.service')
        stopped=True
        backup=BACKUP_ROOT/stamp
        backup.mkdir(parents=True,mode=0o700)
        with closing(sqlite3.connect(DATA/'hotel.db')) as source, closing(sqlite3.connect(backup/'hotel.db')) as destination:
            source.backup(destination)
        shutil.copy2(ENV_FILE,backup/'restaurant-pos.env')
        (backup/'previous-release.txt').write_text(str(old)+'\n')
        switch_release(staged)
        switched=True
        service('start','restaurant-pos.service')
        origin=settings['HOTEL_PUBLIC_ORIGIN']
        from urllib.parse import urlsplit
        request=urllib.request.Request('http://127.0.0.1:8030/api/health',headers={'Host':urlsplit(origin).netloc})
        for attempt in range(30):
            try:
                with urllib.request.urlopen(request,timeout=5) as response:
                    health=json.load(response)
                if health.get('healthy') and health.get('qr_ordering_v2'):
                    break
            except (OSError,ValueError):
                pass
            time.sleep(1)
        else:
            raise RuntimeError('Updated POS health did not pass.')
        service('start','restaurant-pos-backup.service')
        print('INSTALLED: QR workflow repair installed. Existing QR settings and printed table links were preserved.')
        print('Open '+origin+'/qr-staff after signing in.')
        print('Database, manager PIN, menu and environment were preserved.')
        print('Previous code: '+str(old))
        print('Private pre-update snapshot: '+str(backup))
    except BaseException:
        if switched:
            service('stop','restaurant-pos.service')
            switch_release(old)
        if stopped:
            service('start','restaurant-pos.service')
        print('Activation failed. Previous code was restored; live database was retained. Review the error before retrying.',file=sys.stderr)
        raise
    finally:
        if timer_was_active:
            service('start','restaurant-pos-backup.timer')


if __name__=='__main__':
    try:
        with open('/run/restaurant-pos-qr-update.lock','w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            main()
    except Exception as error:
        print('UPDATE STOPPED: '+str(error),file=sys.stderr)
        sys.exit(1)
