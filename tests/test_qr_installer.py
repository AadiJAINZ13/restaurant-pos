"""Installer staging/rollback checks with simulated systemd, no VPS access."""
from contextlib import contextmanager
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]


def module():
    spec=importlib.util.spec_from_file_location('installer',PACKAGE/'install_qr_update.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def main(root):
    # Reconstruct the known supported baseline from the installer reference.
    original_zip=PACKAGE/'tests'/'supported-production.zip'
    if not original_zip.is_file():
        raise RuntimeError('Pass the original production ZIP as argv[1] to run this isolated installer test.')
    import zipfile
    with zipfile.ZipFile(original_zip) as z:z.extractall(root/'baseline')
    m=module();m.PREFIX=root/'opt';m.DATA=root/'data';m.CURRENT=m.PREFIX/'current';m.PYTHON=Path(sys.executable);m.ENV_FILE=root/'restaurant-pos.env';m.BACKUP_ROOT=root/'private-backups'
    m.PREFIX.mkdir();old=m.PREFIX/'releases/old';old.parent.mkdir();shutil.copytree(root/'baseline/3-Moms-Kitchen-Production',old);m.CURRENT.symlink_to(old)
    subprocess.run([sys.executable,str(old/'app/server_admin.py'),'init','--data',str(m.DATA)],input='48392751\n48392751\n',text=True,check=True,capture_output=True)
    m.ENV_FILE.write_text('HOTEL_DATA_DIR='+str(m.DATA)+'\nHOTEL_PUBLIC_ORIGIN=https://preserved.invalid\nHOTEL_BACKUP_REMOTE=private:unchanged\n')
    expected_env=m.ENV_FILE.read_bytes();expected_settings=(m.DATA/'hotel-settings.json').read_bytes()
    with sqlite3.connect(m.DATA/'hotel.db') as db:
        db.execute("INSERT INTO menu(name,category,price_paise) VALUES('Preserved dish','Main',12300)")
        expected_account=db.execute('SELECT username,pin_hash FROM staff_accounts').fetchall()
    calls=[];real_run=m.run
    def run(cmd,timeout=180,env=None):
        if '-m' in cmd and 'pip' in cmd:
            return
        real_run(cmd,timeout,env)
    def service(action,name):calls.append((action,name))
    @contextmanager
    def mocks(service_fn=service,health=True):
        with patch.object(m.os,'geteuid',return_value=0),patch.object(m,'run',side_effect=run),patch.object(m,'active',return_value=True),patch.object(m,'service',side_effect=service_fn),patch.object(m.urllib.request,'urlopen',side_effect=lambda *a,**kw:io.BytesIO(json.dumps({'healthy':health,'qr_ordering_v1':health,'qr_ordering_v2':health}).encode())),patch.object(m.time,'sleep'):
            yield
    with mocks():m.main()
    assert m.CURRENT.resolve()!=old
    assert m.ENV_FILE.read_bytes()==expected_env and (m.DATA/'hotel-settings.json').read_bytes()==expected_settings
    with sqlite3.connect(m.DATA/'hotel.db') as db:
        assert db.execute('SELECT name,price_paise FROM menu').fetchall()==[('Preserved dish',12300)]
        assert db.execute('SELECT username,pin_hash FROM staff_accounts').fetchall()==expected_account
    before=m.CURRENT.resolve()
    with mocks():m.main()
    assert m.CURRENT.resolve()==before
    print('PASS: supported release staged, clone migration, environment/menu/PIN preservation and repeat install',flush=True)
    m.switch_release(old)
    def failure(action,name):
        service(action,name)
        if action=='start' and name=='restaurant-pos.service' and m.CURRENT.resolve()!=old:
            raise RuntimeError('Simulated activation failure')
    try:
        with mocks(failure):m.main()
    except RuntimeError as e:assert 'Simulated' in str(e)
    else:raise AssertionError('Activation should have failed')
    assert m.CURRENT.resolve()==old and m.ENV_FILE.read_bytes()==expected_env
    assert calls[-1]==('start','restaurant-pos-backup.timer')
    print('PASS: activation failure returns to previous release, restarts timer and retains live data',flush=True)
    (old/'app/app.py').write_text('# unexpected customized code')
    try:
        with mocks():m.main()
    except RuntimeError as e:assert 'changed application file' in str(e)
    else:raise AssertionError('Unknown source should be rejected')
    assert m.CURRENT.resolve()==old
    print('PASS: unrecognized live source rejected before switching code',flush=True)


if __name__=='__main__':
    if len(sys.argv)>1:
        shutil.copyfile(sys.argv[1],PACKAGE/'tests/supported-production.zip')
    try:
        with tempfile.TemporaryDirectory(prefix='qr-installer-') as directory:main(Path(directory))
    finally:
        (PACKAGE/'tests/supported-production.zip').unlink(missing_ok=True)
