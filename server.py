#!/usr/bin/env python3
"""Baby Outlet backend, phase 1. Python 3.9+, standard library only (no installs).

Run:  python3 server.py      (see README.md for settings)
"""
import hashlib, hmac, json, mimetypes, os, queue, re, secrets, sqlite3, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Database: SQLite file by default; Postgres (for example Neon) when DATABASE_URL is set.
DATABASE_URL = os.environ.get("DATABASE_URL", "")
PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
if PG:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        raise SystemExit("DATABASE_URL is set, so the 'psycopg' package is needed. Run: pip install -r requirements.txt")
    INTEGRITY_ERRORS = (psycopg.IntegrityError,)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
LIKE = "ILIKE" if PG else "LIKE"                      # case-insensitive search
FOR_UPDATE = " FOR UPDATE" if PG else ""              # row locks inside order and stock changes
PK = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY"
BIG = "BIGINT" if PG else "INTEGER"
DAY_SQL = "to_char(to_timestamp(created_at) AT TIME ZONE 'UTC','YYYY-MM-DD')" if PG else "date(created_at,'unixepoch')"
MONTH_SQL = "to_char(to_timestamp(created_at) AT TIME ZONE 'UTC','YYYY-MM')" if PG else "strftime('%Y-%m',created_at,'unixepoch')"

BASE = Path(__file__).resolve().parent
DB_PATH = os.environ.get("DB_PATH", str(BASE / "babyoutlet.db"))
PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "127.0.0.1")
WEBHOOK_SECRET = os.environ.get("PAYMENT_WEBHOOK_SECRET", "")
# Online methods stay off until a real bank integration verifies payments.
ONLINE_PAYMENTS = {m for m in os.environ.get("ONLINE_PAYMENTS", "").split(",") if m in ("aba", "acleda", "khqr")}
MAX_BODY = 1_000_000
SESSION_SECONDS = 14 * 86400
STATUSES = ["pending", "confirmed", "processing", "shipping", "delivered", "cancelled"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id {PK}, name TEXT NOT NULL, phone TEXT, email TEXT UNIQUE NOT NULL,
 pw_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'customer' CHECK(role IN('customer','admin')), created_at {BIG} NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires_at {BIG} NOT NULL);
CREATE TABLE IF NOT EXISTS categories(id {PK}, slug TEXT UNIQUE NOT NULL, name_en TEXT NOT NULL, name_km TEXT NOT NULL, emoji TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS products(id {PK}, category_id INTEGER NOT NULL REFERENCES categories(id),
 name_en TEXT NOT NULL, name_km TEXT NOT NULL DEFAULT '', description TEXT DEFAULT '',
 price_cents INTEGER NOT NULL CHECK(price_cents>=0), orig_cents INTEGER NOT NULL CHECK(orig_cents>=0),
 emoji TEXT DEFAULT '', image_url TEXT DEFAULT '', stock INTEGER NOT NULL DEFAULT 0 CHECK(stock>=0),
 sold INTEGER NOT NULL DEFAULT 0, rating REAL NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, created_at {BIG} NOT NULL);
CREATE TABLE IF NOT EXISTS addresses(id {PK}, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 label TEXT DEFAULT '', province TEXT NOT NULL, district TEXT DEFAULT '', commune TEXT DEFAULT '', line TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wishlist(user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE, PRIMARY KEY(user_id, product_id));
CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, percent INTEGER NOT NULL CHECK(percent BETWEEN 1 AND 90),
 min_cents INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, expires_at {BIG});
CREATE TABLE IF NOT EXISTS orders(id {PK}, user_id INTEGER REFERENCES users(id), name TEXT NOT NULL, phone TEXT NOT NULL,
 province TEXT NOT NULL, district TEXT DEFAULT '', commune TEXT DEFAULT '', address TEXT NOT NULL, instructions TEXT DEFAULT '',
 subtotal_cents INTEGER NOT NULL, discount_cents INTEGER NOT NULL, delivery_cents INTEGER NOT NULL, total_cents INTEGER NOT NULL,
 coupon_code TEXT, payment_method TEXT NOT NULL, payment_status TEXT NOT NULL DEFAULT 'unpaid', status TEXT NOT NULL DEFAULT 'pending',
 lookup_token TEXT NOT NULL, created_at {BIG} NOT NULL);
CREATE TABLE IF NOT EXISTS order_items(id {PK}, order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
 product_id INTEGER NOT NULL REFERENCES products(id), name TEXT NOT NULL, unit_cents INTEGER NOT NULL, qty INTEGER NOT NULL CHECK(qty>0));
CREATE TABLE IF NOT EXISTS payments(id {PK}, order_id INTEGER NOT NULL REFERENCES orders(id), method TEXT NOT NULL,
 status TEXT NOT NULL, reference TEXT, amount_cents INTEGER NOT NULL, created_at {BIG} NOT NULL);
CREATE TABLE IF NOT EXISTS inventory_moves(id {PK}, product_id INTEGER NOT NULL, delta INTEGER NOT NULL,
 reason TEXT NOT NULL, order_id INTEGER, created_at {BIG} NOT NULL);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at);
