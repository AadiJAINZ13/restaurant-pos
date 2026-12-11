# Restaurant POS / QR repair audit
10 December 2026. Prepared for Sanyam Jain. This is a development validation report, not a legal/compliance or production certification.

## What was checked against the actual installation

The live public health endpoint responded successfully. The deployed QR-v1 staff URL returned HTTP 401 without authentication, reproducing the raw login-error experience. The valid table QR's public menu returned 172 restaurant items. Those names, categories, prices and availability were read without changing live data and used as a local browser fixture, alongside one synthetic ₹100 test dish. No live staff credentials, bills or customer records were accessed; no live order or payment was created. The delivered update still needs installation on the VPS.

Research reference: Square's official QR ordering guide describes table-specific stations, a shared item library, order appearance in the POS and kitchen routing. We used the connected table/menu/POS concept while retaining this project's required waiter approval and pay-after-service rules. Square's payment workflow was not copied or claimed as implemented.
https://squareup.com/help/us/en/article/7142-set-up-self-serve-ordering-and-qr-codes-with-square-online

## Concrete gaps fixed

| Gap | Result in this update |
| --- | --- |
| Starting an empty QR seating did not create its base floor-service record | Start now occupies the base floor immediately; existing active empty QR-v1 seatings are backfilled on initialization. |
| Ending/expiring an unused QR visit could leave floor context inconsistent | Unused cancelled QR seatings release their floor record; accepted food is retained. |
| Unauthenticated staff URL showed raw JSON | Serves the shell with staff sign-in guidance; data and mutation APIs remain authenticated. |
| First join discarded a cart built while browsing | First successful join preserves the draft. Switching from an old party to another party clears the old party draft. |
| Disabled/unstarted table accepted meaningless code attempts | Join fields are disabled while ordering is unavailable, with a distinct paused/not-started explanation. Invalid active-session codes show an inline error. |
| Customer menu, orders and receipt were stacked into one long page | Menu / My orders / Bill tabs; category chips, compact dish rows, touch-friendly actions and responsive spacing. |
| Bill/closed-session screen was cluttered with another join card and empty cart bar | Receipt view hides unrelated controls; requesting a new party code is explicit. |
| Draft kept obsolete prices after refresh | Refreshed prices update the draft and ask the guest to review. Backend still validates availability and price at send/approval. |
| Guest menu availability was only manually refreshed | Visible, non-cart menu refreshes periodically; open cart editing is not rebuilt by menu polling. |
| Staff cards were rebuilt every five seconds regardless of state | Repaint only when the data changes, outside the open dialog/table-input edit. |
| QR console felt detached from the POS | Direct links to Tables, Kitchen, Ready & Served and Billing; hash navigation enters the proper POS area. Table cards can show active QR / pending counts; selected-table action links back to QR requests. |
| Acceptance dialog did not repeat item details | Confirmation includes the actual requested dishes, quantities and notes. |
| Duplicate primary actions in base POS dialogs | Fixed footer exposes one primary action; the existing real form button/handler remains its submission target with original validation and retry logic. |
| Modal close / keyboard handling lacked regression evidence | Native close/Escape, retained cart/notes, repeated POS payment opening/closing, and base dialog Escape exercised in browser. Existing POS dialog focus/locking controller was reused. |
| Final customer bill omitted refund rows and issue date | Safe receipt projection adds recorded refund method/amount; date and negative discount sign are displayed without exposing private staff/customer data. |
| Replacing QR-v1 with an original-only installer would reject the live release | Updater accepts the exact original or delivered QR-v1 manifests, verifies hashes, clones migration, snapshots, checks v2 health and rolls application code back on activation failure. |

## Evidence and scope

### Local browser workflow

Chrome Headless 143 over a local TLS proxy, real Uvicorn entry point, synthetic restaurant database populated with the current public 172-item menu. Code, search, guest count and kitchen note use native browser fill/type interactions; the prior DOM input workaround is removed.

