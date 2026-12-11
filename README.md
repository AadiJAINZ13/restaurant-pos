# Restaurant POS

Restaurant management application with table service, kitchen preparation, individual dish handover, billing, payment records, customer dues and manager reports. Includes QR table ordering with waiter approval and customer order/receipt views.

This source matches the QR Repair v2 package. Keep this repository private. No live customer database, staff PIN database, recovery key or actual environment configuration is included. Test PINs in the test suite belong only to temporary synthetic fixtures.

## Start here

- [QR update and operating guide](QR-START-HERE.md)
- [Deployment guide](DEPLOYMENT.md)
- [Audit, test coverage and known limitations](QR-AUDIT-AND-TESTS.md)
- [Current QR validation](QR-VALIDATION.md)

## Layout

- `app/`: Python backend, HTML/JavaScript frontend and static assets.
- `deploy/`: Linux services and example environment/reverse-proxy configuration.
- `tests/`: isolated HTTP, browser, backup and installer checks.
- `update/`: known production/QR-v1 release manifests used by the guarded updater.
- `install_qr_update.py`: validates, stages and activates the update on the documented existing installation.

The live database belongs outside the code tree. Use deployment instructions to initialize an installation and set its own manager PIN privately. Publishing code here does not deploy or alter the running VPS.

## Validation

With dependencies installed in an isolated Python environment:

```bash
python tests/test_qr_ordering.py
python tests/test_production.py
python app/hotel_terminal_test.py
```

The browser suite additionally requires Playwright and Chromium; set `CHROMIUM_PATH` to its executable if needed. Installer tests require the original supported ZIP as their argument and simulate systemd actions. Never point tests at a live customer database.

Source file integrity is checked through `app/release.json`. After intentional application changes, regenerate the relevant SHA-256 hashes before release validation. Preserve current manifests as upgrade baselines rather than editing their historical hashes.

## Current boundaries

A real-device/printer pilot, peak-load verification and automatic off-server backup/restore acceptance remain necessary. Customer online payment collection is not implemented; staff record actual Cash/UPI/Card receipts. See the audit for full scope. Keep third-party licenses and asset rights under review before commercial distribution.