CREATE INDEX IF NOT EXISTS idx_products_cat ON products(category_id);
"""

SCHEMA = SCHEMA.replace("{PK}", PK).replace("{BIG}", BIG)

SEED_CATS = [("dia", "Baby Diapers", "កន្ទបទារក", "🧷"), ("milk", "Milk Powder", "ទឹកដោះគោម្សៅ", "🍼"),
             ("skin", "Baby Skincare", "ថែរក្សាស្បែកទារក", "🧴"), ("food", "Baby Food", "អាហារទារក", "🥣"),
             ("acc", "Baby Accessories", "គ្រឿងប្រើប្រាស់ទារក", "🧣"), ("toy", "Baby Toys", "ក្មេងលេងទារក", "🧸"),
             ("mom", "Mom & Baby Care", "ថែទាំម្តាយ និងកូន", "🤱")]
# (category slug, English, Khmer, price $, original $, rating, sold, emoji, stock)
SEED_PRODUCTS = [
    ("dia", "Newborn Diapers 60 pcs", "កន្ទបទារកទើបនឹងកើត ៦០ ដុំ", 12.5, 15.9, 4.8, 1240, "🧷", 80),
    ("dia", "Pants Diapers L, 44 pcs", "ខោកន្ទបទារក ទំហំ L ៤៤ ដុំ", 16, 19.5, 4.7, 980, "👶", 60),
    ("milk", "Infant Formula Stage 1, 800 g", "ទឹកដោះគោម្សៅ ដំណាក់កាល ១ ៨០០ ក្រ", 28, 32, 4.9, 2100, "🍼", 40),
    ("milk", "Growing-Up Milk Stage 3, 900 g", "ទឹកដោះគោម្សៅ ដំណាក់កាល ៣ ៩០០ ក្រ", 26.5, 30, 4.6, 760, "🥛", 35),
    ("skin", "Gentle Baby Lotion 250 ml", "ឡូសិនទារកទន់ភ្លន់ ២៥០ មល", 6.9, 8.5, 4.8, 1530, "🧴", 90),
    ("skin", "Baby Shampoo & Wash 400 ml", "សាប៊ូកក់សក់ និងងូតទឹកទារក ៤០០ មល", 7.5, 9, 4.7, 890, "🛁", 70),
    ("food", "Organic Rice Cereal 200 g", "បបរអង្ករសរីរាង្គ ២០០ ក្រ", 5.2, 6.2, 4.5, 640, "🥣", 50),
    ("food", "Fruit Puree Pouches (6 pcs)", "ផ្លែឈើកិនសម្រាប់ទារក ៦ កញ្ចប់", 7.8, 9.9, 4.6, 420, "🍎", 45),
    ("acc", "Silicone Feeding Bottle 240 ml", "ដបបៅស៊ីលីកុន ២៤០ មល", 9.9, 12, 4.8, 1100, "🍼", 55),
    ("acc", "Soft Cotton Swaddle Blanket", "ភួយរុំទារកកប្បាស", 11, 14, 4.7, 530, "🧣", 30),
    ("toy", "Stacking Rings Toy", "របស់លេងរង្វង់ជង់", 8.5, 11, 4.6, 710, "🧸", 40),
    ("toy", "Musical Activity Rattle", "ហ្វូកទារកមានតន្ត្រី", 6.5, 8, 4.5, 380, "🔔", 40),
    ("mom", "Nursing Pads, 60 pcs", "បន្ទះស្រូបទឹកដោះម្តាយ ៦០ ដុំ", 7.2, 9, 4.7, 610, "🌸", 50),
    ("mom", "Postpartum Care Set", "កញ្ចប់ថែទាំក្រោយសម្រាល", 19.9, 25, 4.8, 290, "🤱", 25)]


# ---------- helpers ----------
class ApiError(Exception):
    def __init__(self, status, msg):
        self.status, self.msg = status, msg


def need(cond, msg, status=400):
    if not cond:
        raise ApiError(status, msg)


def now():
    return int(time.time())


class Cur:
    """Same small interface for SQLite and Postgres results."""
    def __init__(self, cur):
        self.cur = cur

    def fetchone(self):
        return self.cur.fetchone()

    def fetchall(self):
        return self.cur.fetchall()

    def scalar(self):
        row = self.cur.fetchone()
        if row is None:
            return None
        return next(iter(row.values())) if PG else row[0]

    @property
    def rowcount(self):
        return self.cur.rowcount

    def __iter__(self):
        return iter(self.cur.fetchall())


class Db:
    def __init__(self, raw):
        self.raw, self.used = raw, time.time()

    def execute(self, sql, args=()):
        if PG:
            sql = sql.replace("?", "%s")
        return Cur(self.raw.execute(sql, tuple(args)))

    def insert(self, sql, args=()):
        """Run an INSERT and return the new row's id."""
        if PG:
            return self.execute(sql + " RETURNING id", args).scalar()
        return self.raw.execute(sql, tuple(args)).lastrowid

    def begin(self):
        self.execute("BEGIN" if PG else "BEGIN IMMEDIATE")

    def commit(self):
        self.execute("COMMIT")

    def rollback(self):
        self.execute("ROLLBACK")

    def close(self):
        try:
            self.raw.close()
        except Exception:
            pass


_POOL = queue.LifoQueue(maxsize=6)


