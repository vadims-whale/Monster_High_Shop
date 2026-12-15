# Monster High Shop (school project)

A small website made with **Python + HTML + CSS + SQLite**. It needs nothing but Python 3.9 or newer
(the web server and the database library come with Python - nothing to install).

## Run
1. Keep these together: `server.py`, `Monster_High_Shop.db`, the `static/` folder
2. Start it - the website opens in your browser by itself:
   - Windows: double-click `Start_Shop.bat`
   - Mac: double-click `Start_Shop.command` (first time: right-click > Open)
   - or run `server.py` from your editor's Run button, or `python server.py`
3. Close the black window (or press Ctrl+C) to stop it.

## Pages
| Address | What it shows |
|---|---|
| `/` | Home: featured sets, collections |
| `/shop` | All 50 sets; search, collection, max price, sort, in-stock only |
| `/product/<id>` | One set: doll, furniture, accessory with description, materials, cautions |
| `/cart`, `/checkout` | Cart (kept in a cookie) and checkout form; creates the client and one order per set |
| `/my-orders` | Orders of a customer, found by e-mail |
| `/admin` | All orders, change status, sets that are (almost) sold out |

## Files
- `server.py` - part 1 database (all SQL), part 2 HTML pages, part 3 web server and addresses
- `static/style.css` - the design; change the colours at the top (`:root`)
- `static/images/` - optional pictures: put `bundle_01.png` ... `bundle_50.png` here
  (names are in the `image_file` column); without a picture a coloured placeholder is shown
- `Monster_High_Shop.db` - the database

## Rules built in
- Stock of a set = the lowest stock of its doll, furniture and accessory.
- An order takes the parts out of stock, all in one transaction (if anything fails, nothing is saved).
- Cancelling an order (admin) puts the parts back; re-activating it takes them out again.
- The e-mail identifies a client: a known e-mail reuses the existing client, a new one creates a client.
- Demo only: no payments and no admin login. The server listens on 127.0.0.1, so only this computer can open it.
