"""Monster High Shop - school project: a small website made with Python + HTML + SQLite.

Start it:  double-click Start_Shop.bat (Windows) / Start_Shop.command (Mac), or run  python server.py
The website opens in your browser by itself. The exact address is printed in the black window -
normally http://127.0.0.1:8000, but if an old copy of the shop is still running on port 8000 the
new one uses 8001, 8002, ... (always open the address the window prints).

Needs nothing but Python 3.9+ (http.server and sqlite3 come with Python).
Keep this file, Monster_High_Shop.db and the static/ folder together.

Pages:  /  home      /shop  catalogue with filters      /product/<id>  one set
        /cart        /checkout   /my-orders             /admin  orders + status
"""
import html
import mimetypes
import re
import sqlite3
import sys
import threading
import webbrowser
from contextlib import contextmanager
from datetime import date
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

BASE = Path(__file__).parent
DB_PATH = BASE / "Monster_High_Shop.db"
STATIC = BASE / "static"
HOST, PORT = "127.0.0.1", 8000      # 127.0.0.1 = only this computer can open the site
STATUSES = ["Pending", "Shipped", "Delivered", "Cancelled"]
MAX_PER_SET = 10
VERSION = "v56 - all 50 product pictures"   # shown in the footer so you can see which copy is running
DELIVERY_FEE = 3.00   # added once to every checkout (change it here)

# ======================================================================
# 1. DATABASE  (all SQL is in this part)
# ======================================================================
# Stock is stored as TEXT in the database, so it is cast to a number here.
AVAILABLE_SQL = "MIN(CAST(d.stock AS INTEGER), CAST(f.stock AS INTEGER), CAST(a.stock AS INTEGER))"

PRODUCT_SELECT = f"""
    SELECT p.final_product_id AS id, p.name, p.price, p.featured, p.image_file,
           c.collection_id, c.name AS collection, d.name AS doll,
           {AVAILABLE_SQL} AS available
    FROM Final_products p
    JOIN Dolls d       ON d.doll_id = p.doll_id
    JOIN Furnitures f  ON f.furniture_id = p.furniture_id
    JOIN Accessories a ON a.accessory_id = p.accessory_id
    JOIN Collection c  ON c.collection_id = d.collection_id
"""


@contextmanager
def transaction():
    """One database transaction: everything is saved, or (on error) nothing is."""
    con = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def query(sql, params=()):
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def get_collections():
    return query("SELECT collection_id, name FROM Collection ORDER BY name")


def get_products(search="", collection_id=None, max_price=None, sort="new", featured_only=False, ids=None):
    sql, params = PRODUCT_SELECT + " WHERE 1 = 1", []
    if search:
        sql += " AND (p.name LIKE ? OR p.description LIKE ?)"
        params += [f"%{search}%"] * 2
    if collection_id:
        sql += " AND d.collection_id = ?"
        params.append(collection_id)
    if max_price is not None:
        sql += " AND p.price <= ?"
        params.append(max_price)
    if featured_only:
        sql += " AND p.featured = 1"
    if ids is not None:
        sql += " AND p.final_product_id IN (%s)" % ",".join("?" * len(ids))
        params += list(ids)
    order = {"new": "p.final_product_id", "price_asc": "p.price", "price_desc": "p.price DESC", "name": "p.name"}
    sql += " ORDER BY " + order.get(sort, "p.final_product_id")
    return query(sql, params)


def get_product(product_id):
    """Returns (set, doll, furniture, accessory) as dicts, or None."""
    rows = query(PRODUCT_SELECT + " WHERE p.final_product_id = ?", (product_id,))
    if not rows:
        return None
    bundle = rows[0]
    parts = query(
        """SELECT p.description AS bundle_description, p.doll_id, p.furniture_id, p.accessory_id
           FROM Final_products p WHERE p.final_product_id = ?""", (product_id,))[0]
    doll = query("SELECT * FROM Dolls WHERE doll_id = ?", (parts["doll_id"],))[0]
    furniture = query("SELECT * FROM Furnitures WHERE furniture_id = ?", (parts["furniture_id"],))[0]
    accessory = query("SELECT * FROM Accessories WHERE accessory_id = ?", (parts["accessory_id"],))[0]
    return bundle, parts["bundle_description"], doll, furniture, accessory