def _new_conn():
    if PG:
        raw = psycopg.connect(DATABASE_URL, autocommit=True, row_factory=dict_row, prepare_threshold=None, connect_timeout=20)
    else:
        raw = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys=ON")
    return Db(raw)


def acquire():
    if not PG:
        return _new_conn()
    while True:
        try:
            db = _POOL.get_nowait()
        except queue.Empty:
            return _new_conn()
        if time.time() - db.used > 20:  # idle for a while: make sure the link is still alive
            try:
                db.execute("SELECT 1").fetchone()
            except Exception:
                db.close()
                continue
        return db


def release(db, broken=False):
    if broken or not PG:
        db.close()
        return
    db.used = time.time()
    try:
        _POOL.put_nowait(db)
    except queue.Full:
        db.close()


def hash_pw(pw):
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$%s$%s" % (salt.hex(), h.hex())


def check_pw(pw, stored):
    try:
        _, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


def text(v, label, maxlen=200, required=True):
    if v is None or v == "":
        need(not required, "%s is required" % label)
        return ""
    need(isinstance(v, str), "%s must be text" % label)
    v = v.strip()
    need("\x00" not in v, "%s has an invalid character" % label)
    need(len(v) <= maxlen, "%s is too long (max %d)" % (label, maxlen))
    need(v or not required, "%s is required" % label)
    return v


def integer(v, label, lo=0, hi=10 ** 9):
    need(isinstance(v, int) and not isinstance(v, bool), "%s must be a whole number" % label)
    need(lo <= v <= hi, "%s must be between %d and %d" % (label, lo, hi))
    return v


def phone_ok(p):
    need(re.fullmatch(r"[+0-9 \-]{8,20}", p) and 8 <= len(re.sub(r"\D", "", p)) <= 15, "Phone number looks invalid")
    return p


def email_ok(e):
    e = text(e, "Email", 120).lower()
    need(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e), "Email looks invalid")
    return e


def password_ok(p):
    need(isinstance(p, str) and 8 <= len(p) <= 128 and "\x00" not in p, "Password must be 8 to 128 characters")
    return p


def money(cents):
    return round(cents / 100, 2)


def product_json(r):
    return {"id": r["id"], "category_id": r["category_id"], "category": r["slug"] if "slug" in r.keys() else None,
            "name_en": r["name_en"], "name_km": r["name_km"], "description": r["description"],
            "price_cents": r["price_cents"], "orig_cents": r["orig_cents"],
            "discount_percent": round((1 - r["price_cents"] / r["orig_cents"]) * 100) if r["orig_cents"] else 0,
            "emoji": r["emoji"], "image_url": r["image_url"], "stock": r["stock"], "sold": r["sold"],
            "rating": r["rating"], "active": bool(r["active"]), "created_at": r["created_at"]}


def order_json(db, o, with_token=False):
    items = [dict(i) for i in db.execute("SELECT product_id,name,unit_cents,qty FROM order_items WHERE order_id=?", (o["id"],))]
    d = {k: o[k] for k in ("id", "name", "phone", "province", "district", "commune", "address", "instructions",
                           "subtotal_cents", "discount_cents", "delivery_cents", "total_cents", "coupon_code",
                           "payment_method", "payment_status", "status", "created_at")}
    d["items"] = items
    d["statuses"] = STATUSES
    if with_token:
        d["lookup_token"] = o["lookup_token"]
    return d


def init_db():
    db = acquire()
    if not PG:
        db.execute("PRAGMA journal_mode=WAL")
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            db.execute(stmt)
    if not db.execute("SELECT 1 FROM categories LIMIT 1").fetchone():
        for slug, en, km, em in SEED_CATS:
            db.execute("INSERT INTO categories(slug,name_en,name_km,emoji) VALUES(?,?,?,?)", (slug, en, km, em))
        for slug, en, km, price, orig, rating, sold, em, stock in SEED_PRODUCTS:
            cid = db.execute("SELECT id FROM categories WHERE slug=?", (slug,)).fetchone()["id"]
            db.execute("INSERT INTO products(category_id,name_en,name_km,price_cents,orig_cents,rating,sold,emoji,stock,created_at)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?)", (cid, en, km, round(price * 100), round(orig * 100), rating, sold, em, stock, now()))
        db.execute("INSERT INTO coupons(code,percent,min_cents) VALUES('BABY10',10,0)")
    if not db.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
        email = os.environ.get("ADMIN_EMAIL", "admin@babyoutlet.local").lower()
        pw = os.environ.get("ADMIN_PASSWORD") or secrets.token_urlsafe(12)
        db.execute("INSERT INTO users(name,email,pw_hash,role,created_at) VALUES('Admin',?,?,'admin',?)", (email, hash_pw(pw), now()))
        if not os.environ.get("ADMIN_PASSWORD"):
            print("\n*** First run: admin login is  %s  /  %s  (shown once, change it) ***\n" % (email, pw))
    if os.environ.get("RESET_ADMIN") == "1":  # one-time switch: sets the admin login from ADMIN_EMAIL / ADMIN_PASSWORD
        try:
            em = email_ok(os.environ.get("ADMIN_EMAIL", ""))
            pw = password_ok(os.environ.get("ADMIN_PASSWORD", ""))
            adm = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
            db.execute("UPDATE users SET email=?, pw_hash=? WHERE id=?", (em, hash_pw(pw), adm["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?", (adm["id"],))
            print("\n*** Admin login reset to %s. Remove RESET_ADMIN now so it does not repeat. ***\n" % em)
        except ApiError as e:
            print("\n*** Admin reset skipped: %s ***\n" % e.msg)
        except INTEGRITY_ERRORS:
            print("\n*** Admin reset skipped: that email already belongs to a customer account. ***\n")
    release(db)


# ---------- routing ----------
ROUTES = []
FAILS = {}


def route(method, pattern, auth=None):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), auth, fn))
        return fn
    return deco