- Missing staff login presents guidance. Manager enables QR, registers table, starts session and generates the QR SVG.
- Incorrect table code is rejected; correct code joins. Pre-join cart is kept.
- Guest/staff widths: 320×640, 360×740, 390×844, 430×932, 768×1024, 1366×900 and 844×390: no document horizontal overflow in the QR screens.
- Cart dialogs checked at 320×480, 390×844 and 844×390. Notes and input focus survive a polling interval. Close, reopen and Escape preserve the draft.
- A response is deliberately dropped AFTER the order commits; same-request retry yields the pending order, followed by one waiter-approved kitchen ticket.
- The normal POS kitchen preparation, individual dish-ready, waiter Accept dish and payment controls are used in the browser, not replaced by API calls in that path.
- A synthetic two-quantity ₹100 item produces a ₹200 invoice and Cash payment in both POS and customer final receipt. GST is off only for this synthetic fixture; that does not change the live tax setting.
- Main physical table departure/cleaning, next-party isolation and manager screen checks are tracked in the test's printed results. See the final validation note for any remaining failed case; no failed test is relabelled as passed.

### HTTP/server and installer tests

QR integration tests pass default-off, permissions/origin checks, session isolation, validation, guest retries, simultaneous approval creating one ticket, service/billing gates, finalized bill, turnover, stale staff action rejection, QR replacement, expiry and disable. Empty seating and release were added as regression checks.

Encrypted backup/detached restore retain QR records, invoice and payment; guest credentials are revoked and QR is disabled after restore.

Existing production regression passes bootstrap, source hashes, host/origin/body validation, secure cookies, staff roles, kitchen/sales events, normal order/serve/billing retries, aggregator sales, SQLite snapshot, encrypted transfer to a separate local test directory, detached restore and restart totals. This is not a real cloud-provider transfer.

The included nine-check terminal suite passes recipe stock deduction/idempotence, kitchen/ready/service flow, cash billing, sales periods/top dishes/month selection, role separation and activity actor/retry checks. Its old wording that a bill makes a table free refers to closure; current physical departure and cleaning are separate and checked separately.

Installer tests pass staging from known original and QR-v1 source, clone migration, environment/menu/PIN preservation, repeat install, simulated activation rollback and timer resume, and modified-source rejection. Systemd/pip/health are mocked in installer tests; actual VPS activation is not certified by these tests.

## Remaining work / sale readiness

| Area | Honest status |
| --- | --- |
| Live authenticated acceptance | Local end-to-end verified; repaired build not yet installed/authenticated on live VPS. |
| Physical phones, keyboard/zoom, camera scan and printer | Emulated browser coverage only. Pilot with the owner's actual Android/iPhone and printer. |
| Automatic off-server backup | Still NOT configured. Server-local encrypted backups are not sufficient for VPS loss. Cloud download/restore with a non-empty bill remains pending. |
| Peak restaurant load / long-running reliability | Not re-certified. Polling per guest/staff uses server resources; no unlimited-capacity claim. |
| Network outage | Response-loss retry tested; app still requires server connectivity. This is not a full offline POS. |
| Payment gateway | Staff records real Cash/UPI/Card receipts; customer online payment collection is not implemented. |
| Party orders, salary/attendance/advances, recipes, inventory and aggregator features | Existing code retained; selected screens/editor-close smoke checks and listed regressions only. Not every business scenario was executed. |
| Permanent domain / QR branding | Current sslip.io origin remains. A future origin change needs newly generated printed links. |
| Menu accuracy, tax and physical cash/stock | Live menu read is not verification of counter prices, GST configuration or money received. Owner must verify business settings. |

Recommended sequence: install while idle → two-table real-device acceptance → rejection/unavailable item/split payment/turnover checks → automatic off-server backup and restore → supervised pilot before sale. A general promise of “all features have no bugs” would be unsupported.
