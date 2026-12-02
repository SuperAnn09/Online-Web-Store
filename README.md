# Baby Outlet backend (phase 1)

A small, working shop server: database, accounts, products, orders, stock, coupons and an admin API.
Python 3.9+ only. **Nothing to install.**

## Run it on your computer
```
python3 server.py
```
Open http://127.0.0.1:8000. The first run creates `babyoutlet.db`, loads the 14 sample products and prints a
one-time admin password. To choose your own, set `ADMIN_EMAIL` and `ADMIN_PASSWORD` before the first run.

Check that everything works: `python3 smoke_test.py` (uses a temporary database).

## Settings (environment variables)
| Name | Meaning | Default |
|---|---|---|
| PORT / HOST | where it listens | 8000 / 127.0.0.1 |
| DB_PATH | database file | ./babyoutlet.db |
| ADMIN_EMAIL, ADMIN_PASSWORD | first admin account | admin@babyoutlet.local, random |
| ONLINE_PAYMENTS | `aba,acleda,khqr` once a bank integration verifies payments | none (COD only) |
| PAYMENT_WEBHOOK_SECRET | secret that signs payment confirmations | none |

## Put it online
1. Rent a small Linux server (VPS) and copy this folder to it.
2. Run it with `HOST=127.0.0.1 python3 server.py` as a service (systemd).
3. Put **Caddy or nginx with HTTPS** in front of it (required: logins and orders must not travel unencrypted).
4. Back up `babyoutlet.db` daily (copy the file while the server is idle, or use `sqlite3 babyoutlet.db ".backup copy.db"`).

## What is included
Accounts (register, login, logout, profile, password, addresses, wishlist) · catalog with search, filter and sort ·
orders with server-side prices, coupons, delivery fees and safe stock handling · order status flow
(pending, confirmed, processing, shipping, delivered, cancelled) with restock on cancel · admin API for products,
categories, orders, customers, coupons and sales stats · signed payment confirmation endpoint.

## Not built yet
Real ABA / ACLEDA / KHQR connections (needs your bank merchant accounts) · product images upload and variants ·
reviews · flash sales and banners · admin dashboard screen · connecting the storefront page to this API ·
email/SMS notifications.

## Main endpoints
Public: `GET /api/categories`, `GET /api/products?cat=&q=&sort=new|lo|hi&min=&max=`, `GET /api/products/{id}`,
`POST /api/orders`, `GET /api/orders/{id}?token=...`, `POST /api/coupons/validate`, `POST /api/auth/register|login`.
Logged in: `GET|PATCH /api/me`, `/api/me/addresses`, `/api/me/wishlist`, `GET /api/orders`, `POST /api/me/password`.
Admin: `/api/admin/stats|products|categories|orders|customers|coupons`.
Prices are whole cents of USD (1250 = $12.50); the Riel amount is calculated for display only.