def _available(con, product_id):
    row = con.execute(
        f"""SELECT {AVAILABLE_SQL} AS available FROM Final_products p
            JOIN Dolls d ON d.doll_id = p.doll_id
            JOIN Furnitures f ON f.furniture_id = p.furniture_id
            JOIN Accessories a ON a.accessory_id = p.accessory_id
            WHERE p.final_product_id = ?""", (product_id,)).fetchone()
    return row["available"] if row else 0


def _change_stock(con, product_id, amount):
    """Adds `amount` (negative = take out) to the stock of the doll, furniture and accessory."""
    p = con.execute("SELECT * FROM Final_products WHERE final_product_id = ?", (product_id,)).fetchone()
    for table, key, value in (("Dolls", "doll_id", p["doll_id"]),
                              ("Furnitures", "furniture_id", p["furniture_id"]),
                              ("Accessories", "accessory_id", p["accessory_id"])):
        con.execute(f"UPDATE {table} SET stock = CAST(stock AS INTEGER) + ? WHERE {key} = ?", (amount, value))


def ensure_delivery_column():
    """Adds Orders.delivery_fee to an older database (existing orders get 0 - they had no fee)."""
    with transaction() as con:
        cols = [r["name"] for r in con.execute("PRAGMA table_info(Orders)")]
        if "delivery_fee" not in cols:
            con.execute("ALTER TABLE Orders ADD COLUMN delivery_fee REAL NOT NULL DEFAULT 0")


