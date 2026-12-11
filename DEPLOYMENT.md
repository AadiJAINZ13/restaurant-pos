# 3 Mom’s Kitchen POS deployment

This package targets one restaurant on Ubuntu 24.04 LTS. Uvicorn runs on `127.0.0.1:8030`, Caddy serves the public HTTPS URL, and systemd starts the app and backups. The SQLite database and server configuration live outside the release directory. The package contains app files and assets from the workspace build with cashier, mobile, sound and online sales updates.

| Path | Contents |
| --- | --- |
| `/opt/restaurant-pos/current/app` | Release selected for startup |
| `/var/lib/restaurant-pos` | SQLite database, terminal settings and backup status |
| `/var/lib/restaurant-pos-ops` | Encrypted backup staging and optional rclone config |
| `/etc/restaurant-pos/restaurant-pos.env` | Exact public HTTPS origin, data path and backup destination |

## 1. VPS and domain

Provision Ubuntu 24.04 LTS, connect by SSH key and use a sudo administrator account. Point the restaurant subdomain’s A record at the VPS IPv4 address. Add an AAAA record only if the same service is configured on IPv6. If the DNS service has a proxy toggle, set the record to DNS only for this Caddy configuration. Permit SSH from your admin network and HTTP/HTTPS on ports 80 and 443. Keep port 8030 private. Keep an existing SSH session open while adjusting access.

Install the VPS packages from the Ubuntu package manager. If Caddy is unavailable in the package list, follow its official install instructions. The deployment uses its packaged `caddy` service.

```bash
sudo apt update
sudo apt install python3-venv unzip curl caddy rclone
```

