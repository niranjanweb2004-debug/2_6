# app.py
"""
ShopManager single-file app (all-in-one).
Features:
 - Single-file: creates templates/static automatically on first run
 - Register (name, mobile, email) -> login via mobile+OTP
 - Single active session per mobile (new login invalidates previous)
 - Products, Sales, Customers, Payments
 - Low-stock SMS alert to shop's registered mobile (when stock < LOW_STOCK_THRESHOLD)
 - On payment, send receipt SMS to customer's mobile (or print if no SMS config)
 - Dashboard: revenue last 30 days, best-sellers (units), low stock list
 - Seed route to create example products
Run:
  pip install flask flask-login flask-sqlalchemy pandas reportlab twilio
  (set env vars for Twilio if you want SMS; otherwise SMS will be printed)
  python app.py
Config via environment variables:
  SECRET_KEY, TWILIO_SID, TWILIO_TOKEN, TWILIO_FROM (e.g. +1...), SMS_ENABLED=1
"""
import os, uuid, json, re
from datetime import datetime, timedelta
from functools import wraps
from io import BytesIO

from flask import (Flask, render_template, request, redirect, url_for,
                   flash, send_file, jsonify, session, abort)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (LoginManager, login_user, logout_user, login_required,
                         current_user, UserMixin)
from werkzeug.security import generate_password_hash, check_password_hash

# optional: Twilio (for SMS)
try:
    from twilio.rest import Client as TwilioClient
except Exception:
    TwilioClient = None

import pandas as pd
from reportlab.lib.pagesizes import A6, landscape
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm

# ---------- CONFIG ----------
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, 'templates')
STATIC_DIR = os.path.join(BASE_DIR, 'static')
DB_PATH = os.path.join(BASE_DIR, 'store.db')
SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-secret-change-me')
TWILIO_SID = os.environ.get('TWILIO_SID')
TWILIO_TOKEN = os.environ.get('TWILIO_TOKEN')
TWILIO_FROM = os.environ.get('TWILIO_FROM')
SMS_ENABLED = os.environ.get('SMS_ENABLED', '0') in ('1', 'true', 'True')
LOW_STOCK_THRESHOLD = int(os.environ.get('LOW_STOCK_THRESHOLD', '3'))

os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, 'css'), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, 'js'), exist_ok=True)

app = Flask(__name__, template_folder=TEMPLATES_DIR, static_folder=STATIC_DIR)
app.config['SECRET_KEY'] = SECRET_KEY
app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{DB_PATH}"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)
login = LoginManager(app)
login.login_view = 'login'

# ---------- HELPERS & MODELS ----------
def gen_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    user_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("U"))
    name = db.Column(db.String(100))
    email = db.Column(db.String(200), unique=True, index=True, nullable=False)
    phone = db.Column(db.String(20), unique=True, index=True, nullable=False)
    password_hash = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(20), default='cashier')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # single-session token
    session_token = db.Column(db.String(100), nullable=True, index=True)
    def get_id(self): return self.user_id
    def set_password(self, password): self.password_hash = generate_password_hash(password)
    def check_password(self, password): return check_password_hash(self.password_hash, password)

class Customer(db.Model):
    __tablename__ = 'customers'
    customer_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("C"))
    name = db.Column(db.String(200), nullable=False, index=True)
    phone = db.Column(db.String(50), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    sales = db.relationship('Sale', backref='customer', lazy=True)
    payments = db.relationship('Payment', backref='customer', lazy=True)
    def balance(self):
        total_sales = db.session.query(db.func.coalesce(db.func.sum(Sale.total_price),0.0)).filter(Sale.customer_id==self.customer_id).scalar() or 0.0
        total_paid = db.session.query(db.func.coalesce(db.func.sum(Payment.amount),0.0)).filter(Payment.customer_id==self.customer_id).scalar() or 0.0
        return round(total_sales - total_paid, 2)

class Product(db.Model):
    __tablename__ = 'products'
    product_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("P"))
    name = db.Column(db.String(200), nullable=False, index=True)
    price = db.Column(db.Float, nullable=False)
    purchase_price = db.Column(db.Float, nullable=True)
    quantity_in_stock = db.Column(db.Integer, default=0, index=True)
    category = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Sale(db.Model):
    __tablename__ = 'sales'
    sale_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("S"))
    sale_datetime = db.Column(db.DateTime, default=datetime.utcnow)
    total_price = db.Column(db.Float, nullable=False)
    cashier_id = db.Column(db.String, db.ForeignKey('users.user_id'), nullable=True)
    customer_id = db.Column(db.String, db.ForeignKey('customers.customer_id'), nullable=True)
    comments = db.Column(db.String, nullable=True)
    items = db.relationship('SaleItem', backref='sale', cascade='all, delete-orphan')
    payments = db.relationship('Payment', backref='sale', lazy=True)
    def amount_paid(self):
        s = db.session.query(db.func.coalesce(db.func.sum(Payment.amount),0.0)).filter(Payment.sale_id==self.sale_id).scalar() or 0.0
        return round(s,2)
    def due_amount(self):
        return round(self.total_price - self.amount_paid(), 2)