class Ctx:
    def __init__(self, db, user, body, raw, query, ip, headers):
        self.db, self.user, self.body, self.raw, self.query, self.ip, self.headers = db, user, body, raw, query, ip, headers


def new_session(db, uid):
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions VALUES(?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), uid, now() + SESSION_SECONDS))
    return token


def throttle(key):
    t = now()
    FAILS[key] = [x for x in FAILS.get(key, []) if t - x < 900]
    need(len(FAILS[key]) < 10, "Too many attempts. Try again in 15 minutes.", 429)


# ---------- auth & account ----------
@route("POST", "/api/auth/register")
def register(c):
    b = c.body
    email = email_ok(b.get("email"))
    name = text(b.get("name"), "Name", 80)
    phone = phone_ok(text(b.get("phone"), "Phone", 20)) if b.get("phone") else ""
    need(not c.db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone(), "That email is already registered", 409)
    uid = c.db.insert("INSERT INTO users(name,phone,email,pw_hash,created_at) VALUES(?,?,?,?,?)",
                      (name, phone, email, hash_pw(password_ok(b.get("password"))), now()))
    return 201, {"token": new_session(c.db, uid), "user": {"id": uid, "name": name, "email": email, "role": "customer"}}


@route("POST", "/api/auth/login")
def login(c):
    email = text(c.body.get("email"), "Email", 120).lower()
    key = c.ip + "|" + email
    throttle(key)
    u = c.db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    pw = c.body.get("password")
    if not u or not isinstance(pw, str) or not check_pw(pw, u["pw_hash"]):
        FAILS.setdefault(key, []).append(now())
        raise ApiError(401, "Wrong email or password")
    FAILS.pop(key, None)
    return 200, {"token": new_session(c.db, u["id"]), "user": {"id": u["id"], "name": u["name"], "email": u["email"], "role": u["role"]}}


@route("POST", "/api/auth/logout", "user")
def logout(c):
    tok = c.headers.get("Authorization", "")[7:]
    c.db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(tok.encode()).hexdigest(),))
    return 200, {"ok": True}


@route("GET", "/api/me", "user")
def me(c):
    u = c.user
    return 200, {"id": u["id"], "name": u["name"], "email": u["email"], "phone": u["phone"], "role": u["role"]}


@route("PATCH", "/api/me", "user")
def me_update(c):
    name = text(c.body.get("name", c.user["name"]), "Name", 80)
    phone = phone_ok(text(c.body.get("phone"), "Phone", 20)) if c.body.get("phone") else c.user["phone"]
    c.db.execute("UPDATE users SET name=?, phone=? WHERE id=?", (name, phone, c.user["id"]))
    return 200, {"ok": True}


@route("POST", "/api/me/password", "user")
def change_pw(c):
    need(check_pw(str(c.body.get("current_password", "")), c.user["pw_hash"]), "Current password is wrong", 403)
    c.db.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_pw(password_ok(c.body.get("new_password"))), c.user["id"]))
    c.db.execute("DELETE FROM sessions WHERE user_id=?", (c.user["id"],))  # sign out everywhere
    return 200, {"token": new_session(c.db, c.user["id"])}


@route("GET", "/api/me/addresses", "user")
def addr_list(c):
    return 200, {"addresses": [dict(r) for r in c.db.execute("SELECT * FROM addresses WHERE user_id=?", (c.user["id"],))]}


@route("POST", "/api/me/addresses", "user")
def addr_add(c):
    b = c.body
    new_id = c.db.insert("INSERT INTO addresses(user_id,label,province,district,commune,line) VALUES(?,?,?,?,?,?)",
                       (c.user["id"], text(b.get("label"), "Label", 40, False), text(b.get("province"), "Province", 60),
                        text(b.get("district"), "District", 60, False), text(b.get("commune"), "Commune", 60, False), text(b.get("line"), "Address", 250)))
    return 201, {"id": new_id}


@route("DELETE", r"/api/me/addresses/(\d+)", "user")
def addr_del(c, aid):
    c.db.execute("DELETE FROM addresses WHERE id=? AND user_id=?", (aid, c.user["id"]))
    return 200, {"ok": True}


@route("GET", "/api/me/wishlist", "user")
def wish_list(c):
    rows = c.db.execute("SELECT p.*, c.slug FROM wishlist w JOIN products p ON p.id=w.product_id JOIN categories c ON c.id=p.category_id "
                        "WHERE w.user_id=? AND p.active=1", (c.user["id"],))
    return 200, {"products": [product_json(r) for r in rows]}


