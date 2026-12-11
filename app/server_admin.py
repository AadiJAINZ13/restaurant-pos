"""Initialize a new restaurant, configure backups, or restore into a new folder."""
import argparse
from contextlib import closing
from getpass import getpass
import json
import os
from pathlib import Path
import shutil
import tempfile

import recovery_store as store


def new_data(target, prepare):
    if target.exists():
        raise ValueError('Choose a new data path. Existing restaurant data cannot be replaced.')
    stage = Path(tempfile.mkdtemp(prefix='.restaurant-', dir=target.parent))
    try:
        prepare(stage)
        # mkdir reserves the destination so concurrent operations cannot replace it.
        target.mkdir(mode=0o700)
        try:
            os.replace(stage, target)
        except Exception:
            target.rmdir()
            raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def initialize(target, port):
    from access import audit, validate_pin
    pin = validate_pin(getpass('New manager PIN (8–12 digits): '), ValueError)
    if pin != getpass('Repeat manager PIN: '):
        raise ValueError('Repeat the same PIN.')

    def prepare(stage):
        os.environ['HOTEL_DATA_DIR'] = str(stage)
        os.environ['HOTEL_PUBLIC_ORIGIN'] = 'https://setup.invalid'
        os.environ['HOTEL_MANAGER_PIN'] = pin
        import app
        import billing
        billing.DEFAULT.update(mode='off', enabled=False)
        app.verify_frontend(app.ROOT)
        app.init()
        settings = {**app.SETTINGS, 'port': port}
        store.write(stage / 'hotel-settings.json', settings)
        with closing(app.connect()) as db, db:
            db.execute("UPDATE staff_accounts SET must_change=0 WHERE username='manager'")
            audit(db, {'id': None, 'name': 'Linux administrator', 'role': 'local-admin'}, 'initial_manager_pin_set')
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('New database integrity check failed.')

    new_data(target, prepare)
    print('Restaurant created. Sign in as manager with the PIN you just set.')


def restore(target, port, archive, key_file):
    key = json.loads(key_file.read_text(encoding='utf-8'))['key'].encode('ascii')

    def prepare(stage):
        from reliability import verify_frontend
        parent = stage / 'verified'
        summary = store.restore_new(archive, key, parent, port)
        if (parent / 'DEMO-MODE.json').exists():
            raise ValueError('This archive contains demo data. Choose a live backup.')
        verify_frontend(parent)
        for filename in ('hotel.db', 'hotel-settings.json', 'RESTORE-REPORT.json'):
            os.replace(parent / filename, stage / filename)
        shutil.rmtree(parent)
        print('Verified restored counts:', json.dumps(summary))

    new_data(target, prepare)
    print('Restored into a new data folder. Sign in again using existing account PINs.')


def configure(target, spool, key_file):
    from cryptography.fernet import Fernet
    if not (target / 'hotel.db').is_file():
        raise ValueError('Initialize or restore the restaurant first.')
    if target == spool or target in spool.parents:
        raise ValueError('Use a separate encrypted backup folder.')
    if key_file.is_relative_to(target) or key_file.is_relative_to(spool):
        raise ValueError('Keep the recovery key outside the data and backup folders.')
    if key_file.exists():
        raise ValueError('Choose a new recovery key output file.')
    spool.mkdir(parents=True, mode=0o700, exist_ok=True)
    key = store.key_for(target) if (target / 'recovery-key.dat').exists() else Fernet.generate_key()
    with _private_file(key_file) as output:
        json.dump({'format': 1, 'product': store.PRODUCT, 'key': key.decode('ascii')}, output)
    store.save_key(target, key)
    store.write(target / 'backup-config.json', {'destination': str(spool), 'kind': 'folder'})
    print('Encrypted backup configured. Store the exported key separately from the backup files.')


def _private_file(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('init', 'restore', 'backup-setup'):
        action = sub.add_parser(command)
        action.add_argument('--data', required=True, type=lambda p: Path(p).absolute())
        if command != 'backup-setup':
            action.add_argument('--port', type=int, default=8030)
        if command == 'restore':
            action.add_argument('--archive', type=Path, required=True)
        if command == 'backup-setup':
            action.add_argument('--spool', required=True, type=lambda p: Path(p).resolve())
        if command != 'init':
            action.add_argument('--key', required=True, type=lambda p: Path(p).resolve())
    args = parser.parse_args()
    if hasattr(args, 'port') and not 1024 <= args.port <= 65535:
        parser.error('Port must be between 1024 and 65535.')
    try:
        if args.command == 'init':
            initialize(args.data, args.port)
        elif args.command == 'restore':
            restore(args.data, args.port, args.archive, args.key)
        else:
            configure(args.data.resolve(), args.spool, args.key)
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