class SaleItem(db.Model):
    __tablename__ = 'sale_items'
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.String, db.ForeignKey('sales.sale_id'))
    product_id = db.Column(db.String, db.ForeignKey('products.product_id'))
    product_name = db.Column(db.String(200))
    quantity_sold = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Float, nullable=False)
    line_total = db.Column(db.Float, nullable=False)

class Payment(db.Model):
    __tablename__ = 'payments'
    payment_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("PAY"))
    customer_id = db.Column(db.String, db.ForeignKey('customers.customer_id'), nullable=True)
    sale_id = db.Column(db.String, db.ForeignKey('sales.sale_id'), nullable=True)
    amount = db.Column(db.Float, nullable=False)
    method = db.Column(db.String(50), nullable=True)
    note = db.Column(db.String, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class OTP(db.Model):
    __tablename__ = 'otps'
    id = db.Column(db.Integer, primary_key=True)
    phone = db.Column(db.String(50), index=True)
    code = db.Column(db.String(10))
    expires_at = db.Column(db.DateTime)

with app.app_context():
    db.create_all()

# Twilio helper (if configured)
def send_sms(to_number, message):
    """Send SMS using Twilio if configured, else print to console."""
    to_number = to_number or ''
    if not to_number:
        app.logger.info("send_sms: no to_number provided")
        return False
    if SMS_ENABLED and TwilioClient and TWILIO_SID and TWILIO_TOKEN and TWILIO_FROM:
        try:
            client = TwilioClient(TWILIO_SID, TWILIO_TOKEN)
            client.messages.create(body=message, from_=TWILIO_FROM, to=to_number)
            app.logger.info(f"Sent SMS to {to_number}")
            return True
        except Exception as e:
            app.logger.exception("Twilio SMS failed, falling back to print")
    # fallback: print
    print("---- SMS ----")
    print(f"To: {to_number}")
    print(message)
    print("--------------")
    return True

# Single-session enforcement: each time user logs in, set session_token and store in flask.session['session_token'].
# On each request, verify token matches database; if not, force logout.
@login.user_loader
def load_user(user_id):
    return User.query.get(user_id)

@app.before_request
def check_session_token():
    if current_user.is_authenticated:
        token = session.get('session_token')
        if not token or token != current_user.session_token:
            # token mismatch => invalidate
            logout_user()
            session.pop('session_token', None)
            flash("You have been logged out because your account was logged in from another device.", "warning")
            return redirect(url_for('login'))

# ---------- TEMPLATES / STATIC auto-create ----------
BASE_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>ShopManager</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<link rel="stylesheet" href="{{ url_for('static', filename='css/custom.css') }}"></head><body>
<nav class="navbar navbar-expand-lg navbar-dark bg-primary"><div class="container-fluid">
<a class="navbar-brand" href="{{ url_for('dashboard') }}">ShopManager</a>
<div class="d-flex">
{% if current_user.is_authenticated %}
  <span class="navbar-text me-3 text-white">Hi, {{ current_user.name }}</span>
  <a class="btn btn-outline-light btn-sm me-2" href="{{ url_for('logout') }}">Logout</a>
{% else %}
  <a class="btn btn-light btn-sm" href="{{ url_for('login') }}">Login</a>
{% endif %}
</div></div></nav>
<div class="container py-3">{% with messages = get_flashed_messages(with_categories=true) %}
  {% if messages %}{% for cat, msg in messages %}<div class="alert alert-{{ cat }} alert-dismissible fade show" role="alert">{{ msg }}<button type="button" class="btn-close" data-bs-dismiss="alert"></button></div>{% endfor %}{% endif %}{% endwith %}
{% block content %}{% endblock %}</div>
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script>
</body></html>"""

DASHBOARD_HTML = """{% extends "base.html" %}{% block content %}
<h2>Dashboard</h2>
<div class="row mb-3">
  <div class="col-md-4"><div class="card p-3"><h6>Total Revenue</h6><h3>₹ {{ '%.2f'|format(total_revenue or 0) }}</h3></div></div>
  <div class="col-md-4"><div class="card p-3"><h6>Items Sold</h6><h3>{{ total_items_sold or 0 }}</h3></div></div>
  <div class="col-md-4"><div class="card p-3"><h6>Low Stock ( &lt; {{ threshold }} )</h6>
    {% if low_stock %}<ul>{% for p in low_stock %}<li>{{ p.name }} — {{ p.quantity_in_stock }}</li>{% endfor %}</ul>{% else %}<p>None</p>{% endif %}
  </div></div>
</div>

<div class="row">
  <div class="col-md-6"><div class="card p-3"><h6>Revenue (Last 30 days)</h6><canvas id="revChart" style="height:220px"></canvas></div></div>
  <div class="col-md-6"><div class="card p-3"><h6>Best Selling Products (Units)</h6><canvas id="bestChart" style="height:220px"></canvas></div></div>
</div>

<script>
async function fetchAndDraw(){
  const r1 = await fetch('/api/revenue_30_days'); const d1 = await r1.json();
  const ctx = document.getElementById('revChart').getContext('2d');
  new Chart(ctx, { type: 'line', data: { labels: d1.labels, datasets:[{label:'Revenue', data:d1.values, tension:0.3}] }, options:{responsive:true, scales:{y:{beginAtZero:true}}} });

  const r2 = await fetch('/api/best_sellers'); const d2 = await r2.json();
  const ctx2 = document.getElementById('bestChart').getContext('2d');
  new Chart(ctx2, { type: 'bar', data: { labels:d2.labels, datasets:[{label:'Units', data:d2.values}] }, options:{responsive:true, scales:{y:{beginAtZero:true}}} });
}
document.addEventListener('DOMContentLoaded', fetchAndDraw);
</script>
{% endblock %}"""

PRODUCTS_HTML = """{% extends "base.html" %}{% block content %}
<h2>Products</h2>
<a class="btn btn-primary mb-2" href="{{ url_for('add_product') }}">Add Product</a>
<a class="btn btn-secondary mb-2" href="{{ url_for('seed_products') }}">Seed Example Products</a>
<table class="table"><thead><tr><th>SKU</th><th>Name</th><th>Price</th><th>Stock</th><th>Actions</th></tr></thead><tbody>
{% for p in products %}<tr><td>{{ p.product_id }}</td><td>{{ p.name }}</td><td>₹ {{ '%.2f'|format(p.price) }}</td><td>{{ p.quantity_in_stock }}</td>
<td><a class="btn btn-sm btn-info" href="{{ url_for('edit_product', product_id=p.product_id) }}">Edit</a></td></tr>{% endfor %}
</tbody></table>
{% endblock %}"""

PRODUCT_FORM_HTML = """{% extends "base.html" %}{% block content %}
<h2>{{ action }} Product</h2>
<form method="post">
  <div class="mb-3"><label>Name</label><input class="form-control" name="name" required value="{{ product.name if product else '' }}"></div>
  <div class="mb-3"><label>Price</label><input class="form-control" name="price" type="number" step="0.01" required value="{{ product.price if product else '' }}"></div>
  <div class="mb-3"><label>Quantity</label><input class="form-control" name="quantity" type="number" required value="{{ product.quantity_in_stock if product else 0 }}"></div>
  <button class="btn btn-primary">{{ action }}</button> <a class="btn btn-secondary" href="{{ url_for('products') }}">Cancel</a>
</form>
{% endblock %}"""

SALES_HTML = """{% extends "base.html" %}{% block content %}
<h2>Sales</h2>
<a class="btn btn-primary mb-2" href="{{ url_for('new_sale') }}">New Sale</a>
<table class="table"><thead><tr><th>Sale ID</th><th>Date</th><th>Customer</th><th>Total</th><th>Paid</th><th>Due</th><th>Actions</th></tr></thead><tbody>
{% for s in sales %}<tr><td>{{ s.sale_id }}</td><td>{{ s.sale_datetime }}</td><td>{{ s.customer.name if s.customer else '-' }} {{ '('+s.customer.phone+')' if s.customer and s.customer.phone else '' }}</td>
<td>₹ {{ '%.2f'|format(s.total_price) }}</td><td>₹ {{ '%.2f'|format(s.amount_paid()) }}</td><td>₹ {{ '%.2f'|format(s.due_amount()) }}</td>
<td><a class="btn btn-sm btn-outline-primary" href="{{ url_for('invoice', sale_id=s.sale_id) }}">Invoice</a></td></tr>{% endfor %}</tbody></table>
{% endblock %}"""

SALE_FORM_HTML = """{% extends "base.html" %}{% block content %}
<h2>New Sale</h2>
<div class="mb-2"><input id="product_search" class="form-control" placeholder="Type product name and press Enter"></div>
<div id="suggestions" class="list-group mb-2"></div>
<form method="post" id="saleForm">
  <input type="hidden" name="cart_json" id="cart_json">
  <div class="row mb-2">
    <div class="col"><input id="customer_name" name="customer_name" class="form-control" placeholder="Customer name" required></div>
    <div class="col"><input id="customer_phone" name="customer_phone" class="form-control" placeholder="Customer phone (10 digits)" required></div>
  </div>
  <div class="table-responsive"><table class="table"><thead><tr><th>Product</th><th>Unit</th><th>Qty</th><th>Line</th><th></th></tr></thead>
  <tbody id="cart_body"></tbody></table></div>
  <div class="mb-2"><strong>Total: ₹ <span id="cart_total">0.00</span></strong></div>
  <button type="button" class="btn btn-success" onclick="submitSale()">Create Sale</button> <a class="btn btn-secondary" href="{{ url_for('sales') }}">Cancel</a>
</form>

<script>
let CART = [];
async function fetchProducts(q){ if(!q) return []; const res = await fetch('/api/products?q='+encodeURIComponent(q)+'&limit=10'); return await res.json(); }
document.getElementById('product_search').addEventListener('keyup', async (e)=>{
  const q = e.target.value.trim();
  if(q.length<1){ document.getElementById('suggestions').innerHTML=''; return; }
  if(e.key==='Enter'){ e.preventDefault(); const list = await fetchProducts(q); if(list.length>0){ addToCart(list[0]); } return; }
  const list = await fetchProducts(q);
  const cont = document.getElementById('suggestions'); cont.innerHTML=''; list.forEach(p=>{ const a=document.createElement('a'); a.href='#'; a.className='list-group-item list-group-item-action'; a.textContent = p.name + ' (₹'+p.price.toFixed(2)+', stock:'+p.quantity_in_stock+')'; a.onclick = (ev)=>{ ev.preventDefault(); addToCart(p); }; cont.appendChild(a); });
});
function addToCart(p){
  const ex = CART.find(x=>x.product_id===p.product_id);
  if(ex){ ex.qty += 1; ex.line = ex.qty*ex.unit_price; } else { CART.push({product_id:p.product_id, name:p.name, unit_price:Number(p.price), qty:1, line:Number(p.price)}); }
  renderCart();
}
function renderCart(){ const body = document.getElementById('cart_body'); body.innerHTML=''; let total=0; CART.forEach((it,idx)=>{ const tr = document.createElement('tr'); tr.innerHTML = `<td>${it.name}</td><td>₹ ${it.unit_price.toFixed(2)}</td><td><input type="number" min="1" value="${it.qty}" data-idx="${idx}" class="qty"> </td><td>₹ ${it.line.toFixed(2)}</td><td><button class="btn btn-sm btn-danger rm" data-idx="${idx}">X</button></td>`; body.appendChild(tr); total += it.line; }); document.getElementById('cart_total').textContent = total.toFixed(2);
  document.querySelectorAll('.qty').forEach(inp=>inp.onchange=(e)=>{ const idx=e.target.dataset.idx; let v=parseInt(e.target.value)||1; CART[idx].qty=v; CART[idx].line=CART[idx].unit_price*v; renderCart(); });
  document.querySelectorAll('.rm').forEach(b=>b.onclick=(e)=>{ CART.splice(e.target.dataset.idx,1); renderCart(); });
}
function submitSale(){
  const name = document.getElementById('customer_name').value.trim();
  const phone = document.getElementById('customer_phone').value.trim();
  if(!name || !phone){ alert('Customer name and phone required'); return; }
  if(CART.length===0){ alert('Cart empty'); return; }
  document.getElementById('cart_json').value = JSON.stringify(CART.map(x=>({product_id:x.product_id, qty:x.qty})));
  document.getElementById('saleForm').submit();
}
</script>
{% endblock %}"""

INVOICE_HTML = """{% extends "base.html" %}{% block content %}
<h2>Invoice: {{ sale.sale_id }}</h2>
<p>Date: {{ sale.sale_datetime }}</p>
<p>Customer: {{ sale.customer.name if sale.customer else '-' }} {{ '('+sale.customer.phone+')' if sale.customer and sale.customer.phone else '' }}</p>
<table class="table"><thead><tr><th>Item</th><th>Qty</th><th>Unit</th><th>Line</th></tr></thead>
<tbody>{% for it in items %}<tr><td>{{ it.product_name }}</td><td>{{ it.quantity_sold }}</td><td>₹ {{ '%.2f'|format(it.unit_price) }}</td><td>₹ {{ '%.2f'|format(it.line_total) }}</td></tr>{% endfor %}</tbody></table>
<h4>Total: ₹ {{ '%.2f'|format(sale.total_price) }}</h4>
<p>Paid: ₹ {{ '%.2f'|format(sale.amount_paid()) }} — Due: ₹ {{ '%.2f'|format(sale.due_amount()) }}</p>

<div class="mt-3">
  {% if sale.due_amount() > 0 %}
    <form method="post" action="{{ url_for('record_payment', sale_id=sale.sale_id) }}">
      <div class="row"><div class="col-md-3"><input name="amount" class="form-control" placeholder="Amount" required></div>
      <div class="col-md-3"><input name="method" class="form-control" placeholder="Method"></div>
      <div class="col-md-3"><input name="note" class="form-control" placeholder="Note (optional)"></div>
      <div class="col-md-3"><button class="btn btn-success">Record Payment</button></div></div>
    </form>
  {% endif %}
  <a class="btn btn-primary mt-2" href="{{ url_for('invoice_pdf', sale_id=sale.sale_id) }}">Download Receipt</a>
</div>
{% endblock %}"""

LOGIN_HTML = """{% extends "base.html" %}{% block content %}
<h2>Login (Mobile + OTP)</h2>
<form method="post" action="{{ url_for('request_otp') }}">
  <div class="mb-2"><input class="form-control" name="phone" placeholder="Your mobile (10 digits)" required></div>
  <button class="btn btn-primary">Send OTP</button>
</form>
<p class="mt-3">Or <a href="{{ url_for('register') }}">Register shop owner</a></p>
{% endblock %}"""

REGISTER_HTML = """{% extends "base.html" %}{% block content %}
<h2>Register Shop Account</h2>
<form method="post">
  <div class="mb-2"><input class="form-control" name="name" placeholder="Shop owner name" required></div>
  <div class="mb-2"><input class="form-control" name="phone" placeholder="Mobile (10 digits)" required></div>
  <div class="mb-2"><input class="form-control" name="email" placeholder="Email" required></div>
  <div class="mb-2"><input class="form-control" name="password" type="password" placeholder="Password" required></div>
  <button class="btn btn-success">Register</button>
</form>
{% endblock %}"""

CUSTOMERS_HTML = """{% extends "base.html" %}{% block content %}
<h2>Customers</h2>
<table class="table"><thead><tr><th>Name</th><th>Phone</th><th>Balance</th></tr></thead><tbody>
{% for c in customers %}<tr><td>{{ c.name }}</td><td>{{ c.phone }}</td><td>₹ {{ '%.2f'|format(c.balance()) }}</td></tr>{% endfor %}</tbody></table>
{% endblock %}"""

CSS_CONTENT = """body{font-family:system-ui,Segoe UI,Roboto,Arial}"""

def ensure_files():
    files = {
        'base.html': BASE_HTML,
        'dashboard.html': DASHBOARD_HTML,
        'products.html': PRODUCTS_HTML,
        'product_form.html': PRODUCT_FORM_HTML,
        'sales.html': SALES_HTML,
        'sale_form.html': SALE_FORM_HTML,
        'invoice.html': INVOICE_HTML,
        'login.html': LOGIN_HTML,
        'register.html': REGISTER_HTML,
        'customers.html': CUSTOMERS_HTML
    }
    for name, content in files.items():
        path = os.path.join(TEMPLATES_DIR, name)
        if not os.path.exists(path):
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content)
    css_path = os.path.join(STATIC_DIR, 'css', 'custom.css')
    if not os.path.exists(css_path):
        with open(css_path, 'w', encoding='utf-8') as f:
            f.write(CSS_CONTENT)

ensure_files()

# ---------- API endpoints ----------
@app.route('/api/products')
@login_required
def api_products():
    q = request.args.get('q','').strip()
    limit = min(int(request.args.get('limit',20)), 200)
    if not q:
        return jsonify([])
    pattern = f"%{q}%"
    results = Product.query.filter(Product.name.ilike(pattern)).order_by(Product.name).limit(limit).all()
    out = [{'product_id': p.product_id, 'name': p.name, 'price': p.price, 'quantity_in_stock': p.quantity_in_stock} for p in results]
    return jsonify(out)

@app.route('/api/revenue_30_days')
@login_required
def api_revenue_30_days():
    today = datetime.utcnow().date()
    start = today - timedelta(days=29)
    labels=[]; values=[]
    for i in range(30):
        d = start + timedelta(days=i)
        ds = datetime(d.year, d.month, d.day)
        de = ds + timedelta(days=1)
        total = db.session.query(db.func.coalesce(db.func.sum(Sale.total_price),0.0)).filter(Sale.sale_datetime>=ds, Sale.sale_datetime<de).scalar() or 0.0
        labels.append(d.isoformat()); values.append(float(total))
    return jsonify({'labels': labels, 'values': values})

@app.route('/api/best_sellers')
@login_required
def api_best_sellers():
    rows = db.session.query(SaleItem.product_name, db.func.sum(SaleItem.quantity_sold).label('units')).group_by(SaleItem.product_name).order_by(db.desc('units')).limit(10).all()
    labels=[r[0] for r in rows]; values=[int(r[1]) for r in rows]
    return jsonify({'labels': labels, 'values': values})

# ---------- Normal routes ----------
@app.route('/')
@login_required
def dashboard():
    total_revenue = db.session.query(db.func.coalesce(db.func.sum(Sale.total_price),0.0)).scalar() or 0.0
    total_items_sold = db.session.query(db.func.coalesce(db.func.sum(SaleItem.quantity_sold),0)).scalar() or 0
    low_stock = Product.query.filter(Product.quantity_in_stock < LOW_STOCK_THRESHOLD).order_by(Product.quantity_in_stock).all()
    return render_template('dashboard.html', total_revenue=total_revenue, total_items_sold=total_items_sold,
                           low_stock=low_stock, threshold=LOW_STOCK_THRESHOLD)

# ---------- AUTH: register, request OTP, verify OTP ----------
def clean_phone(p):
    if not p: return None
    s = re.sub(r'\D','',p)
    return s if s else None

def valid_phone_num(p):
    return bool(re.match(r'^\d{10}$', p or ''))

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method=='POST':
        name = request.form.get('name','').strip()
        phone = clean_phone(request.form.get('phone','').strip())
        email = request.form.get('email','').strip().lower()
        pw = request.form.get('password','')
        if not name or not phone or not email or not pw:
            flash('Fill all fields','danger'); return redirect(url_for('register'))
        if not valid_phone_num(phone):
            flash('Phone invalid (10 digits)','danger'); return redirect(url_for('register'))
        if User.query.filter((User.email==email)|(User.phone==phone)).first():
            flash('Email or phone already registered','danger'); return redirect(url_for('register'))
        u = User(name=name, email=email, phone=phone)
        u.set_password(pw)
        db.session.add(u); db.session.commit()
        flash('Registered. Now request OTP to login using mobile.', 'success')
        return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/login', methods=['GET'])
def login():
    return render_template('login.html')

@app.route('/request_otp', methods=['POST'])
def request_otp():
    phone = clean_phone(request.form.get('phone','').strip())
    if not phone or not valid_phone_num(phone):
        flash('Enter valid phone (10 digits)', 'danger'); return redirect(url_for('login'))
    user = User.query.filter_by(phone=phone).first()
    if not user:
        flash('Phone not registered. Please register first.', 'danger'); return redirect(url_for('register'))
    # generate OTP 6-digit
    code = str(uuid.uuid4().int)[:6]
    expires = datetime.utcnow() + timedelta(minutes=5)
    otp = OTP(phone=phone, code=code, expires_at=expires)
    db.session.add(otp); db.session.commit()
    send_sms('+91'+phone, f"Your ShopManager OTP: {code}. Expires in 5 minutes.")
    flash('OTP sent to your mobile (console if no SMS configured).', 'info')
    return redirect(url_for('verify_otp_page', phone=phone))

@app.route('/verify_otp/<phone>', methods=['GET','POST'])
def verify_otp_page(phone):
    phone = clean_phone(phone)
    if request.method=='POST':
        code = request.form.get('code','').strip()
        rec = OTP.query.filter_by(phone=phone, code=code).order_by(OTP.expires_at.desc()).first()
        if not rec or rec.expires_at < datetime.utcnow():
            flash('Invalid or expired OTP', 'danger'); return redirect(url_for('login'))
        user = User.query.filter_by(phone=phone).first()
        if not user:
            flash('User not found', 'danger'); return redirect(url_for('login'))
        # create a new session token, save to user, store in flask session
        token = uuid.uuid4().hex
        user.session_token = token
        db.session.commit()
        session['session_token'] = token
        login_user(user)
        flash('Logged in', 'success')
        return redirect(url_for('dashboard'))
    return """
    <html><body>
      <h3>Enter OTP sent to {}</h3>
      <form method="post">
        <input name="code" placeholder="OTP" required>
        <button>Verify</button>
      </form>
    </body></html>
    """.format(phone)

@app.route('/logout')
@login_required
def logout():
    # clear session token from user
    current_user.session_token = None
    db.session.commit()
    logout_user()
    session.pop('session_token', None)
    flash('Logged out', 'info')
    return redirect(url_for('login'))

# ---------- Products CRUD & seed ----------
@app.route('/products')
@login_required
def products():
    products = Product.query.order_by(Product.name).all()
    return render_template('products.html', products=products)

@app.route('/products/add', methods=['GET','POST'])
@login_required
def add_product():
    if request.method=='POST':
        name = request.form.get('name').strip(); price = float(request.form.get('price') or 0.0)
        qty = int(request.form.get('quantity') or 0)
        p = Product(name=name, price=price, quantity_in_stock=qty)
        db.session.add(p); db.session.commit()
        flash('Product added','success'); return redirect(url_for('products'))
    return render_template('product_form.html', action='Add', product=None)

@app.route('/products/edit/<product_id>', methods=['GET','POST'])
@login_required
def edit_product(product_id):
    p = Product.query.get_or_404(product_id)
    if request.method=='POST':
        p.name = request.form.get('name').strip()
        p.price = float(request.form.get('price') or 0.0)
        p.quantity_in_stock = int(request.form.get('quantity') or 0)
        db.session.commit()
        flash('Product updated', 'success'); return redirect(url_for('products'))
    return render_template('product_form.html', action='Edit', product=p)

@app.route('/seed_products')
@login_required
def seed_products():
    sample = [
        ("Tea Leaves 1kg", 250.0, 20),
        ("Sugar 1kg", 45.0, 30),
        ("Wheat Flour 2kg", 120.0, 15),
        ("Oil 1L", 180.0, 8),
        ("Biscuits Pack", 20.0, 50),
        ("Milk Packet", 30.0, 25)
    ]
    for name, price, qty in sample:
        if not Product.query.filter_by(name=name).first():
            db.session.add(Product(name=name, price=price, quantity_in_stock=qty))
    db.session.commit()
    flash('Sample products created', 'success')
    return redirect(url_for('products'))

# ---------- Sales & Billing ----------
@app.route('/sales')
@login_required
def sales():
    sales = Sale.query.order_by(Sale.sale_datetime.desc()).limit(200).all()
    return render_template('sales.html', sales=sales)

@app.route('/sales/new', methods=['GET','POST'])
@login_required
def new_sale():
    if request.method=='POST':
        cart_json = request.form.get('cart_json','')
        if not cart_json:
            flash('Cart empty', 'warning'); return redirect(url_for('new_sale'))
        try:
            items = json.loads(cart_json)
        except Exception:
            flash('Invalid cart data', 'danger'); return redirect(url_for('new_sale'))
        cust_name = request.form.get('customer_name','').strip()
        cust_phone_raw = request.form.get('customer_phone','').strip()
        cust_phone = clean_phone(cust_phone_raw)
        if not cust_name or not cust_phone or not valid_phone_num(cust_phone):
            flash('Customer name and valid phone required', 'danger'); return redirect(url_for('new_sale'))
        customer = Customer.query.filter_by(phone=cust_phone).first()
        if not customer:
            customer = Customer(name=cust_name, phone=cust_phone)
            db.session.add(customer); db.session.flush()
        sale = Sale(total_price=0.0, cashier_id=current_user.user_id, customer_id=customer.customer_id, comments=None)
        db.session.add(sale)
        total = 0.0
        for it in items:
            pid = it.get('product_id'); qty = int(it.get('qty') or 0)
            prod = Product.query.get(pid)
            if not prod:
                db.session.rollback(); flash('Product not found', 'danger'); return redirect(url_for('new_sale'))
            if prod.quantity_in_stock < qty:
                db.session.rollback(); flash(f'Insufficient stock for {prod.name}', 'danger'); return redirect(url_for('new_sale'))
            line = prod.price * qty
            si = SaleItem(sale_id=sale.sale_id, product_id=prod.product_id, product_name=prod.name, quantity_sold=qty, unit_price=prod.price, line_total=line)
            db.session.add(si)
            prod.quantity_in_stock -= qty
            total += line
        sale.total_price = round(total,2)
        db.session.commit()

        # after commit: check low stock and send SMS to shop owner (current_user.phone)
        low = Product.query.filter(Product.quantity_in_stock < LOW_STOCK_THRESHOLD).all()
        if low:
            msg = "Low stock alert:\n" + "\n".join([f"{p.name}: {p.quantity_in_stock}" for p in low])
            send_sms('+91'+current_user.phone, msg)

        flash(f'Sale created {sale.sale_id}', 'success')
        return redirect(url_for('sales'))
    return render_template('sale_form.html')

@app.route('/invoice/<sale_id>')
@login_required
def invoice(sale_id):
    sale = Sale.query.get_or_404(sale_id)
    items = SaleItem.query.filter_by(sale_id=sale_id).all()
    return render_template('invoice.html', sale=sale, items=items)

# record payment (form post)
@app.route('/invoice/<sale_id>/record_payment', methods=['POST'])
@login_required
def record_payment(sale_id):
    sale = Sale.query.get_or_404(sale_id)
    amount_raw = request.form.get('amount','').strip()
    method = request.form.get('method') or None
    note = request.form.get('note') or None
    try:
        amount = float(amount_raw)
        if amount <= 0:
            flash('Amount must be positive', 'danger'); return redirect(url_for('invoice', sale_id=sale_id))
    except:
        flash('Invalid amount', 'danger'); return redirect(url_for('invoice', sale_id=sale_id))
    pay = Payment(customer_id=sale.customer_id, sale_id=sale.sale_id, amount=round(amount,2), method=method, note=note)
    db.session.add(pay); db.session.commit()

    # send receipt SMS to customer phone
    cust = sale.customer
    if cust and cust.phone:
        msg_lines = []
        msg_lines.append(f"Receipt: Sale {sale.sale_id}")
        for it in sale.items:
            msg_lines.append(f"{it.product_name} x{it.quantity_sold} = ₹{it.line_total:.2f}")
        msg_lines.append(f"Total: ₹{sale.total_price:.2f}")
        msg_lines.append(f"Paid now: ₹{pay.amount:.2f}  Due: ₹{sale.due_amount():.2f}")
        send_sms('+91'+cust.phone, "\n".join(msg_lines))

    flash(f'Payment recorded ₹{pay.amount:.2f}', 'success')
    return redirect(url_for('invoice', sale_id=sale_id))

# PDF receipt
@app.route('/invoice/<sale_id>/pdf')
@login_required
def invoice_pdf(sale_id):
    sale = Sale.query.get_or_404(sale_id)
    items = SaleItem.query.filter_by(sale_id=sale_id).all()
    buf = BytesIO()
    width, height = landscape(A6)
    c = canvas.Canvas(buf, pagesize=(width, height))
    x = 6*mm; y = height - 6*mm
    c.setFont("Helvetica-Bold", 10); c.drawString(x, y, "ShopManager - Receipt"); y -= 10
    c.setFont("Helvetica", 8); c.drawString(x, y, f"Sale: {sale.sale_id}"); y -= 10
    c.drawString(x, y, f"Date: {sale.sale_datetime.strftime('%Y-%m-%d %H:%M')}"); y -= 10
    if sale.customer: c.drawString(x, y, f"Customer: {sale.customer.name} {sale.customer.phone or ''}"); y -= 10
    c.line(x, y, width-x, y); y -= 8
    for it in items:
        c.drawString(x, y, it.product_name[:25]); c.drawRightString(width-x, y, f"₹{it.line_total:.2f}"); y -= 8
        if y < 30*mm: c.showPage(); y = height - 6*mm
    c.line(x, y, width-x, y); y -= 8
    c.drawRightString(width-x, y, f"Total: ₹{sale.total_price:.2f}")
    c.showPage(); c.save(); buf.seek(0)
    return send_file(buf, download_name=f"receipt_{sale.sale_id}.pdf", as_attachment=True, mimetype='application/pdf')

# Customers list
@app.route('/customers')
@login_required
def customers():
    customers = Customer.query.order_by(Customer.name).all()
    return render_template('customers.html', customers=customers)

# Export CSV (products)
@app.route('/export/products')
@login_required
def export_products():
    products = Product.query.all()
    df = pd.DataFrame([{ 'product_id':p.product_id, 'name':p.name, 'price':p.price, 'quantity_in_stock':p.quantity_in_stock } for p in products])
    buf = BytesIO(); df.to_csv(buf, index=False); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='products.csv', mimetype='text/csv')

# ---------- Create default admin on first run ----------
if __name__ == '__main__':
    ensure_files()
    with app.app_context():
        if User.query.filter_by(email='admin@local').first() is None:
            admin = User(name='Admin', email='admin@local', phone='9999999999')
            admin.set_password('adminpass')
            db.session.add(admin); db.session.commit()
            print("Created default admin: admin@local / adminpass (phone 9999999999)")
    app.run(debug=True, host='0.0.0.0', port=5000)