@route("PUT", r"/api/me/wishlist/(\d+)", "user")
def wish_add(c, pid):
    need(c.db.execute("SELECT 1 FROM products WHERE id=? AND active=1", (pid,)).fetchone(), "Product not found", 404)
    c.db.execute("INSERT INTO wishlist(user_id,product_id) VALUES(?,?) ON CONFLICT DO NOTHING", (c.user["id"], pid))
    return 200, {"ok": True}


@route("DELETE", r"/api/me/wishlist/(\d+)", "user")
def wish_del(c, pid):
    c.db.execute("DELETE FROM wishlist WHERE user_id=? AND product_id=?", (c.user["id"], pid))
    return 200, {"ok": True}


# ---------- catalog ----------
@route("GET", "/api/categories")
def categories(c):
    return 200, {"categories": [dict(r) for r in c.db.execute("SELECT * FROM categories ORDER BY id")]}


@route("GET", "/api/products")
def products(c):
    q, where, args = c.query, ["p.active=1"], []
    if q.get("cat"):
        where.append("c.slug=?"); args.append(q["cat"])
    if q.get("q"):
        where.append("(p.name_en %s ? OR p.name_km %s ?)" % (LIKE, LIKE)); args += ["%" + q["q"][:60] + "%"] * 2
    for key, col, op in (("min", "p.price_cents", ">="), ("max", "p.price_cents", "<=")):
        if q.get(key, "").isdigit():
            where.append("%s %s ?" % (col, op)); args.append(int(q[key]))
    order = {"new": "p.id DESC", "lo": "p.price_cents ASC", "hi": "p.price_cents DESC"}.get(q.get("sort"), "p.sold DESC")
    rows = c.db.execute("SELECT p.*, c.slug FROM products p JOIN categories c ON c.id=p.category_id WHERE %s ORDER BY %s" % (" AND ".join(where), order), args)
    return 200, {"products": [product_json(r) for r in rows]}


@route("GET", r"/api/products/(\d+)")
def product(c, pid):
    r = c.db.execute("SELECT p.*, c.slug FROM products p JOIN categories c ON c.id=p.category_id WHERE p.id=? AND p.active=1", (pid,)).fetchone()
    need(r, "Product not found", 404)
    return 200, product_json(r)


def coupon_discount(db, code, subtotal):
    if not code:
        return None, 0
    cp = db.execute("SELECT * FROM coupons WHERE code=? AND active=1", (str(code).strip().upper(),)).fetchone()
    need(cp and (not cp["expires_at"] or cp["expires_at"] > now()), "That coupon is not valid")
    need(subtotal >= cp["min_cents"], "Spend at least $%.2f to use this coupon" % money(cp["min_cents"]))
    return cp["code"], subtotal * cp["percent"] // 100


@route("POST", "/api/coupons/validate")
def coupon_validate(c):
    items = parse_items(c.body.get("items"))
    sub = sum(c.db.execute("SELECT price_cents FROM products WHERE id=? AND active=1", (i[0],)).fetchone()["price_cents"] * i[1]
              for i in items if c.db.execute("SELECT 1 FROM products WHERE id=? AND active=1", (i[0],)).fetchone())
    code, disc = coupon_discount(c.db, c.body.get("code"), sub)
    return 200, {"code": code, "discount_cents": disc}


# ---------- orders ----------
def parse_items(items):
    need(isinstance(items, list) and 1 <= len(items) <= 30, "Cart must have 1 to 30 items")
    merged = {}
    for it in items:
        need(isinstance(it, dict), "Invalid cart item")
        pid, qty = integer(it.get("product_id"), "Product", 1), integer(it.get("qty"), "Quantity", 1, 50)
        merged[pid] = merged.get(pid, 0) + qty
    need(all(q <= 50 for q in merged.values()), "Quantity per product is limited to 50")
    return list(merged.items())


def delivery_fee(province, after_discount):
    if after_discount >= 3000:
        return 0
    return 150 if province.strip().lower() in ("phnom penh", "ភ្នំពេញ", "pp") else 300


