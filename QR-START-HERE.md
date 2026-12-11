# QR workflow repair v2 — 10 December 2026

This replaces QR v1, preserving the live menu, bills, staff PINs, existing printed QR links and QR enable setting. It supports the original production build and the delivered QR-v1 build. It has not been installed on your VPS by this chat.

## Install while the restaurant is idle

Save 3-Moms-Kitchen-QR-Repair-v2.zip in Windows Downloads. In a NEW LOCAL PowerShell terminal:

```powershell
scp "$env:USERPROFILE\Downloads\3-Moms-Kitchen-QR-Repair-v2.zip" root@200.97.179.30:/root/
ssh root@200.97.179.30
```

In the root SSH terminal:

```bash
mkdir -p /root/pos-qr-repair-20261210 &&
unzip -q -o /root/3-Moms-Kitchen-QR-Repair-v2.zip -d /root/pos-qr-repair-20261210 &&
python3 /root/pos-qr-repair-20261210/3-Moms-Kitchen-Production/install_qr_update.py
```

The updater checks all known source hashes, tries migration on a database clone, invokes the existing encrypted backup and takes a private snapshot. It briefly restarts the application. Failed activation switches back to the previous application code without overwriting the live database. If it reports changed/unsupported source, STOP; do not force-copy files. The updater prints the snapshot and previous release paths. These are server-local backups, not off-server backups.

## First live check

1. Sign in at https://200-97-179-30.sslip.io/ with the existing staff PIN, then hard-refresh (Ctrl+Shift+R).
2. Open QR table service from the POS, or https://200-97-179-30.sslip.io/qr-staff. A missing/expired login now shows sign-in guidance.
3. Enable QR ordering if it is off. Register each actual table once. Already registered tables and printed QR links are preserved; do not replace them unnecessarily.
4. Start the seated table's session with guest count. Give its CURRENT six-digit code to the party; 123456 is not a default code. The customer can browse and build a cart before joining; the cart is kept on the first join.
5. Customer: scan the printed QR → browse/search menu → enter the code → add dishes/notes → Review order → Send to waiter.
6. Waiter: QR requests → check table, dish and quantity → Accept & send to kitchen. Pending requests never go straight to the kitchen.
7. Use the header links to open the existing Kitchen and Ready & Served screens. Prepare → dish ready → Accept dish. The customer's My orders tab shows updates.
8. Customer's Bill tab → Request bill. Staff finalizes the bill and records actual payments in the existing Billing screen. Customer sees final invoice, payment methods and refunds if recorded; Print / Save PDF is available. This does not collect online payments.
9. Existing Tables screen: Customer left → Mark clean. Start a new QR session for the next party. An old party can only see its own receipt, for a limited period (session expiry plus 24 hours).

Pilot on two tables with real customer and waiter phones before broad use. Test a second party, rejection, an unavailable item, split payment and a brief network interruption. Compare the bill number, total and actual payment with the POS. Do not call the product fully sale-ready until the real-device pilot and off-server backup/restore work are complete.

## Recovery and boundaries

- Drafts and uncertain submissions are saved in that browser tab. After interrupted confirmation use Retry same request or Check request status; don't clear browser storage while an action is uncertain.
- A table code is a shared party access code, not a manager PIN. Every guest with the current code can see that party's orders and bill.
- Sessions last six hours. Staff can start a new QR session on the open party visit after expiry. Existing accepted food remains in the POS.
- Closing QR ordering does not cancel already accepted food. A bill request pauses new guest requests; staff can reopen ordering.
- Prices and availability are checked on submission and again on approval. Refreshing the customer menu updates draft prices for review; unavailable rows must be removed before submission.
- Restore revokes guest session credentials and disables QR ordering; re-enable and start fresh sessions. Existing static table QR links are retained.
- Internet/VPS availability is required. Cloud/off-server backup, permanent domain, physical QR scan/printing and restaurant peak-load verification remain deployment tasks.
- See QR-AUDIT-AND-TESTS.md for actual test coverage and remaining gaps. There is no claim of zero defects or unlimited capacity.