def place_order(customer, items):
    """customer = dict (name, surname, email, phone, post_index, home_nr); items = {product_id: qty}.
    Creates the client if the e-mail is new, one Pending order per set, and updates stock.
    Returns the list of new order ids. Raises ValueError (nothing is saved) if stock is too low."""
    with transaction() as con:
        client = con.execute("SELECT client_id FROM Clients WHERE lower(email) = lower(?)",
                             (customer["email"],)).fetchone()
        if client:
            client_id = client["client_id"]
        else:
            client_id = con.execute(
                """INSERT INTO Clients (name, surname, email, phone_number, post_index, home_nr)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (customer["name"], customer["surname"], customer["email"],
                 customer["phone"], customer["post_index"], customer["home_nr"])).lastrowid
        order_ids = []
        for product_id, qty in items.items():
            name = con.execute("SELECT name FROM Final_products WHERE final_product_id = ?", (product_id,)).fetchone()
            if name is None:
                raise ValueError("A set in your cart no longer exists.")
            available = _available(con, product_id)
            if qty > available:
                raise ValueError(f"Sorry, only {available} left of '{name['name']}'.")
            fee = DELIVERY_FEE if not order_ids else 0   # the delivery fee is saved once, on the first order of the checkout
            order_ids.append(con.execute(
                """INSERT INTO Orders (order_date, quantity, status, client_id, final_product_id, delivery_fee)
                   VALUES (?, ?, 'Pending', ?, ?, ?)""",
                (date.today().isoformat(), qty, client_id, product_id, fee)).lastrowid)
            _change_stock(con, product_id, -qty)
        return order_ids


def get_orders(email=None):
    sql = """SELECT o.order_id, o.order_date, c.name || ' ' || c.surname AS client, c.email,
                    p.final_product_id AS product_id, p.name AS product,
                    CAST(o.quantity AS INTEGER) AS quantity,
                    ROUND(o.quantity * p.price + o.delivery_fee, 2) AS total, o.delivery_fee, o.status
             FROM Orders o
             JOIN Clients c ON c.client_id = o.client_id
             JOIN Final_products p ON p.final_product_id = o.final_product_id"""
    params = ()
    if email:
        sql += " WHERE lower(c.email) = lower(?)"
        params = (email,)
    return query(sql + " ORDER BY o.order_id DESC", params)


def set_order_status(order_id, new_status):
    """Cancelling an order puts the parts back in stock; re-activating it takes them out again."""
    if new_status not in STATUSES:
        raise ValueError("Unknown status.")
    with transaction() as con:
        order = con.execute("SELECT * FROM Orders WHERE order_id = ?", (order_id,)).fetchone()
        if order is None:
            raise ValueError("Order not found.")
        old, qty, product_id = order["status"], int(order["quantity"]), order["final_product_id"]
        if old == new_status:
            return
        if new_status == "Cancelled":
            _change_stock(con, product_id, qty)
        elif old == "Cancelled":
            if _available(con, product_id) < qty:
                raise ValueError("Not enough stock to re-activate this order.")
            _change_stock(con, product_id, -qty)
        con.execute("UPDATE Orders SET status = ? WHERE order_id = ?", (new_status, order_id))


def get_stock_overview():
    """Sets that are sold out or nearly sold out (for the admin page)."""
    return [p for p in get_products(sort="new") if p["available"] <= 1]


# ======================================================================
# 2. HTML PAGES  (every page is built from small functions like these)
# ======================================================================
class NotFound(Exception):
    """Raised by a page function when the thing asked for does not exist (shown as a 404 page)."""


def esc(value):
    return html.escape(str(value), quote=True)


def money(value):
    return f"€\u00a0{value:,.2f}"      # non-breaking space keeps "€ 12.00" on one line


def layout(title, body, cart_count=0, active=""):
    def link(href, label, key):
        css = ' class="active"' if key == active else ""
        return f'<a href="{href}"{css}>{label}</a>'
    return f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} - Monster High Shop</title>
<link rel="icon" type="image/png" href="/static/favicon.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Special+Elite&family=Creepster&family=Averia+Serif+Libre&display=swap">
<link rel="stylesheet" href="/static/style.css">
</head><body>
<header class="site-header"><div class="wrap">
  <a class="brand" href="/"><img src="/static/logo.png" alt="" width="36" height="36">Monster High <span>Shop</span></a>
  <nav>
    {link("/", "Home", "home")}{link("/shop", "Shop", "shop")}
    {link("/my-orders", "My orders", "orders")}
    {link("/cart", f'Cart <b class="badge">{cart_count}</b>', "cart")}
    {link("/admin", "Admin", "admin")}
  </nav>
</div></header>
<main class="wrap">{body}</main>
<footer class="site-footer"><div class="wrap">
  School project &middot; demo shop, nothing here is for sale &middot; not connected to or approved by Mattel.<br><small>{VERSION}</small>
</div></footer>
</body></html>"""


def stock_badge(available):
    if available <= 0:
        return '<span class="stock out">Sold out</span>'
    if available <= 2:
        return f'<span class="stock low">Only {available} left</span>'
    return '<span class="stock ok">In stock</span>'


def thumb(p, big=False):
    """Picture of a set: static/<image_file> if that file exists, otherwise a coloured placeholder."""
    size = " big" if big else ""
    image = STATIC / (p["image_file"] or "").replace("static/", "", 1)
    if p["image_file"] and image.is_file() and image.resolve().is_relative_to(STATIC.resolve()):
        return f'<div class="thumb{size}"><img src="/static/{esc(p["image_file"])}" alt="{esc(p["name"])}"></div>'
    words = p["doll"].split()
    letters = ("".join(w[0] for w in words[:2]) if len(words) > 1 else p["doll"][:2]).upper()
    hue = 285 + (p["id"] * 11) % 70
    return f'<div class="thumb placeholder{size}" style="--h:{hue}"><span>{esc(letters)}</span></div>'


def product_card(p):
    star = '<span class="star">★ Featured</span>' if p["featured"] else ""
    return f"""<a class="card" href="/product/{p['id']}">
  {thumb(p)}
  <div class="card-body">
    {star}<h3>{esc(p['name'])}</h3>
    <p class="muted">{esc(p['collection'])}</p>
    <div class="row"><span class="price">{money(p['price'])}</span>{stock_badge(p['available'])}</div>
  </div></a>"""


def page_home(cart_count):
    featured = get_products(featured_only=True)
    collections = query("""SELECT c.collection_id, c.name, COUNT(*) AS n FROM Collection c
                           JOIN Dolls d ON d.collection_id = c.collection_id
                           JOIN Final_products p ON p.doll_id = d.doll_id
                           GROUP BY c.collection_id ORDER BY c.name""")
    chips = "".join(f'<a class="chip" href="/shop?collection={c["collection_id"]}">{esc(c["name"])} <small>{c["n"]}</small></a>'
                    for c in collections)
    body = f"""
<section class="hero">
  <h1>Dolls, furniture &amp; accessories<br>for your own spooky school</h1>
  <p>Every set comes with a doll, a piece of furniture and an accessory, bundled with a 10% discount.</p>
  <a class="button" href="/shop">Browse all sets</a>
</section>
<h2>Featured sets</h2>
<div class="grid">{"".join(product_card(p) for p in featured)}</div>
<h2>Shop by collection</h2>
<div class="chips">{chips}</div>"""
    return layout("Home", body, cart_count, "home")


def page_shop(params, cart_count):
    collections = get_collections()
    q = params.get("q", [""])[0].strip()
    sort = params.get("sort", ["new"])[0]
    try:
        collection_id = int(params.get("collection", [""])[0] or 0) or None
    except ValueError:
        collection_id = None
    try:
        max_price = float(params.get("max", [""])[0]) if params.get("max", [""])[0].strip() else None
    except ValueError:
        max_price = None
    only_stock = params.get("instock", [""])[0] == "1"
    products = get_products(q, collection_id, max_price, sort)
    if only_stock:
        products = [p for p in products if p["available"] > 0]

    options = '<option value="">All collections</option>' + "".join(
        f'<option value="{c["collection_id"]}"{" selected" if c["collection_id"] == collection_id else ""}>{esc(c["name"])}</option>'
        for c in collections)
    sorts = [("new", "Newest first"), ("price_asc", "Price: low to high"),
             ("price_desc", "Price: high to low"), ("name", "Name A-Z")]
    sort_options = "".join(f'<option value="{k}"{" selected" if k == sort else ""}>{v}</option>' for k, v in sorts)
    cards = "".join(product_card(p) for p in products) or '<p class="empty">No sets match your search.</p>'
    body = f"""
<h1>Shop</h1>
<form class="filters" method="get" action="/shop">
  <label>Search<input type="search" name="q" value="{esc(q)}" placeholder="doll, furniture..."></label>
  <label>Collection<select name="collection">{options}</select></label>
  <label>Max price (€)<input type="number" name="max" min="0" step="5" value="{esc(max_price if max_price is not None else '')}"></label>
  <label>Sort<select name="sort">{sort_options}</select></label>
  <label class="check"><input type="checkbox" name="instock" value="1"{" checked" if only_stock else ""}> In stock only</label>
  <button class="button" type="submit">Filter</button>
  <a class="button ghost" href="/shop">Reset</a>
</form>
<p class="muted">{len(products)} set(s) found</p>
<div class="grid">{cards}</div>"""
    return layout("Shop", body, cart_count, "shop")


def part_card(kind, item, extra):
    return f"""<section class="part">
  <h3><small>{kind}</small>{esc(item['name'])}</h3>
  <p class="muted">{extra}</p>
  <p>{esc(item['description'])}</p>
  <dl><dt>Materials</dt><dd>{esc(item['materials'])}</dd>
      <dt class="warn">Caution</dt><dd>{esc(item['cautions'])}</dd></dl>
</section>"""


def page_product(product_id, cart_count, message=""):
    found = get_product(product_id)
    if not found:
        raise NotFound
    p, _, doll, furniture, accessory = found
    related = [r for r in get_products(collection_id=p["collection_id"]) if r["id"] != p["id"]][:3]
    form = ('<p class="stock out">Sold out</p>' if p["available"] <= 0 else f"""
<form method="post" action="/cart/add" class="buy">
  <input type="hidden" name="id" value="{p['id']}">
  <label>Quantity <input type="number" name="qty" value="1" min="1" max="{min(p['available'], MAX_PER_SET)}"></label>
  <button class="button" type="submit">Add to cart</button>
</form>""")
    sold_separately = doll["price"] + furniture["price"] + accessory["price"]
    body = f"""
<p class="crumbs"><a href="/shop">Shop</a> / <a href="/shop?collection={p['collection_id']}">{esc(p['collection'])}</a></p>
{message}
<div class="product">
  {thumb(p, big=True)}
  <div>
    <h1>{esc(p['name'])}</h1>
    <p class="big-price">{money(p['price'])} <small>instead of {money(sold_separately)}</small></p>
    <p>{stock_badge(p['available'])} <span class="muted">Collection: {esc(p['collection'])}</span></p>
    <p>{esc(_)}</p>
    {form}
  </div>
</div>
<h2>What is in the set</h2>
<div class="parts">
  {part_card("Doll", doll, f"{money(doll['price'])} &middot; released {esc(doll['release_date'])}")}
  {part_card("Furniture", furniture, f"{money(furniture['price'])} &middot; {esc(furniture['type'])}")}
  {part_card("Accessory", accessory, f"{money(accessory['price'])} &middot; {esc(accessory['type'])}")}
</div>
{"<h2>More from this collection</h2><div class='grid'>" + "".join(product_card(r) for r in related) + "</div>" if related else ""}"""
    return layout(p["name"], body, cart_count, "shop")


def cart_lines(cart):
    products = {p["id"]: p for p in get_products(ids=list(cart))} if cart else {}
    lines = [(products[i], q) for i, q in cart.items() if i in products]
    return lines, round(sum(p["price"] * q for p, q in lines), 2)


def page_cart(cart, cart_count, message=""):
    lines, total = cart_lines(cart)
    if not lines:
        body = f'<h1>Your cart</h1>{message}<p class="empty">Your cart is empty. <a href="/shop">Go shopping</a></p>'
        return layout("Cart", body, cart_count, "cart")
    rows = "".join(f"""<tr>
  <td><a href="/product/{p['id']}">{esc(p['name'])}</a>{'' if q <= p['available'] else '<br><span class="stock out">Only ' + str(p['available']) + ' left</span>'}</td>
  <td>{money(p['price'])}</td><td>{q}</td><td>{money(p['price'] * q)}</td>
  <td><form method="post" action="/cart/remove"><input type="hidden" name="id" value="{p['id']}">
      <button class="link-button" type="submit">Remove</button></form></td></tr>""" for p, q in lines)
    body = f"""<h1>Your cart</h1>{message}
<table class="table"><thead><tr><th>Set</th><th>Price</th><th>Qty</th><th>Total</th><th></th></tr></thead>
<tbody>{rows}</tbody>
<tfoot>
<tr><td colspan="3">Sets</td><td colspan="2">{money(total)}</td></tr>
<tr><td colspan="3">Delivery</td><td colspan="2">{money(DELIVERY_FEE)}</td></tr>
<tr><td colspan="3"><b>Total</b></td><td colspan="2"><b>{money(total + DELIVERY_FEE)}</b></td></tr></tfoot></table>
<p><a class="button ghost" href="/shop">Keep shopping</a> <a class="button" href="/checkout">Checkout</a></p>"""
    return layout("Cart", body, cart_count, "cart")


def page_checkout(cart, cart_count, values=None, error=""):
    lines, total = cart_lines(cart)
    if not lines:
        return page_cart(cart, cart_count)
    v = values or {}
    def field(name, label, kind="text", hint=""):
        placeholder = ' placeholder="' + hint + '"' if hint else ""
        return ('<label>' + label + '<input type="' + kind + '" name="' + name + '" value="'
                + esc(v.get(name, "")) + '" required' + placeholder + '></label>')
    summary = "".join(f"<li>{q} &times; {esc(p['name'])} <span>{money(p['price'] * q)}</span></li>" for p, q in lines)
    err = f'<p class="notice error">{esc(error)}</p>' if error else ""
    body = f"""<h1>Checkout</h1>{err}
<div class="checkout">
<form method="post" action="/checkout" class="form">
  <h3>Your details</h3>
  <div class="two">{field("name", "Name")}{field("surname", "Surname")}</div>
  {field("email", "E-mail", "email")}
  {field("phone", "Phone", "tel", "+371 20000000")}
  <div class="two">{field("post_index", "Post index", "text", "LV-5401")}{field("home_nr", "House number", "text", "12A")}</div>
  <p class="muted">We only ship within Latvia.</p>
  <button class="button" type="submit">Place order</button>
</form>
<aside class="summary"><h3>Order summary</h3><ul>{summary}</ul>
  <p class="sum-total muted"><span>Sets</span> <span>{money(total)}</span></p>
  <p class="sum-total muted"><span>Delivery</span> <span>{money(DELIVERY_FEE)}</span></p>
  <p class="sum-total"><span>Total</span> <b>{money(total + DELIVERY_FEE)}</b></p>
  <p class="muted">Demo shop: no payment is taken.</p></aside>
</div>"""
    return layout("Checkout", body, cart_count, "cart")


def status_pill(status):
    return f'<span class="pill {esc(status.lower())}">{esc(status)}</span>'


def page_done(order_ids, cart_count):
    ids = ", ".join(f"#{i}" for i in order_ids)
    body = f"""<div class="thanks"><h1>Thank you!</h1>
<p>Your order {esc(ids)} was received and is <b>Pending</b>. Delivery fee: {money(DELIVERY_FEE)}.</p>
<p><a class="button" href="/my-orders">See my orders</a> <a class="button ghost" href="/shop">Back to the shop</a></p></div>"""
    return layout("Order placed", body, cart_count, "cart")


def orders_table(orders, admin=False):
    if not orders:
        return '<p class="empty">No orders found.</p>'
    def action(o):
        if not admin:
            return ""
        options = "".join(f'<option{" selected" if s == o["status"] else ""}>{s}</option>' for s in STATUSES)
        return (f'<td><form method="post" action="/admin/status" class="inline">'
                f'<input type="hidden" name="order_id" value="{o["order_id"]}">'
                f'<select name="status">{options}</select><button class="button small" type="submit">Save</button></form></td>')
    head = "<th>Order</th><th>Date</th>" + ("<th>Client</th>" if admin else "") + "<th>Set</th><th>Qty</th><th>Total</th><th>Status</th>" + ("<th>Change</th>" if admin else "")
    rows = "".join(f"""<tr><td>#{o['order_id']}</td><td>{esc(o['order_date'])}</td>
  {f"<td>{esc(o['client'])}<br><small class='muted'>{esc(o['email'])}</small></td>" if admin else ""}
  <td><a href="/product/{o['product_id']}">{esc(o['product'])}</a></td><td>{o['quantity']}</td>
  <td>{money(o['total'])}{(' <small>incl. ' + money(o['delivery_fee']) + ' delivery</small>') if o['delivery_fee'] else ''}</td><td>{status_pill(o['status'])}</td>{action(o)}</tr>""" for o in orders)
    return f'<table class="table"><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>'


def page_my_orders(email, cart_count):
    result = ""
    if email:
        result = f"<h2>Orders for {esc(email)}</h2>" + orders_table(get_orders(email))
    body = f"""<h1>My orders</h1>
<form class="filters" method="get" action="/my-orders">
  <label>Your e-mail<input type="email" name="email" value="{esc(email)}" required placeholder="name@example.com"></label>
  <button class="button" type="submit">Show my orders</button></form>{result}"""
    return layout("My orders", body, cart_count, "orders")


def page_admin(cart_count, message=""):
    orders = get_orders()
    low = get_stock_overview()
    low_html = "".join(f'<li><a href="/product/{p["id"]}">{esc(p["name"])}</a> {stock_badge(p["available"])}</li>' for p in low)
    body = f"""<h1>Admin</h1>{message}
<p class="muted">Demo page without a login. Cancelling an order puts the parts back in stock.</p>
<h2>Orders ({len(orders)})</h2>{orders_table(orders, admin=True)}
<h2>Sold out or almost sold out ({len(low)})</h2><ul class="plain">{low_html or "<li>Nothing, all sets are well stocked.</li>"}</ul>"""
    return layout("Admin", body, cart_count, "admin")


def page_error(status, text, cart_count=0):
    body = f'<div class="thanks"><h1>{status}</h1><p>{esc(text)}</p><p><a class="button" href="/">Home</a></p></div>'
    return layout(str(status), body, cart_count)


# ======================================================================
# 3. SERVER  (turns web addresses into pages)
# ======================================================================
def parse_cart(cookie_header):
    """The cart lives in a cookie like  cart=3:1|7:2  (set id : quantity)."""
    cart = {}
    if cookie_header:
        jar = SimpleCookie()
        try:
            jar.load(cookie_header)
        except Exception:
            return cart
        if "cart" in jar:
            for part in jar["cart"].value.split("|"):
                m = re.fullmatch(r"(\d{1,6}):(\d{1,2})", part)
                if m and 1 <= int(m.group(2)) <= MAX_PER_SET:
                    cart[int(m.group(1))] = int(m.group(2))
    return cart


def cart_cookie(cart):
    value = "|".join(f"{i}:{q}" for i, q in cart.items())
    return f"cart={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"


EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
LV_INDEX_RE = re.compile(r"LV[-\s]?(\d{4})", re.IGNORECASE)   # Latvian post index, e.g. LV-5401


class Handler(BaseHTTPRequestHandler):
    server_version = "MonsterHighShop"

    # ---- helpers ----
    def cart(self):
        return parse_cart(self.headers.get("Cookie"))

    def send_page(self, content, status=200, cookie=None):
        data = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, where, cookie=None):
        self.send_response(303)
        self.send_header("Location", where)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def form(self):
        length = min(int(self.headers.get("Content-Length") or 0), 100_000)
        data = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        return {k: v[0].strip() for k, v in data.items()}

    def send_static(self, name):
        path = (STATIC / name).resolve()
        if not path.is_file() or not path.is_relative_to(STATIC.resolve()):
            return self.send_page(page_error(404, "File not found."), 404)
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ---- GET ----
    def do_GET(self):
        url = urlparse(self.path)
        params, path = parse_qs(url.query), url.path
        cart = self.cart()
        count = sum(cart.values())
        try:
            if path == "/":
                self.send_page(page_home(count))
            elif path == "/shop":
                self.send_page(page_shop(params, count))
            elif m := re.fullmatch(r"/product/(\d+)", path):
                self.send_page(page_product(int(m.group(1)), count))
            elif path == "/cart":
                self.send_page(page_cart(cart, count))
            elif path == "/checkout":
                self.send_page(page_checkout(cart, count))
            elif path == "/my-orders":
                self.send_page(page_my_orders(params.get("email", [""])[0].strip(), count))
            elif path == "/admin":
                msg = f'<p class="notice error">{esc(params["error"][0])}</p>' if "error" in params else ""
                self.send_page(page_admin(count, msg))
            elif path.startswith("/static/"):
                self.send_static(path[len("/static/"):])
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            else:
                self.send_page(page_error(404, "This page does not exist.", count), 404)
        except NotFound:
            self.send_page(page_error(404, "That set does not exist.", count), 404)
        except Exception as error:        # show a friendly page instead of a blank browser error
            print("ERROR", path, repr(error), file=sys.stderr)
            self.send_page(page_error(500, "Something went wrong. Please try again.", count), 500)

    # ---- POST ----
    def do_POST(self):
        path, cart = urlparse(self.path).path, self.cart()
        count = sum(cart.values())
        try:
            data = self.form()
            if path == "/cart/add":
                product_id = int(data.get("id", 0))
                qty = max(1, min(int(data.get("qty", 1)), MAX_PER_SET))
                found = get_products(ids=[product_id])
                if not found:
                    return self.send_page(page_error(404, "That set does not exist.", count), 404)
                if found[0]["available"] <= 0:
                    return self.send_page(page_error(409, "Sorry, that set is sold out.", count), 409)
                cart[product_id] = min(cart.get(product_id, 0) + qty, MAX_PER_SET, found[0]["available"])
                self.redirect("/cart", cart_cookie(cart))
            elif path == "/cart/remove":
                cart.pop(int(data.get("id", 0)), None)
                self.redirect("/cart", cart_cookie(cart))
            elif path == "/checkout":
                self.do_checkout(data, cart, count)
            elif path == "/admin/status":
                try:
                    set_order_status(int(data.get("order_id", 0)), data.get("status", ""))
                    self.redirect("/admin")
                except ValueError as error:
                    self.redirect("/admin?error=" + quote(str(error)))
            else:
                self.send_page(page_error(404, "This page does not exist.", count), 404)
        except ValueError:
            self.send_page(page_error(400, "That request was not understood.", count), 400)
        except Exception as error:
            print("ERROR", path, repr(error), file=sys.stderr)
            self.send_page(page_error(500, "Something went wrong. Please try again.", count), 500)

    def do_checkout(self, data, cart, count):
        needed = ["name", "surname", "email", "phone", "post_index", "home_nr"]
        if not cart:
            return self.redirect("/cart")
        if not all(data.get(k) for k in needed):
            return self.send_page(page_checkout(cart, count, data, "Please fill in every field."), 400)
        if not EMAIL_RE.fullmatch(data["email"]):
            return self.send_page(page_checkout(cart, count, data, "That e-mail address does not look right."), 400)
        index = LV_INDEX_RE.fullmatch(data["post_index"].strip())
        if not index:
            return self.send_page(page_checkout(cart, count, data,
                "Sorry, we only ship within Latvia. Please enter a Latvian post index, for example LV-5401."), 400)
        data["post_index"] = "LV-" + index.group(1)
        try:
            order_ids = place_order({"name": data["name"], "surname": data["surname"], "email": data["email"],
                                     "phone": data["phone"], "post_index": data["post_index"],
                                     "home_nr": data["home_nr"]}, cart)
        except ValueError as error:
            return self.send_page(page_checkout(cart, count, data, str(error)), 409)
        self.send_page(page_done(order_ids, 0), cookie=cart_cookie({}))

    def log_message(self, fmt, *args):
        print(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")


def main():
    if not DB_PATH.exists():
        sys.exit(f"Database not found: {DB_PATH}")
    ensure_delivery_column()
    # If port 8000 is still used by an old copy of the shop, take the next free port
    # (this was why the link sometimes did not match the running code).
    server = None
    for port in range(PORT, PORT + 20):
        try:
            server = ThreadingHTTPServer((HOST, port), Handler)
            break
        except OSError:
            continue
    if server is None:
        sys.exit("No free port found (8000-8019). Close the old shop window and try again.")
    url = f"http://{HOST}:{server.server_address[1]}"
    if server.server_address[1] != PORT:
        print(f"WARNING: port {PORT} is already in use - probably an OLD copy of the shop is still running.")
        print(f"         This new copy runs on port {server.server_address[1]} instead. Open the address below, not :{PORT}.")
    pics = len(list((STATIC / "images").glob("bundle_*.*"))) if (STATIC / "images").is_dir() else 0
    print(f"Version: {VERSION}")
    print(f"Folder: {BASE}")
    print(f"Product pictures found in static/images: {pics}")
    print(f"Monster High Shop is running:  {url}   (close this window or press Ctrl+C to stop)")
    threading.Timer(0.8, webbrowser.open, args=(url,)).start()   # opens the website by itself
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
