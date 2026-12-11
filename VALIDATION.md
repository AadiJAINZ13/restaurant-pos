# Production package verification

The package was tested on Linux with temporary synthetic restaurant data and the existing workspace POS release. The smoke test invokes the actual production entry point.

| Check | Result |
| --- | --- |
| Application file manifest and Python/JavaScript syntax | Passed |
| systemd services and timer parsed | Passed; the test environment does not run systemd as PID 1 |
| Fresh private manager PIN and separate data directory | Passed |
| Secure cookie, configured host and origin, and bounded request bodies | Passed |
| Waiter order, kitchen live service feed, preparing and ready, serve, cashier billing | Passed |
| Repeat order and payment requests maintain one saved result | Passed |
| Sales stream shows the payment and separate Swiggy value | Passed |
| Encrypted live snapshot, rclone upload and byte check | Passed against a separate test directory with rclone's local backend |
| Restore into a separate directory, clear old sessions, compare bill total | Passed |
| Restart original instance and start restored copy | Passed |
| Browser login over local HTTPS, mobile Backup & Recovery and Backup now | Passed in Chromium with a temporary test certificate |

The ZIP contains application source, assets, service definitions and the deployment guide. It was built from the available workspace build, rather than a new snapshot of the restaurant's Windows installation. Compare against the source and settings on the actual laptop before migrating real records.

A real Hostinger instance, public DNS/certificate issuance, production backup destination, systemd reboot and printer are pending verification on the intended infrastructure. The setup covers one restaurant. Capacity for multiple restaurants still requires a measured rush-hour test.