[Caddy installation](https://caddyserver.com/docs/install) · [Automatic HTTPS](https://caddyserver.com/docs/automatic-https)

## 2. Install the release

Upload and extract the ZIP with SFTP or SCP. In the extracted folder run the following commands for the first installation on a fresh server.

```bash
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin restaurant-pos
sudo install -d -m 755 /opt/restaurant-pos/releases/first
sudo cp -R app /opt/restaurant-pos/releases/first/
sudo ln -s /opt/restaurant-pos/releases/first /opt/restaurant-pos/current
sudo python3 -m venv /opt/restaurant-pos/venv
sudo /opt/restaurant-pos/venv/bin/python -m pip install -r requirements.txt
sudo /opt/restaurant-pos/venv/bin/python -m pip check
sudo install -d -m 750 /etc/restaurant-pos
sudo install -d -m 750 -o restaurant-pos -g restaurant-pos /var/lib/restaurant-pos-ops
sudo install -m 640 deploy/restaurant-pos.env.example /etc/restaurant-pos/restaurant-pos.env
sudoedit /etc/restaurant-pos/restaurant-pos.env
```

Replace `https://pos.yourdomain.example` with the exact public URL, including `https://`. Use that same hostname in Caddy. Keep the release and virtual environment owned by the server administrator. The service user needs write access only to the two `/var/lib` folders.

## 3. Choose fresh setup or existing records

**Fresh restaurant.** Run the command and enter a private manager PIN twice at the hidden prompt. The new database starts with an empty menu and billing tax mode off, ready for the manager to configure.

```bash
sudo /opt/restaurant-pos/venv/bin/python /opt/restaurant-pos/current/app/server_admin.py \
  init --data /var/lib/restaurant-pos --port 8030
```

**Existing records.** First practice on a separate test install using a recent encrypted backup. At final cutover, pause billing on the old instance, take the final verified backup, and transfer the `.hbackup` and matching `.happbackup` together. Transfer the recovery key separately through a private channel. Use the actual archive filename with this command in place of `hotel-backup.hbackup`. The restore creates a new directory and clears old sessions. Existing staff sign in again with their PINs. Complete any pending first-manager PIN setup on Windows before exporting the final backup.

```bash
sudo /opt/restaurant-pos/venv/bin/python /opt/restaurant-pos/current/app/server_admin.py \
  restore --data /var/lib/restaurant-pos --port 8030 \
  --archive /root/migration/hotel-backup.hbackup --key /root/migration/recovery.hotelkey
```

Compare the restored totals with the old POS before releasing the new link. Demo archives flagged by the app are refused by the Linux restore command. For an archive containing sample orders without a demo flag, create a fresh restaurant instead of migrating those records.

After **one** of the two choices, configure encrypted copies and hand the data folder to the service user.

```bash
sudo /opt/restaurant-pos/venv/bin/python /opt/restaurant-pos/current/app/server_admin.py \
  backup-setup --data /var/lib/restaurant-pos --spool /var/lib/restaurant-pos-ops/spool \
  --key /root/restaurant-pos-recovery.hotelkey
sudo chown -R restaurant-pos:restaurant-pos /var/lib/restaurant-pos /var/lib/restaurant-pos-ops
```

Save the exported key in a separate secure place where it remains available if this VPS is lost. Keep the key with the owner or a designated trusted restaurant administrator.

## 4. Start the app and set up HTTPS

```bash
sudo install -m 644 deploy/restaurant-pos.service /etc/systemd/system/
sudo install -m 644 deploy/restaurant-pos-backup.service /etc/systemd/system/
sudo install -m 644 deploy/restaurant-pos-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now restaurant-pos.service restaurant-pos-backup.timer
sudo systemctl start restaurant-pos-backup.service
sudo systemctl status restaurant-pos.service --no-pager
```

Put the site block from `deploy/Caddyfile.example` in `/etc/caddy/Caddyfile` and replace the hostname. Preserve any other sites that already use this Caddy instance. Validate and reload.

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
curl -fsS https://pos.yourdomain.example/readyz
```

Expect `ok`. In the browser, sign in and check manager and staff permissions. Kitchen and Sales streams use the same HTTPS hostname. If the app reports Invalid origin, compare the exact hostname used by the browser, Caddy and `HOTEL_PUBLIC_ORIGIN`.

## 5. Verify off-server copies

Create a private storage destination on a different system. Configure its rclone remote on the VPS using `sudo -u restaurant-pos rclone --config /var/lib/restaurant-pos-ops/rclone.conf config`. Make the config file private. Enable `HOTEL_RCLONE_CONFIG` and set `HOTEL_BACKUP_REMOTE` in the environment file to your chosen remote and path. Choose a provider retention rule according to how long you need backups. The job copies files without deleting remote history.

```bash
sudo systemctl restart restaurant-pos.service
sudo systemctl start restaurant-pos-backup.service
sudo systemctl list-timers restaurant-pos-backup.timer
sudo journalctl -u restaurant-pos-backup.service -n 30 --no-pager
```

The job runs every five minutes. It makes a verified SQLite snapshot, writes an encrypted database archive and app bundle, uploads them and checks the uploaded bytes. In **Backup & Recovery**, look for **Off-server copy verified**, then test a download and restore into a new folder with the exported key. Track the age of the last verified off-server copy. A scheduled backup can fail or take time, so the age can exceed five minutes. Keep the VPS backup as an additional recovery option.

## 6. Sign off and hand over

1. Check the manager’s menu, tables, staff permissions, restaurant details, prices and billing configuration against the outlet’s records. Use a staging copy for test bills.
2. Test Wi-Fi and mobile data, waiter → kitchen → ready → serve → cashier, split payment, dues, parcel, manual platform orders and Live Sales. Enable and test sound on each service device. Print a small bill using the cashier browser and its physical printer.
3. Restart the app and reboot a staging VPS. Confirm health, reconnecting live screens, saved records and resuming backups. Configure an external uptime check for `/readyz` and someone to receive downtime and backup failure notices. Until monitoring is connected, use `systemctl` and `journalctl` to check the services.
4. Cut over at a quiet time. Freeze billing on the old copy, verify the final migration, give staff the HTTPS URL, and run the first shift with support available. Keep one live database taking new bills.
5. For updates, test against a restored copy, make a verified backup, install code under a new release folder, point `current` at the new code and restart. Check health and cash totals before reopening. Switch code back only if the database schema is compatible. If live bills have already been entered, pause new writes and reconcile them before restoring any earlier database snapshot.

The supplied units cover one restaurant. Before expanding, run a concurrent rush-hour trial and configure separate service users, data directories, ports, hostnames and backup locations. The same VPS can fail for every outlet hosted on it.

## Run the included test on Linux

From the extracted package with `rclone` installed and a Python environment containing `requirements.txt`, run `python tests/test_production.py`. It builds synthetic data, uses a loopback connection with the configured host, and tests transfer into a separate temporary directory using rclone's local backend. It requires zero VPS or cloud credentials.
