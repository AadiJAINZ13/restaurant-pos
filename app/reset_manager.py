"""Local-PC recovery for a forgotten manager PIN; never accepts PINs as CLI arguments."""
import argparse
from contextlib import closing
import getpass
from pathlib import Path
import sqlite3

from access import validate_pin, pin_hash, audit
from run_hotel import backup_database


def reset_manager(root, username, pin):
    root = Path(root)
    validate_pin(pin, ValueError)
    if not (root / 'hotel.db').is_file():
        raise ValueError('Existing hotel.db not found. No changes made.')
    with closing(sqlite3.connect(root / 'hotel.db', timeout=15)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM staff_accounts WHERE username=? AND role='manager'", (username.strip().lower(),)).fetchone()
        if not row:
            raise ValueError('That manager Login ID does not exist. No changes made.')
    digest = pin_hash(pin)
    backup_database(root)
    with closing(sqlite3.connect(root / 'hotel.db', timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        # Recheck role after the lock, in case another manager edited the account.
        row = db.execute("SELECT * FROM staff_accounts WHERE username=? AND role='manager'", (username.strip().lower(),)).fetchone()
        if not row:
            raise ValueError('Manager account changed. No changes made.')
        db.execute('UPDATE staff_accounts SET pin_hash=?,enabled=1,must_change=0,revision=revision+1 WHERE id=?', (digest, row['id']))
        db.execute('DELETE FROM staff_sessions WHERE account_id=?', (row['id'],))
        # An offline operator can recover from rate limiting as well as a lost PIN.
        db.execute('DELETE FROM login_limits')
        audit(db, {'id': None, 'name': 'Local PC administrator', 'role': 'local-admin'},
              'local_manager_pin_recovery', {'account_id': row['id'], 'login_id': row['username']})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Run only on the hotel PC when a manager has forgotten their PIN.')
    parser.add_argument('--username', default='manager')
    args = parser.parse_args()
    try:
        pin = getpass.getpass('New manager PIN (8-12 digits, hidden): ')
        if pin != getpass.getpass('Repeat new manager PIN: '):
            raise ValueError('PINs do not match. No changes made.')
        reset_manager(Path(__file__).resolve().parent, args.username, pin)
        print('Manager PIN updated. Previous sessions revoked. Use the new PIN to sign in.')
    except Exception as err:
        raise SystemExit(str(err))
