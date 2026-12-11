"""Send verified encrypted archives to a separately configured rclone remote."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import recovery_store as store


def upload(data, archive, remote):
    if remote.startswith('-') or ':' not in remote:
        raise ValueError('Specify an rclone destination like storage:restaurant-backups.')
    key = store.key_for(data)
    metadata, _ = store.decode_archive(archive, key)
    remote = remote.rstrip('/') + '/' + archive.parent.name
    command = ['rclone']
    config = os.environ.get('HOTEL_RCLONE_CONFIG')
    if config:
        command += ['--config', config]
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8') as selected:
        selected.write(archive.name + '\n' + metadata['app_bundle'] + '\n')
        selected.flush()
        args = [str(archive.parent), remote, '--files-from-raw', selected.name, '--retries', '1']
        subprocess.run([*command, 'copy', *args, '--immutable'], check=True, timeout=50)
        subprocess.run([*command, 'check', *args, '--one-way', '--download'], check=True, timeout=50)
    status_path = Path(data) / 'backup-copy-status.json'
    status = store.read(status_path)
    store.write(status_path, {**status, 'sync_verified': True, 'remote_verified_at': store.now()})
