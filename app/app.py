import json
import sys
import logging
from logging.handlers import RotatingFileHandler
import uuid
import os
import secrets
import socket
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from billing import init_billing, config as billing_config, quote as bill_quote, invoice_for
from payments import init_payments, settle_due, due_report
import floor_data
import floor_flow
import all_bills
import menu_photos
import thali
import online_orders
import parcels
import guest_analytics
import recovery_store
import qr_orders
import parcel_records
from internal import init_internal, record_write
from access import init_access, session_user, login as account_login, change_pin, access_state, manage_account, audit, token_digest
from staff import init_staff, staff_state, staff_mutate
from sales import sales_snapshot
from bulk import init_bulk, bulk_state, bulk_mutate
from order_control import init_controls, controls_state, control_mutate, changes
from service import init_service, service_state, mark_served, mark_line_ready, mark_line_served
from inventory import init_inventory, inventory_state, inventory_mutate
from recipes import init_recipes, recipe_state, recipe_save, capture_recipe, consume_ticket
from reliability import VERSION, PRODUCT, STARTED, settings, verify_frontend, init_reliability, place_order, update_guests, settle_bill, operation_status, cancel_operation

from hosting_config import public_origin, origin_allowed, session_cookie as cloud_cookie
PUBLIC_ORIGIN = public_origin()

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("HOTEL_DATA_DIR", ROOT)).resolve()
DB = DATA / "hotel.db"
ERROR_LOG = logging.getLogger("hotel-errors")
ERROR_LOG.setLevel(logging.ERROR)
if not ERROR_LOG.handlers:
    handler=RotatingFileHandler(DATA/"hotel-errors.log",maxBytes=1000000,backupCount=3,encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    ERROR_LOG.addHandler(handler)
    ERROR_LOG.propagate=False
HOST = os.environ.get("HOTEL_BIND_HOST", "127.0.0.1" if PUBLIC_ORIGIN else "0.0.0.0")
SETTINGS = settings(DATA)
PORT = int(os.environ.get("HOTEL_PORT", SETTINGS["port"]))
ROLES = ("waiter", "kitchen", "cashier", "manager")
REQUEST_TABLES = {
    "/api/record-write":"safe_operations",
    **{p:"safe_operations" for p in ("/api/order","/api/settle","/api/cancel-operation","/api/table-guests","/api/due-payment")},
    "/api/recipe-save":"recipe_requests",
    **{p:"service_requests" for p in ("/api/served","/api/line-ready","/api/line-served")},
    **{p:"inventory_requests" for p in ("/api/inventory-ingredient","/api/inventory-purchase","/api/inventory-move","/api/inventory-cancel-purchase")},
    **{p:"control_requests" for p in ("/api/order-action","/api/order-review","/api/kitchen-change-ack")},
    **{p:"bulk_requests" for p in ("/api/bulk-save","/api/bulk-payment","/api/bulk-status")},
}
for parcel_path in ('create','action','settings'):
    REQUEST_TABLES['/api/parcel-'+parcel_path]='parcel_requests'
REQUEST_TABLES['/api/floor-action']='floor_requests'
REQUEST_TABLES['/api/online-action']='online_requests'
REQUEST_TABLES['/api/thali-action']='thali_requests'
BOOTSTRAP_PIN = os.environ.get("HOTEL_MANAGER_PIN") or (None if PUBLIC_ORIGIN else "211874")
if PUBLIC_ORIGIN and not DB.exists() and not os.environ.get("HOTEL_MANAGER_PIN"):
    raise RuntimeError("Set a private HOTEL_MANAGER_PIN before initializing an online installation")


# cashier-billing-boundary-v1
def require_cashier_billing_action(path, data, actor):
    from cashier_service_policy import authorize
    return authorize(path,data,actor,ApiError)


def operational_status(name):
    """Return a safe launcher status summary; malformed files never break health checks."""
    path=DATA/name
    if not path.exists():return {"status":"pending","ok":None}
    try:
        value=json.loads(path.read_text(encoding="utf-8"))
        if name=="backup-status.json":
            return {"status":"ok" if value.get("ok") else "warning","ok":bool(value.get("ok")),
                    "last_success":value.get("last_success"),"retained":value.get("retained"),
                    "message":value.get("error")}
        return {"status":value.get("status","ERROR"),"ok":bool(value.get("ok")),
                "checked_at":value.get("checked_at"),"issues":int(value.get("issues",0)),
                "sections":int(value.get("sections",0)),"message":value.get("error")}
    except (OSError,ValueError,TypeError):
        return {"status":"warning","ok":False,"message":"Operational status needs attention."}


def connect():
    db = sqlite3.connect(DB, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=15000")
    return db


def init():
    with closing(connect()) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS menu (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                price_paise INTEGER NOT NULL CHECK(price_paise>=0), available INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS visits (
                id INTEGER PRIMARY KEY, table_no INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, closed_at TEXT,
                payment TEXT, total_paise INTEGER
            );
            CREATE INDEX IF NOT EXISTS paid_sales_time ON visits(closed_at) WHERE status='closed';
            CREATE UNIQUE INDEX IF NOT EXISTS open_table ON visits(table_no) WHERE status='open';
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(id),
                status TEXT NOT NULL DEFAULT 'new', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS lines (
                id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id),
                item_id INTEGER NOT NULL REFERENCES menu(id), name TEXT NOT NULL,
                unit_paise INTEGER NOT NULL, qty INTEGER NOT NULL, note TEXT NOT NULL DEFAULT ''
            );
        """)
        init_staff(db)
        init_bulk(db)
        init_controls(db)
        init_service(db)
        init_inventory(db)
        init_recipes(db)
        init_billing(db)
        init_payments(db)
        init_reliability(db)
        init_access(db, BOOTSTRAP_PIN)
        init_internal(db)
        menu_photos.init(db)
        parcels.init_parcels(db)
        online_orders.init(db)
        thali.init(db)
        floor_data.init_floor(db)
        floor_flow.init(db)
        qr_orders.init(db)
        # Upgrade repair: release formerly stuck Due seatings using the corrected
        # checkout rule, without touching receipts, balances or immutable invoices.
        parcels.reconcile(db,{'id':None,'name':'System update','role':'system'})

        # Supporting indexes for kitchen line and visit/ticket reads.
        db.execute("CREATE INDEX IF NOT EXISTS capacity_probe_lines_ticket ON lines(ticket_id,id)")
        db.execute("CREATE INDEX IF NOT EXISTS capacity_probe_tickets_visit ON tickets(visit_id,id)")

        if not PUBLIC_ORIGIN and not db.execute("SELECT 1 FROM menu LIMIT 1").fetchone():
            db.executemany("INSERT INTO menu(name,category,price_paise) VALUES(?,?,?)", [
                ("Masala Dosa", "Food", 12000), ("Paneer Tikka", "Food", 22000),
                ("Veg Biryani", "Food", 18000), ("Butter Naan", "Food", 4500),
                ("Cold Coffee", "Drinks", 9000), ("Fresh Lime Soda", "Drinks", 6000),
            ])


def snapshot():
    with closing(connect()) as db, db:
        db.execute("BEGIN")
        menu = [dict(row) for row in db.execute("SELECT m.*,mp.sha AS photo_sha,mp.fit AS photo_fit,COALESCE(r.enabled,0) AS recipe_enabled FROM menu m LEFT JOIN recipes r ON r.item_id=m.id LEFT JOIN menu_photos mp ON mp.item_id=m.id ORDER BY m.category,m.name")]
        visits = [dict(row) for row in db.execute("SELECT * FROM visits WHERE status='open' AND order_type='dine_in' ORDER BY table_no")]
        for visit in visits:
            visit["tickets"] = [dict(row) for row in db.execute(
                "SELECT * FROM tickets WHERE visit_id=? ORDER BY id", (visit["id"],))]
            visit["total_paise"] = 0
            for ticket in visit["tickets"]:
                ticket["lines"] = [dict(row) for row in db.execute(
                    "SELECT * FROM lines WHERE ticket_id=? ORDER BY id", (ticket["id"],))]
                visit["total_paise"] += sum(line["unit_paise"] * line["qty"] for line in ticket["lines"])
            visit["billing"]=bill_quote(db,visit)
            visit["subtotal_paise"]=visit["billing"]["subtotal_paise"]
            visit["total_paise"]=visit["billing"]["total_paise"]
        floor_pending=[]
        for row in db.execute("SELECT t.*,v.table_no,v.guest_count FROM tickets t JOIN visits v ON v.id=t.visit_id WHERE v.status='closed' AND v.order_type='dine_in' AND t.status IN ('new','preparing','ready') AND EXISTS(SELECT 1 FROM lines l WHERE l.ticket_id=t.id AND l.qty>0 AND l.service_status IN ('pending','ready'))"):
            t=dict(row);t['lines']=[dict(l) for l in db.execute('SELECT qty,service_status FROM lines WHERE ticket_id=? AND qty>0',(t['id'],))];floor_pending.append(t)
        history = parcel_records.history(db,{},ApiError)['items']
        outlet_overview = parcel_records.overview(db,visits)
        return {"overview":outlet_overview,"floor_service":floor_flow.snapshot(db),"floor_tables":floor_data.tables(db),"floor_pending":floor_pending,"billing_config":billing_config(db),"menu": menu, "visits": visits, "history": history, "kitchen_changes": changes(db), "inventory_alert_count": db.execute("SELECT COUNT(*) FROM inventory_ingredients WHERE on_hand_base<=min_base").fetchone()[0], "pending_control_requests": db.execute("SELECT COUNT(*) FROM order_requests WHERE status='pending'").fetchone()[0]}


class ApiError(Exception):
    def __init__(self, message, status=400):
        self.message = message
        self.status = status


def positive_int(value, label, maximum):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ApiError(f"{label} must be between 1 and {maximum}")
    return value


class Handler(BaseHTTPRequestHandler):
    # Bound incomplete/idle client reads; streaming writes remain active.
    timeout = 30
    protocol_version = "HTTP/1.1"
    def send_json(self, data, status=200, cookie=None):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        # An early rejection may leave the POST body unread. Never reuse that
        # connection, otherwise its body can be parsed as the next request line.
        if self.command == "POST" and status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("X-Hotel-Version", VERSION)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def session_token(self):
        try:
            cookies=SimpleCookie();cookies.load(self.headers.get("Cookie", ""))
            return cookies["hotel_session"].value if "hotel_session" in cookies else ""
        except (KeyError, ValueError):
            return ""

    def user(self, db=None):
        if db is not None:
            return session_user(db, self.session_token())
        if getattr(self, "_locked_user", None) is not None:
            return self._locked_user
        with closing(connect()) as reader:
            return session_user(reader, self.session_token())

    def role(self):
        user=self.user()
        return user["role"] if user and not user["must_change"] else None

    def require(self, *roles):
        user=self.user()
        if not user:
            raise ApiError("Session expired or access changed. Sign in again.", 401)
        if user["must_change"]:
            raise ApiError("Set your personal PIN before entering the workspace.", 428)
        if user["role"] not in roles:
            raise ApiError("Your account cannot access this area", 403)

    def expect_account(self, user):
        if self.headers.get("X-Hotel-Account") != str(user["id"]):
            raise ApiError("The signed-in account changed in another tab. Reload this page before making changes.",409)

    def session_cookie(self, token, max_age=43200):
        return cloud_cookie(token, PUBLIC_ORIGIN, max_age)

    def report_error(self):
        ref=uuid.uuid4().hex[:10]
        ERROR_LOG.exception("Request failed reference=%s method=%s",ref,self.command)
        self.send_json({"error":"Server error. Check the server console/log with reference "+ref,"reference":ref},500)

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if qr_orders.get_route(self, path, sys.modules[__name__]):
                return
            if path == "/api/health":
                try:
                    verify_frontend(ROOT)
                    with closing(connect()) as db:
                        db.execute("SELECT 1 FROM safe_operations LIMIT 1").fetchone()
                        db.execute("SELECT 1 FROM staff_accounts LIMIT 1").fetchone()
                        db.execute("SELECT 1 FROM staff_sessions LIMIT 1").fetchone()
                    self.send_json({"product": PRODUCT, "version": VERSION, "install_id": SETTINGS["install_id"], "database": "reachable", "supervised": os.environ.get("HOTEL_SUPERVISED")=="1", "healthy": True, "qr_ordering_v1": True, "qr_ordering_v2": True, "cashier_service_v2": True, "online_sales_analysis_v1": True, "sound_alerts_v1": True, "mobile_operations": True, "online_billing_records": True, "cashier_billing_only": False, "uptime_seconds": int(time.monotonic()-STARTED),
                                    "operations":{"backup":operational_status("backup-status.json"),"audit":operational_status("audit-status.json")}})
                except (sqlite3.Error, OSError, RuntimeError):
                    self.send_json({"product": PRODUCT, "version": VERSION, "install_id": SETTINGS["install_id"], "healthy": False, "error": "App files or database check failed. Check the server console."},503)
            elif path == "/api/backup-status":
                self.require("manager")
                self.send_json({
                    **recovery_store.status(DATA),
                    "production": DATA != ROOT,
                    "remote_configured": bool(os.environ.get("HOTEL_BACKUP_REMOTE")),
                })
            elif path == "/api/guest-analytics":
                self.require("manager")
                with closing(connect()) as db:
                    db.execute("BEGIN")
                    self.send_json(guest_analytics.report(db,parse_qs(urlsplit(self.path).query),ApiError))
            elif path == "/api/operation":
                self.require("manager", "waiter", "cashier")
                key=parse_qs(urlsplit(self.path).query).get("key",[""])[0]
                with closing(connect()) as db:
                    self.send_json(operation_status(db,key,self.role(),ApiError))
            elif path == '/api/menu-photo':
                self.require(*ROLES)
                with closing(connect()) as db:
                    body=menu_photos.get(db,parse_qs(urlsplit(self.path).query),ApiError)
                self.send_response(200)
                self.send_header('Content-Type','image/jpeg')
                self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Cache-Control','private, max-age=86400')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers();self.wfile.write(body)
            elif path in ("/theme.js","/theme.css","/parcels.js","/parcels.css"):
                asset=ROOT/path.lstrip("/")
                body=asset.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type","application/javascript; charset=utf-8" if path.endswith(".js") else "text/css; charset=utf-8")
                self.send_header("X-Content-Type-Options","nosniff")
                self.send_header("Cache-Control","no-cache")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers();self.wfile.write(body)
            elif path in ("/menu-foods.png","/menu-foods-extra.png","/login-restaurant.png","/dining-table.png"):
                body=(ROOT/path.lstrip("/")).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type","image/png")
                self.send_header("X-Content-Type-Options","nosniff")
                self.send_header("Cache-Control","public, max-age=31536000, immutable")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers();self.wfile.write(body)
            elif path == "/":
                body = (ROOT / "index.html").read_bytes()
                if (DATA/'DEMO-MODE.json').exists() and b'id="demoRibbon"' not in body:
                    body=body.replace(b'<body>',b'<body><div id="demoRibbon" style="position:fixed;bottom:8px;right:10px;padding:8px 14px;background:#f3bb59;color:#292014;z-index:90;border-radius:8px;pointer-events:none">THALI TEST - Sample Data</div>',1)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == '/layout-check':
                self.require('manager')
                body=(ROOT/'layout_check.html').read_bytes()
                self.send_response(200)
                self.send_header('Content-Type','text/html; charset=utf-8')
                self.send_header('Cache-Control','no-store')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers();self.wfile.write(body)
            elif path == "/api/me":
                user=self.user()
                self.send_json({"role": user["role"] if user else None, "user": user})
            elif path == "/api/sales-live":
                self.require("manager")
                self.stream_sales()
            elif path == "/api/sales":
                self.require("manager")
                with closing(connect()) as db:
                    try:payload=sales_snapshot(db,params=parse_qs(urlsplit(self.path).query))
                    except ValueError as error:raise ApiError(str(error),400)
                    self.send_json(payload)
            elif path == '/api/thali':
                self.require('manager','cashier')
                with closing(connect()) as db:
                    db.execute('BEGIN')
                    self.send_json(thali.query(db,parse_qs(urlsplit(self.path).query),ApiError))
            elif path in ('/api/online-orders','/api/online-menu','/api/online-report'):
                self.require('manager','cashier')
                with closing(connect()) as db:
                    db.execute('BEGIN')
                    p=parse_qs(urlsplit(self.path).query)
                    if path=='/api/online-menu':
                        result={'menu':[dict(r) for r in db.execute('SELECT id,name,category,price_paise,available FROM menu ORDER BY name')], 'prices':[dict(r) for r in db.execute('SELECT * FROM online_prices')]}
                    elif path=='/api/online-report':
                        self.require('manager');result=online_orders.report(db,p,ApiError)
                    elif p.get('id'):
                        result=online_orders.order(db,online_orders.find(db,int(p['id'][0]),ApiError),True)
                    else:result=online_orders.listing(db,p,ApiError)
                    if self.role()=='cashier':
                        from cashier_service_policy import redact_online
                        result=redact_online(result)
                    self.send_json(result)
            elif path == '/api/parcels':
                self.require('manager','waiter','cashier')
                with closing(connect()) as db:
                    db.execute('BEGIN');self.send_json(parcels.state(db))
            elif path == '/api/online-billing-record':
                self.require('manager','cashier')
                raw=parse_qs(urlsplit(self.path).query).get('id',[''])[0]
                if not raw.isdigit() or not 0<int(raw)<9223372036854775807:raise ApiError('Choose a platform order',400)
                with closing(connect()) as db:
                    db.execute('BEGIN')
                    self.send_json(all_bills.online_record(db,int(raw),ApiError))
            elif path == '/api/cashier-operations':
                self.require('manager','cashier')
                from cashier_ops import snapshot as ops_snapshot
                with closing(connect()) as db:
                    db.execute('BEGIN')
                    self.send_json(ops_snapshot(db))
            elif path == '/api/all-bills':
                self.require('manager','cashier')
                with closing(connect()) as db:
                    db.execute('BEGIN')
                    self.send_json(all_bills.history(db,parse_qs(urlsplit(self.path).query),ApiError))
            elif path == "/api/bill-history":
                self.require("manager","cashier")
                with closing(connect()) as db:
                    db.execute("BEGIN")
                    self.send_json(parcel_records.history(db,parse_qs(urlsplit(self.path).query),ApiError))
            elif path == "/api/dues":
                self.require("manager","cashier")
                with closing(connect()) as db:
                    db.execute("BEGIN");self.send_json(due_report(db))
            elif path == "/api/billing-settings":
                self.require("manager")
                with closing(connect()) as db:self.send_json(billing_config(db))
            elif path == "/api/invoice":
                self.require("manager","cashier","waiter")
                raw=parse_qs(urlsplit(self.path).query).get('id',[''])[0]
                if not raw.isdigit():raise ApiError("Choose a bill")
                with closing(connect()) as db:
                    online_orders.guard(db,int(raw),ApiError)
                    out=invoice_for(db,int(raw),ApiError)
                    if self.role()=='waiter' and out['status']!='open':raise ApiError("Paid invoice access requires cashier or manager",403)
                    self.send_json(out)
            elif path == "/api/recipes":
                self.require("manager")
                with closing(connect()) as db:
                    self.send_json(recipe_state(db))
            elif path == "/api/inventory":
                self.require("manager", "kitchen")
                with closing(connect()) as db:
                    self.send_json(inventory_state(db, self.role(), parse_qs(urlsplit(self.path).query), ApiError))
            elif path == "/api/service":
                self.require("manager", "waiter", "kitchen")
                with closing(connect()) as db:
                    self.send_json({**service_state(db),"install_id":SETTINGS["install_id"],"server_now":datetime.now(timezone.utc).isoformat(timespec="milliseconds")})
            elif path == "/api/service-live":
                self.require("manager", "waiter", "kitchen")
                self.stream_service()
            elif path == "/api/order-controls":
                self.require("manager", "waiter")
                with closing(connect()) as db:
                    db.execute("BEGIN")
                    self.send_json(controls_state(db, self.role(), parse_qs(urlsplit(self.path).query), ApiError))
            elif path == "/api/bulk":
                self.require("manager", "cashier", "kitchen")
                with closing(connect()) as db:
                    db.execute("BEGIN")
                    self.send_json(bulk_state(db, self.role()))
            elif path == "/api/access":
                self.require("manager")
                with closing(connect()) as db:
                    self.send_json(access_state(db))
            elif path == "/api/staff":
                self.require("manager")
                with closing(connect()) as db, db:
                    db.execute("BEGIN")
                    self.send_json(staff_state(db, parse_qs(urlsplit(self.path).query), ApiError))
            elif path == "/api/state":
                self.require(*ROLES)
                if self.role()=="kitchen":
                    with closing(connect()) as db:
                        db.execute("BEGIN")
                        data={"visits":[], "menu":[], "history":[], "kitchen_changes":changes(db)}
                else:
                    data=snapshot()
                if self.role()=="cashier":
                    for field in ("overview","inventory_alert_count","pending_control_requests"):
                        data.pop(field,None)
                data["server_now"]=datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                if self.role() not in ("manager","cashier"):
                    data["history"]=[]
                    data.pop("overview",None)
                self.send_json(data)
            else:
                self.send_json({"error": "Not found"}, 404)
        except ApiError as err:
            self.send_json({"error": err.message}, err.status)
        except sqlite3.Error:
            self.send_json({"error":"Database is temporarily unavailable. Retry after reconnecting."},503)
        except (BrokenPipeError,ConnectionResetError):
            pass
        except Exception:
            self.report_error()

    def stream_service(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        previous=None
        heartbeat=0
        try:
            self.wfile.write(b"retry: 2000\n: connected\n\n")
            self.wfile.flush()
            while self.role() in ("manager", "waiter", "kitchen"):
                with closing(connect()) as db:
                    payload={**service_state(db),"install_id":SETTINGS["install_id"]}
                serialized=json.dumps(payload,ensure_ascii=False)
                if serialized!=previous:
                    live={**payload,"server_now":datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
                    self.wfile.write(("event: service\ndata: "+json.dumps(live,ensure_ascii=False)+"\n\n").encode())
                    previous=serialized
                    heartbeat=0
                elif heartbeat>=3:
                    self.wfile.write(b"event: heartbeat\ndata: {}\n\n")
                    heartbeat=0
                self.wfile.flush()
                heartbeat+=1
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except sqlite3.Error:
            pass
        finally:
            self.close_connection=True

    def stream_sales(self):
        params=parse_qs(urlsplit(self.path).query)
        with closing(connect()) as db:
            try:sales_snapshot(db,params=params)
            except ValueError as error:raise ApiError(str(error),400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"retry: 2000\n: connected\n\n")
        self.wfile.flush()
        previous = None
        heartbeat = 0
        try:
            while self.role() == "manager":
                with closing(connect()) as db:
                    payload = sales_snapshot(db,params=params)
                serialized = json.dumps(payload, ensure_ascii=False)
                if serialized != previous:
                    payload["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self.wfile.write(("event: sales\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode())
                    previous = serialized
                    heartbeat = 0
                elif heartbeat >= 3:
                    self.wfile.write(b"event: heartbeat\ndata: {}\n\n")
                    heartbeat = 0
                self.wfile.flush()
                heartbeat += 1
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except sqlite3.Error:
            try:
                self.wfile.write(b'event: unavailable\ndata: {}\n\n')
                self.wfile.flush()
            except OSError:
                pass
        finally:
            self.close_connection = True

    def do_POST(self):
        self._locked_user = None
        try:
            qr_public = urlsplit(self.path).path.startswith("/api/qr-public/")
            if not qr_public and self.headers.get("X-Hotel-Client-Version") != VERSION:
                raise ApiError("App version changed. Refresh this page with Ctrl+F5 before continuing.",426)
            if not qr_public and self.headers.get("X-Hotel-Instance") != SETTINGS["install_id"]:
                raise ApiError("Server identity changed. Reload this app before sending changes.",409)
            origin = self.headers.get("Origin")
            if not origin_allowed(origin, self.headers.get("Host"), PUBLIC_ORIGIN):
                raise ApiError("Invalid origin", 403)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 25000:
                raise ApiError("Invalid request size")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ApiError("Invalid request")
            path = urlsplit(self.path).path
            if qr_public and origin != (PUBLIC_ORIGIN or "http://" + str(self.headers.get("Host"))):
                raise ApiError("Invalid origin", 403)
            if qr_orders.post_route(self, path, data, sys.modules[__name__]):
                return
            if path in ("/api/menu","/api/employees","/api/attendance","/api/salary","/api/salary-paid"):
                raise ApiError("Use the updated safe record form. Refresh this page.",410)
            if path == "/api/login":
                with closing(connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    result,token,status=account_login(db,data,self.client_address[0],self.session_token())
                self.send_json(result,status,cookie=self.session_cookie(token) if token else None)
                return
            if path == "/api/logout":
                with closing(connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    user=self.user(db)
                    if user:
                        self.expect_account(user)
                        audit(db,user,"sign_out")
                    db.execute("DELETE FROM staff_sessions WHERE token_hash=?",(token_digest(self.session_token()),))
                self.send_json({"ok":True},cookie=self.session_cookie("", max_age=0))
                return
            if path == "/api/auth-change-pin":
                with closing(connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    user=self.user(db)
                    if not user:raise ApiError("Sign in again to change your PIN",401)
                    self.expect_account(user)
                    updated,token=change_pin(db,user,data,ApiError)
                self.send_json({"role":updated["role"],"user":updated},cookie=self.session_cookie(token))
                return
            if path == "/api/backup-now":
                with closing(connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    actor=self.user(db)
                    self._locked_user=actor
                    self.require("manager")
                    self.expect_account(actor)
                    audit(db,actor,"backup_requested")
                try:result=recovery_store.start_job(DATA, code_root=ROOT)
                except RuntimeError as e:raise ApiError(str(e),409)
                self.send_json(result,202)
                return
            self.require(*ROLES)
            with closing(connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                # Revalidate AFTER the writer lock: disabling/resetting an account
                # cannot race a request that was waiting for this transaction.
                self._locked_user=self.user(db)
                self.require(*ROLES)
                actor=self._locked_user
                self.expect_account(actor)
                require_cashier_billing_action(path, data, actor)
                request_table=REQUEST_TABLES.get(path)
                request_key=data.get("request_key")
                if path == "/api/cancel-operation":
                    payload=data.get("payload")
                    request_key=payload.get("request_key") if isinstance(payload,dict) else None
                was_replay=bool(request_table and isinstance(request_key,str) and db.execute(
                    f"SELECT 1 FROM {request_table} WHERE request_key=?",(request_key,)).fetchone())
                if path == '/api/thali-action':
                    result=thali.mutate(db,data,actor,ApiError)
                elif path == '/api/online-action':
                    result=online_orders.mutate(db,data,actor,ApiError)
                elif path == '/api/floor-action':
                    result=floor_flow.mutate(db,data,actor,ApiError)
                elif path in ('/api/parcel-create','/api/parcel-action','/api/parcel-settings'):
                    result=parcels.mutate(db,path,data,actor,ApiError)
                elif path == '/api/menu-photo-stage':
                    self.require('manager','cashier')
                    result=menu_photos.stage(db,data,actor,ApiError)
                elif path == "/api/record-write":
                    result=record_write(db,data,self.role(),ApiError,actor["id"])
                elif path == "/api/access-manage":
                    result=manage_account(db,actor,data,ApiError)
                elif path == "/api/cancel-operation":
                    result = cancel_operation(db, data, self.role(), ApiError)
                elif path == "/api/recipe-save":
                    self.require("manager")
                    result = recipe_save(db, data, ApiError)
                elif path in ("/api/inventory-ingredient", "/api/inventory-purchase", "/api/inventory-move", "/api/inventory-cancel-purchase"):
                    self.require("manager")
                    result = inventory_mutate(db, path, data, ApiError)
                elif path == "/api/served":
                    result = mark_served(db, data, self.role(), ApiError)
                elif path == "/api/line-ready":
                    result = mark_line_ready(db, data, self.role(), ApiError)
                elif path == "/api/line-served":
                    result = mark_line_served(db, data, self.role(), ApiError)
                elif path in ("/api/order-action", "/api/order-review", "/api/kitchen-change-ack"):
                    result = control_mutate(db, path, data, self.role(), ApiError)
                elif path in ("/api/bulk-save", "/api/bulk-payment", "/api/bulk-status"):
                    self.require("manager", "cashier", "kitchen")
                    result = bulk_mutate(db, path, data, self.role(), ApiError)
                elif path == "/api/due-payment":
                    result=settle_due(db,data,self.role(),ApiError)
                elif path == "/api/table-guests":
                    result = update_guests(db,data,self.role(),ApiError)
                elif path == "/api/order":
                    result = place_order(db, data, self.role(), ApiError)
                elif path == "/api/status":
                    self.require("kitchen", "manager")
                    ticket_id = positive_int(data.get("ticket_id"), "Ticket", 100000000)
                    next_status = data.get("status")
                    allowed = {"new": "preparing", "preparing": "ready"}
                    row = db.execute("SELECT t.status FROM tickets t JOIN visits v ON v.id=t.visit_id WHERE t.id=? AND v.status IN ('open','closed')", (ticket_id,)).fetchone()
                    if not row or allowed.get(row["status"]) != next_status:
                        raise ApiError("Ticket status changed. Refresh and try again.", 409)
                    if db.execute("SELECT 1 FROM order_audit a JOIN tickets t ON t.visit_id=a.visit_id WHERE t.id=? AND (a.ticket_id IS NULL OR a.ticket_id=t.id) AND a.kind IN ('line','cancel') AND a.kitchen_ack_at IS NULL", (ticket_id,)).fetchone():
                        raise ApiError("Acknowledge the kitchen change before preparing this ticket", 409)
                    if next_status == "preparing":
                        consume_ticket(db, ticket_id, self.role(), ApiError)
                    if next_status == "ready":
                        db.execute("UPDATE lines SET service_status='ready',ready_at=CURRENT_TIMESTAMP,served_at=NULL,served_role=NULL,ready_cycle=ready_cycle+1 WHERE ticket_id=? AND qty>0 AND service_status='pending'",(ticket_id,))
                        db.execute("UPDATE tickets SET status='ready',ready_at=CURRENT_TIMESTAMP,served_at=NULL,served_role=NULL,ready_cycle=ready_cycle+1 WHERE id=?",(ticket_id,))
                    else:
                        db.execute("UPDATE tickets SET status=? WHERE id=?", (next_status, ticket_id))
                    db.execute("UPDATE visits SET revision=revision+1 WHERE id=(SELECT visit_id FROM tickets WHERE id=?)", (ticket_id,))
                    result = {"ok": True}
                elif path == "/api/settle":
                    result = settle_bill(db, data, self.role(), ApiError)
                else:
                    raise ApiError("Not found", 404)
                parcels.reconcile(db,actor)
                floor_flow.reconcile(db)
                qr_orders.reconcile(db)

                if path != "/api/access-manage" and not was_replay:
                    details={k:result[k] for k in ("id","ticket_id","visit_id","table","total_paise","state","status","message","record_path","employee_id","day","month","net_paise","guest_count","received_paise","balance_paise") if k in result}
                    details.update({k:data[k] for k in ("employee_id","ticket_id","visit_id","audit_id","request_id","item_id") if type(data.get(k)) is int})
                    key=request_key if request_table else None
                    event_key=path+":"+key if isinstance(key,str) else None
                    if path == "/api/cancel-operation":
                        payload=data.get("payload",{})
                        event_key=path+":"+str(payload.get("request_key",""))
                    audit(db,actor,path.removeprefix("/api/"),details,event_key)
            self.send_json(result)
        except ApiError as err:
            self.send_json({"error": err.message}, err.status)
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError, TypeError):
            self.send_json({"error": "Invalid request"}, 400)
        except sqlite3.Error:
            self.send_json({"error": "Database busy or unavailable; please retry the SAME request"}, 503)
        except (BrokenPipeError,ConnectionResetError):
            pass
        except Exception:
            self.report_error()
        finally:
            self._locked_user=None


class HotelServer(ThreadingHTTPServer):
    # Windows must reject a second server on the same port.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


if __name__ == "__main__":
    verify_frontend(ROOT)
    init()
    with closing(connect()) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise SystemExit("Database integrity check failed. Keep the database and contact support before restarting.")
    if "--self-check" in sys.argv:
        print(json.dumps({"product":PRODUCT,"version":VERSION,"install_id":SETTINGS["install_id"],"healthy":True}))
        raise SystemExit(0)
    try:
        server = HotelServer((HOST, PORT), Handler)
    except OSError as err:
        raise SystemExit(f"Cannot start on port {PORT}: {err}\nStop the previous hotel server and start again.")
    print("\nStaff sign-in uses an individual Login ID and personal PIN.",flush=True)
    with closing(connect()) as db:
        first=db.execute("SELECT must_change FROM staff_accounts WHERE username='manager'").fetchone()
    if first and first["must_change"]:
        print("Initial manager Login ID: manager. Use the manager setup PIN, then set a new personal PIN.",flush=True)
    print("Manager: Employees & Salary > Login access creates/resets staff accounts.",flush=True)
    print(f"\nOpen http://localhost:{PORT} on this PC", flush=True)
    print("Other staff devices: open http://YOUR-PC-LAN-IP:" + str(PORT), flush=True)
    print("Keep this terminal open. Press Ctrl+C to stop.\n", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nHotel server stopped.", flush=True)
    finally:
        server.server_close()