@route("POST", "/api/orders")
def create_order(c):
    b = c.body
    items = parse_items(b.get("items"))
    name, phone = text(b.get("name"), "Name", 80), phone_ok(text(b.get("phone"), "Phone", 20))
    province, address = text(b.get("province"), "Province", 60), text(b.get("address"), "Address", 250)
    method = b.get("payment_method", "cod")
    need(method == "cod" or method in ONLINE_PAYMENTS, "That payment method is not available yet")
    c.db.begin()  # lock so stock checks and updates are atomic
    try:
        lines, sub = [], 0
        for pid, qty in sorted(items):  # same lock order every time avoids deadlocks
            p = c.db.execute("SELECT id,name_en,price_cents,stock FROM products WHERE id=? AND active=1" + FOR_UPDATE, (pid,)).fetchone()
            need(p, "A product in your cart is no longer available", 409)
            need(p["stock"] >= qty, "Not enough stock for %s (only %d left)" % (p["name_en"], p["stock"]), 409)
            lines.append((p, qty)); sub += p["price_cents"] * qty  # prices always come from the database
        code, disc = coupon_discount(c.db, b.get("coupon"), sub)
        fee = delivery_fee(province, sub - disc)
        total = sub - disc + fee
        token = secrets.token_hex(8)
        oid = c.db.insert(
            "INSERT INTO orders(user_id,name,phone,province,district,commune,address,instructions,subtotal_cents,discount_cents,delivery_cents,"
            "total_cents,coupon_code,payment_method,lookup_token,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (c.user["id"] if c.user else None, name, phone, province, text(b.get("district"), "District", 60, False),
             text(b.get("commune"), "Commune", 60, False), address, text(b.get("instructions"), "Instructions", 300, False),
             sub, disc, fee, total, code, method, token, now()))
        for p, qty in lines:
            c.db.execute("INSERT INTO order_items(order_id,product_id,name,unit_cents,qty) VALUES(?,?,?,?,?)", (oid, p["id"], p["name_en"], p["price_cents"], qty))
            c.db.execute("UPDATE products SET stock=stock-?, sold=sold+? WHERE id=?", (qty, qty, p["id"]))
            c.db.execute("INSERT INTO inventory_moves(product_id,delta,reason,order_id,created_at) VALUES(?,?,?,?,?)", (p["id"], -qty, "order", oid, now()))
        c.db.execute("INSERT INTO payments(order_id,method,status,amount_cents,created_at) VALUES(?,?,?,?,?)",
                     (oid, method, "awaiting" if method != "cod" else "cod_pending", total, now()))
        c.db.commit()
    except BaseException:
        c.db.rollback()
        raise
    return 201, order_json(c.db, c.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone(), with_token=True)


@route("GET", "/api/orders", "user")
def my_orders(c):
    rows = c.db.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 100", (c.user["id"],))
    return 200, {"orders": [order_json(c.db, r) for r in rows]}


@route("GET", r"/api/orders/(\d+)")
def get_order(c, oid):
    o = c.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    tok = c.query.get("token", "")
    owner = c.user and (c.user["role"] == "admin" or o and o["user_id"] == c.user["id"])
    need(o and (owner or (tok and hmac.compare_digest(tok, o["lookup_token"]))), "Order not found", 404)
    return 200, order_json(c.db, o)


@route("POST", "/api/payments/webhook")
def payment_webhook(c):
    need(WEBHOOK_SECRET, "Online payments are not configured", 501)
    sig = c.headers.get("X-Signature", "")
    need(hmac.compare_digest(sig, hmac.new(WEBHOOK_SECRET.encode(), c.raw, hashlib.sha256).hexdigest()), "Bad signature", 401)
    b = c.body
    oid = integer(b.get("order_id"), "Order", 1)
    c.db.begin()
    try:
        o = c.db.execute("SELECT * FROM orders WHERE id=?" + FOR_UPDATE, (oid,)).fetchone()
        need(o, "Order not found", 404)
        need(b.get("status") == "paid" and b.get("amount_cents") == o["total_cents"], "Payment does not match the order")
        c.db.execute("UPDATE orders SET payment_status='paid' WHERE id=?", (o["id"],))
        c.db.execute("UPDATE payments SET status='paid', reference=? WHERE order_id=?", (text(b.get("reference"), "Reference", 80), o["id"]))
        c.db.commit()
    except BaseException:
        c.db.rollback()
        raise
    return 200, {"ok": True}


# ---------- admin ----------
PRODUCT_FIELDS = {"category_id": (int, 1, 10 ** 6), "name_en": (str, 150), "name_km": (str, 150), "description": (str, 2000),
                  "price_cents": (int, 0, 10 ** 8), "orig_cents": (int, 0, 10 ** 8), "emoji": (str, 8), "image_url": (str, 300), "stock": (int, 0, 10 ** 6)}


def clean_product(b, partial):
    out = {}
    for k, spec in PRODUCT_FIELDS.items():
        if k not in b:
            need(partial or k not in ("category_id", "name_en", "price_cents"), "%s is required" % k)
            continue
        out[k] = integer(b[k], k, spec[1], spec[2]) if spec[0] is int else text(b[k], k, spec[1], k == "name_en")
    return out


