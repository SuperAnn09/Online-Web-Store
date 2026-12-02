#!/usr/bin/env python3
"""Starts the server on a temporary database and checks the main flows. Run: python3 smoke_test.py"""
import hashlib, hmac, json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error

PORT, ADMIN_PW = "8765", "test-admin-pass-1"
tmp = tempfile.mkdtemp()
env = dict(os.environ, PORT=PORT, DB_PATH=os.path.join(tmp, "t.db"), ADMIN_EMAIL="boss@shop.test", ADMIN_PASSWORD=ADMIN_PW,
           PAYMENT_WEBHOOK_SECRET="s3cret", ONLINE_PAYMENTS="khqr")
srv = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")], env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
URL = "http://127.0.0.1:" + PORT
fails = 0


def call(method, path, body=None, token=None, headers=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(URL + path, data=data, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def check(name, cond):
    global fails
    print(("PASS  " if cond else "FAIL  ") + name)
    fails += 0 if cond else 1


try:
    for _ in range(50):
        try:
            call("GET", "/api/categories"); break
        except Exception:
            time.sleep(0.2)
    s, d = call("GET", "/api/products"); check("lists 14 seeded products", s == 200 and len(d["products"]) == 14)
    s, d = call("GET", "/api/products?cat=milk&sort=hi"); check("category filter + sort", [p["category"] for p in d["products"]] == ["milk", "milk"] and d["products"][0]["price_cents"] > d["products"][1]["price_cents"])
    s, d = call("GET", "/api/products?q=lotion"); check("search", len(d["products"]) == 1)

    s, d = call("POST", "/api/auth/register", {"name": "Sokha", "email": "sokha@x.com", "password": "short"}); check("rejects weak password", s == 400)
    s, d = call("POST", "/api/auth/register", {"name": "Sokha", "email": "sokha@x.com", "password": "longenough1", "phone": "012 345 678"}); check("register", s == 201)
    cust = d["token"]
    s, d = call("POST", "/api/auth/register", {"name": "Dup", "email": "sokha@x.com", "password": "longenough1"}); check("duplicate email blocked", s == 409)
    s, d = call("POST", "/api/auth/login", {"email": "sokha@x.com", "password": "wrong-pass"}); check("wrong password rejected", s == 401)

    s, p = call("GET", "/api/products/1"); stock0 = p["stock"]
    order = {"items": [{"product_id": 1, "qty": 2}, {"product_id": 5, "qty": 1}], "name": "Sokha", "phone": "012345678", "province": "Phnom Penh",
             "address": "St 123, Toul Kork", "payment_method": "cod", "coupon": "baby10", "price_cents": 1}
    s, o = call("POST", "/api/orders", order, cust)
    expect_sub = 2 * 1250 + 690
    check("order uses server prices, coupon and delivery", s == 201 and o["subtotal_cents"] == expect_sub and o["discount_cents"] == expect_sub // 10 and o["delivery_cents"] == 150)
    s, p = call("GET", "/api/products/1"); check("stock decreased", p["stock"] == stock0 - 2)
    s, d = call("POST", "/api/orders", dict(order, items=[{"product_id": 10, "qty": 50}])); check("overselling blocked", s == 409)
    s, d = call("POST", "/api/orders", dict(order, items=[{"product_id": 1, "qty": -3}])); check("negative quantity rejected", s == 400)
    s, d = call("POST", "/api/orders", dict(order, payment_method="aba")); check("unavailable online method rejected", s == 400)
    s, d = call("GET", "/api/orders/%d" % o["id"]); check("order hidden without login or token", s == 404)
    s, d = call("GET", "/api/orders/%d?token=%s" % (o["id"], o["lookup_token"])); check("guest tracking with token", s == 200 and d["status"] == "pending")
    s, d = call("GET", "/api/orders", token=cust); check("customer sees own orders", s == 200 and len(d["orders"]) == 1)

    s, d = call("GET", "/api/admin/stats", token=cust); check("customer blocked from admin", s == 403)
    s, d = call("GET", "/api/admin/stats"); check("anonymous blocked from admin", s == 401)
    s, d = call("POST", "/api/auth/login", {"email": "boss@shop.test", "password": ADMIN_PW}); check("admin login", s == 200 and d["user"]["role"] == "admin")
    adm = d["token"]
    s, d = call("GET", "/api/admin/stats", token=adm); check("stats count the order", s == 200 and d["total_orders"] == 1 and d["total_sales_cents"] == o["total_cents"])
    s, d = call("POST", "/api/admin/products", {"category_id": 1, "name_en": "Test Diaper", "price_cents": 999, "stock": 5}, adm); check("admin adds product", s == 201)
    pid = d["id"]
    s, d = call("PATCH", "/api/admin/products/%d" % pid, {"price_cents": 899, "stock": 7}, adm); s2, p = call("GET", "/api/products/%d" % pid)
    check("admin edit shows on storefront", s == 200 and p["price_cents"] == 899 and p["stock"] == 7)
    call("DELETE", "/api/admin/products/%d" % pid, token=adm); s, d = call("GET", "/api/products/%d" % pid); check("deleted product hidden", s == 404)
    s, d = call("POST", "/api/admin/coupons", {"code": "mom20", "percent": 20}, adm); check("admin creates coupon", s == 201)

    s, d = call("PATCH", "/api/admin/orders/%d" % o["id"], {"status": "cancelled"}, adm); s2, p = call("GET", "/api/products/1")
    check("cancel restocks", s == 200 and p["stock"] == stock0)
    s, d = call("PATCH", "/api/admin/orders/%d" % o["id"], {"status": "shipping"}, adm); check("closed order cannot reopen", s == 400)

    s, o2 = call("POST", "/api/orders", dict(order, payment_method="khqr", coupon=None), cust)
    body = json.dumps({"order_id": o2["id"], "status": "paid", "amount_cents": o2["total_cents"], "reference": "BANK123"}).encode()
    s, d = call("POST", "/api/payments/webhook", raw=body, headers={"X-Signature": "bad"}); check("forged payment rejected", s == 401)
    sig = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    s, d = call("POST", "/api/payments/webhook", raw=body, headers={"X-Signature": sig}); s2, g = call("GET", "/api/orders/%d" % o2["id"], token=cust)
    check("signed payment marks order paid", s == 200 and g["payment_status"] == "paid")

    s, d = call("PUT", "/api/me/wishlist/3", token=cust); s2, w = call("GET", "/api/me/wishlist", token=cust); check("wishlist", s == 200 and len(w["products"]) == 1)
    s, d = call("POST", "/api/me/password", {"current_password": "longenough1", "new_password": "another-pass-9"}, cust); check("change password", s == 200)
finally:
    srv.terminate()
print("\n%s" % ("ALL CHECKS PASSED" if not fails else "%d CHECK(S) FAILED" % fails))
sys.exit(1 if fails else 0)