@route("POST", "/api/admin/products", "admin")
def admin_product_add(c):
    f = clean_product(c.body, False)
    f.setdefault("orig_cents", f["price_cents"])
    need(c.db.execute("SELECT 1 FROM categories WHERE id=?", (f["category_id"],)).fetchone(), "Category not found")
    cols = list(f) + ["created_at"]
    new_id = c.db.insert("INSERT INTO products(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), list(f.values()) + [now()])
    return 201, {"id": new_id}


@route("PATCH", r"/api/admin/products/(\d+)", "admin")
def admin_product_edit(c, pid):
    f = clean_product(c.body, True)
    if "active" in c.body:
        f["active"] = 1 if c.body["active"] else 0
    need(f, "Nothing to update")
    cur = c.db.execute("UPDATE products SET %s WHERE id=?" % ",".join(k + "=?" for k in f), list(f.values()) + [pid])
    need(cur.rowcount, "Product not found", 404)
    if "stock" in f:
        c.db.execute("INSERT INTO inventory_moves(product_id,delta,reason,created_at) VALUES(?,0,'admin_set_stock',?)", (pid, now()))
    return 200, {"ok": True}


@route("DELETE", r"/api/admin/products/(\d+)", "admin")
def admin_product_del(c, pid):  # hidden, not erased, so old orders keep their history
    c.db.execute("UPDATE products SET active=0 WHERE id=?", (pid,))
    return 200, {"ok": True}


@route("GET", "/api/admin/products", "admin")
def admin_products(c):
    rows = c.db.execute("SELECT p.*, c.slug FROM products p JOIN categories c ON c.id=p.category_id ORDER BY p.id DESC")
    return 200, {"products": [product_json(r) for r in rows]}


@route("POST", "/api/admin/categories", "admin")
def admin_cat_add(c):
    b = c.body
    slug = text(b.get("slug"), "Slug", 30)
    need(re.fullmatch(r"[a-z0-9-]+", slug), "Slug may use a-z, 0-9 and dashes")
    new_id = c.db.insert("INSERT INTO categories(slug,name_en,name_km,emoji) VALUES(?,?,?,?)",
                       (slug, text(b.get("name_en"), "English name", 80), text(b.get("name_km"), "Khmer name", 80, False), text(b.get("emoji"), "Emoji", 8, False)))
    return 201, {"id": new_id}


@route("GET", "/api/admin/orders", "admin")
def admin_orders(c):
    q, where, args = c.query, ["1=1"], []
    if q.get("status") in STATUSES:
        where.append("status=?"); args.append(q["status"])
    if q.get("q"):
        where.append("(CAST(id AS TEXT)=? OR name %s ? OR phone %s ?)" % (LIKE, LIKE)); args += [q["q"], "%" + q["q"] + "%", "%" + q["q"] + "%"]
    for key, op, end in (("from", ">=", 0), ("to", "<", 86400)):
        if q.get(key):
            try:
                ts = int(datetime.strptime(q[key], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) + end
            except ValueError:
                raise ApiError(400, "Dates must look like 2026-12-31")
            where.append("created_at %s ?" % op); args.append(ts)
    rows = c.db.execute("SELECT * FROM orders WHERE %s ORDER BY id DESC LIMIT 200" % " AND ".join(where), args)
    return 200, {"orders": [order_json(c.db, r) for r in rows]}


@route("PATCH", r"/api/admin/orders/(\d+)", "admin")
def admin_order_update(c, oid):
    status = c.body.get("status")
    need(status in STATUSES, "Status must be one of: " + ", ".join(STATUSES))
    c.db.begin()
    try:
        o = c.db.execute("SELECT * FROM orders WHERE id=?" + FOR_UPDATE, (oid,)).fetchone()
        need(o, "Order not found", 404)
        need(o["status"] not in ("delivered", "cancelled"), "This order is already closed")
        if status == "cancelled":  # put the stock back
            for it in c.db.execute("SELECT product_id,qty FROM order_items WHERE order_id=?", (oid,)).fetchall():
                c.db.execute("UPDATE products SET stock=stock+?, sold=CASE WHEN sold>=? THEN sold-? ELSE 0 END WHERE id=?", (it["qty"], it["qty"], it["qty"], it["product_id"]))
                c.db.execute("INSERT INTO inventory_moves(product_id,delta,reason,order_id,created_at) VALUES(?,?,?,?,?)", (it["product_id"], it["qty"], "order_cancelled", oid, now()))
        c.db.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
        if status == "delivered" and o["payment_method"] == "cod":  # cash collected at the door
            c.db.execute("UPDATE orders SET payment_status='paid' WHERE id=?", (oid,))
            c.db.execute("UPDATE payments SET status='paid' WHERE order_id=?", (oid,))
        c.db.commit()
    except BaseException:
        c.db.rollback()
        raise
    return 200, {"ok": True}


@route("GET", "/api/admin/customers", "admin")
def admin_customers(c):
    rows = c.db.execute("SELECT u.id,u.name,u.email,u.phone,u.created_at, COUNT(o.id) AS orders, COALESCE(SUM(CASE WHEN o.status!='cancelled' THEN o.total_cents END),0) AS spent_cents "
                        "FROM users u LEFT JOIN orders o ON o.user_id=u.id WHERE u.role='customer' GROUP BY u.id ORDER BY u.id DESC LIMIT 200")
    return 200, {"customers": [dict(r) for r in rows]}


@route("GET", r"/api/admin/customers/(\d+)", "admin")
def admin_customer(c, uid):
    u = c.db.execute("SELECT id,name,email,phone,created_at FROM users WHERE id=? AND role='customer'", (uid,)).fetchone()
    need(u, "Customer not found", 404)
    orders = [order_json(c.db, r) for r in c.db.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC", (uid,))]
    return 200, {"customer": dict(u), "orders": orders}


@route("GET", "/api/admin/coupons", "admin")
def admin_coupons(c):
    return 200, {"coupons": [dict(r) for r in c.db.execute("SELECT * FROM coupons ORDER BY code")]}


@route("POST", "/api/admin/coupons", "admin")
def admin_coupon_add(c):
    b = c.body
    code = text(b.get("code"), "Code", 24).upper()
    need(re.fullmatch(r"[A-Z0-9]+", code), "Code may use letters and digits only")
    need(not c.db.execute("SELECT 1 FROM coupons WHERE code=?", (code,)).fetchone(), "That code already exists", 409)
    c.db.execute("INSERT INTO coupons(code,percent,min_cents,expires_at) VALUES(?,?,?,?)",
                 (code, integer(b.get("percent"), "Percent", 1, 90), integer(b.get("min_cents", 0), "Minimum", 0), integer(b["expires_at"], "Expiry", 1) if b.get("expires_at") else None))
    return 201, {"code": code}


@route("PATCH", r"/api/admin/coupons/([A-Za-z0-9]+)", "admin")
def admin_coupon_toggle(c, code):
    cur = c.db.execute("UPDATE coupons SET active=? WHERE code=?", (1 if c.body.get("active") else 0, str(code).upper()))
    need(cur.rowcount, "Coupon not found", 404)
    return 200, {"ok": True}


@route("GET", "/api/admin/stats", "admin")
def admin_stats(c):
    one = lambda sql, *a: c.db.execute(sql, a).scalar()
    since = now() - 30 * 86400
    return 200, {
        "total_sales_cents": one("SELECT COALESCE(SUM(total_cents),0) FROM orders WHERE status!='cancelled'"),
        "paid_cents": one("SELECT COALESCE(SUM(total_cents),0) FROM orders WHERE payment_status='paid'"),
        "total_orders": one("SELECT COUNT(*) FROM orders"),
        "total_customers": one("SELECT COUNT(*) FROM users WHERE role='customer'"),
        "total_products": one("SELECT COUNT(*) FROM products WHERE active=1"),
        "daily": [dict(r) for r in c.db.execute("SELECT " + DAY_SQL + " AS day, SUM(total_cents) AS cents, COUNT(*) AS orders FROM orders "
                                                "WHERE status!='cancelled' AND created_at>=? GROUP BY day ORDER BY day", (since,))],
        "monthly": [dict(r) for r in c.db.execute("SELECT " + MONTH_SQL + " AS month, SUM(total_cents) AS cents FROM orders "
                                                  "WHERE status!='cancelled' GROUP BY month ORDER BY month DESC LIMIT 12")],
        "best_sellers": [dict(r) for r in c.db.execute("SELECT id,name_en,sold FROM products WHERE active=1 ORDER BY sold DESC LIMIT 5")],
        "low_stock": [dict(r) for r in c.db.execute("SELECT id,name_en,stock FROM products WHERE active=1 AND stock<=10 ORDER BY stock LIMIT 10")],
        "recent_orders": [order_json(c.db, r) for r in c.db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 8")]}


# ---------- HTTP layer ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "BabyOutlet"

    def send_json(self, status, data):
        raw = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def static(self, path):
        root = (BASE / "public").resolve()
        f = (root / ({"/": "index.html", "": "index.html", "/admin": "admin.html"}.get(path) or path.lstrip("/"))).resolve()
        if root not in f.parents and f != root / "index.html" or not f.is_file():
            return self.send_json(404, {"error": "Not found"})
        data = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", (mimetypes.guess_type(f.name)[0] or "application/octet-stream") + "; charset=utf-8" if f.suffix in (".html", ".js", ".css") else (mimetypes.guess_type(f.name)[0] or "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            return self.static(url.path) if method == "GET" else self.send_json(405, {"error": "Method not allowed"})
        db = acquire()
        broken = False
        try:
            length = int(self.headers.get("Content-Length") or 0)
            need(0 <= length <= MAX_BODY, "Request too large", 413)
            raw = self.rfile.read(length) if length else b""
            body = {}
            if raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    raise ApiError(400, "Body must be valid JSON")
                need(isinstance(body, dict), "Body must be a JSON object")
            user, auth = None, self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                user = db.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>?",
                                  (hashlib.sha256(auth[7:].encode()).hexdigest(), now())).fetchone()
            path_known = False
            for m, rx, need_auth, fn in ROUTES:
                hit = rx.match(url.path)
                if not hit:
                    continue
                path_known = True
                if m != method:
                    continue
                if need_auth:
                    need(user, "Please log in", 401)
                    need(need_auth != "admin" or user["role"] == "admin", "Admins only", 403)
                q = {k: v[0].replace("\x00", "") for k, v in parse_qs(url.query).items()}
                ctx = Ctx(db, user, body, raw, q, self.client_address[0], self.headers)
                params = [int(g) if g.isdigit() else g for g in hit.groups()]
                status, data = fn(ctx, *params)
                return self.send_json(status, data)
            raise ApiError(405 if path_known else 404, "Method not allowed" if path_known else "Not found")
        except ApiError as e:
            self.send_json(e.status, {"error": e.msg})
        except INTEGRITY_ERRORS:
            self.send_json(409, {"error": "That change conflicts with existing data"})
        except Exception as e:  # never leak internals to the client
            broken = True
            print("ERROR", method, self.path, repr(e))
            self.send_json(500, {"error": "Something went wrong. Please try again."})
        finally:
            release(db, broken)

    do_GET = lambda self: self.handle_any("GET")
    do_POST = lambda self: self.handle_any("POST")
    do_PATCH = lambda self: self.handle_any("PATCH")
    do_PUT = lambda self: self.handle_any("PUT")
    do_DELETE = lambda self: self.handle_any("DELETE")

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    init_db()
    print("Baby Outlet backend running at http://%s:%d" % (HOST, PORT))
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
