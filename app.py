import os, json, re, time, hmac, base64, hashlib, secrets, html
from collections import defaultdict, deque
from typing import Optional, Literal, Annotated

import resend
from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, AfterValidator

# ── ENV ──────────────────────────────────────────────────────────────────────
DATABASE_URL = os.getenv("DATABASE_URL", "")          # Railway PostgreSQL zet dit automatisch
DB_PATH      = os.getenv("DB_PATH",      "bikes.db")  # SQLite fallback (lokale dev)
USE_PG       = bool(DATABASE_URL)

# Sessies worden ondertekend met SECRET_KEY. Zet die in Railway, anders worden
# alle gebruikers uitgelogd bij elke herstart.
SECRET_KEY = os.getenv("SECRET_KEY", "")
if not SECRET_KEY:
    SECRET_KEY = secrets.token_hex(32)
    print("[SECURITY] SECRET_KEY niet ingesteld — tijdelijke sleutel gebruikt. "
          "Zet SECRET_KEY in de omgevingsvariabelen.")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
LEGACY_ADMIN_KEY = os.getenv("ADMIN_KEY", "")         # oude sleutel — enkel als startwachtwoord

COOKIE_SECURE   = os.getenv("COOKIE_SECURE", "1") == "1"
SESSION_HOURS   = int(os.getenv("SESSION_HOURS", "12"))
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
EMAIL_FROM     = os.getenv("EMAIL_FROM", "Welease <nathan@welease.be>")
NOTIFY_EMAIL   = os.getenv("NOTIFY_EMAIL", "")   # krijgt altijd een kopie
PORTAL_URL     = os.getenv("PORTAL_URL", "https://web-production-44ea4.up.railway.app")

DEFAULT_DEALERS = ["Bike Republic", "Velektro"]

resend.api_key = RESEND_API_KEY

if USE_PG:
    import psycopg
    from psycopg.rows import dict_row
else:
    import sqlite3

# ── APP ──────────────────────────────────────────────────────────────────────
app = FastAPI(title="Welease Bike Platform", docs_url=None, redoc_url=None, openapi_url=None)

# Publieke endpoints (/api/client, /api/submit) worden vanaf de klantensites aangeroepen.
# Credentials staan uit: de sessiecookie werkt dus nooit cross-origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS, allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["*"],
)

@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if COOKIE_SECURE:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp

# ── DB HELPERS ───────────────────────────────────────────────────────────────
def get_db():
    if USE_PG:
        return psycopg.connect(DATABASE_URL)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def _exec(conn, sql, params=()):
    if USE_PG:
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(sql, params)
        return cur
    return conn.execute(sql.replace("%s", "?"), params)

def db_fetchall(conn, sql, params=()):
    return [dict(r) for r in _exec(conn, sql, params).fetchall()]

def db_fetchone(conn, sql, params=()):
    row = _exec(conn, sql, params).fetchone()
    return dict(row) if row else None

def db_insert(conn, sql, params):
    """INSERT en geef het nieuwe id terug."""
    if USE_PG:
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(sql + " RETURNING id", params)
        conn.commit()
        return cur.fetchone()["id"]
    cur = conn.execute(sql.replace("%s", "?"), params)
    conn.commit()
    return cur.lastrowid

def db_run(conn, sql, params=()):
    _exec(conn, sql, params)
    conn.commit()

def parse_row(row):
    if row is None: return None
    d = dict(row)
    for k in ["sizes", "languages", "batteries"]:
        if k in d and isinstance(d[k], str):
            try: d[k] = json.loads(d[k])
            except Exception: d[k] = []
    return d

def db_fetchall_p(conn, sql, params=()):
    return [parse_row(r) for r in db_fetchall(conn, sql, params)]

def db_fetchone_p(conn, sql, params=()):
    return parse_row(db_fetchone(conn, sql, params))

# ── SCHEMA ───────────────────────────────────────────────────────────────────
PG_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS dealers (
        id SERIAL PRIMARY KEY,
        name TEXT UNIQUE NOT NULL, email TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        username TEXT UNIQUE NOT NULL, password_hash TEXT DEFAULT '',
        role TEXT NOT NULL DEFAULT 'dealer',
        dealer_id INTEGER REFERENCES dealers(id) ON DELETE CASCADE,
        active INTEGER DEFAULT 1, token_version INTEGER DEFAULT 0,
        last_login TIMESTAMP, created_at TIMESTAMP DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS bikes (
        id SERIAL PRIMARY KEY,
        brand TEXT NOT NULL, model TEXT NOT NULL, price_orig REAL NOT NULL,
        type_nl TEXT DEFAULT '', type_fr TEXT DEFAULT '', type_en TEXT DEFAULT '',
        type_tr TEXT DEFAULT '', type_ru TEXT DEFAULT '',
        desc_nl TEXT DEFAULT '', desc_fr TEXT DEFAULT '', desc_en TEXT DEFAULT '',
        desc_tr TEXT DEFAULT '', desc_ru TEXT DEFAULT '',
        sizes TEXT DEFAULT '[]', motor_badge INTEGER DEFAULT 0, img TEXT,
        motor_type TEXT DEFAULT '', batteries TEXT DEFAULT '[]',
        discount_percent REAL DEFAULT 0, price_disc REAL DEFAULT NULL,
        created_at TIMESTAMP DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS clients (
        id SERIAL PRIMARY KEY,
        slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL, logo_html TEXT DEFAULT '',
        primary_color TEXT DEFAULT '#2d8f4e', dark_color TEXT DEFAULT '#1a3a2a',
        contact_email TEXT DEFAULT '', languages TEXT DEFAULT '["nl"]',
        active INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS client_bikes (
        id SERIAL PRIMARY KEY,
        client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
        bike_id INTEGER REFERENCES bikes(id) ON DELETE CASCADE,
        discount_percent REAL DEFAULT 0,
        price_disc REAL DEFAULT NULL,
        UNIQUE(client_id, bike_id)
    )""",
    """CREATE TABLE IF NOT EXISTS client_stores (
        id SERIAL PRIMARY KEY,
        client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
        city TEXT NOT NULL, name TEXT DEFAULT '', address TEXT DEFAULT '',
        phone TEXT DEFAULT '', email TEXT DEFAULT '', note TEXT DEFAULT '',
        img TEXT, sort_order INTEGER DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS submissions (
        id SERIAL PRIMARY KEY,
        client_slug TEXT, bike_brand TEXT DEFAULT '', bike_model TEXT DEFAULT '',
        store_name TEXT DEFAULT '', store_email TEXT DEFAULT '',
        voornaam TEXT, achternaam TEXT, email TEXT, tel TEXT,
        bedrijf TEXT DEFAULT '', maat TEXT DEFAULT '', batterij TEXT DEFAULT '',
        betaling TEXT DEFAULT '', opmerking TEXT DEFAULT '',
        lang TEXT DEFAULT 'nl', status TEXT DEFAULT 'nieuw',
        created_at TIMESTAMP DEFAULT NOW()
    )""",
]

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dealers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL, email TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL, password_hash TEXT DEFAULT '',
    role TEXT NOT NULL DEFAULT 'dealer',
    dealer_id INTEGER REFERENCES dealers(id) ON DELETE CASCADE,
    active INTEGER DEFAULT 1, token_version INTEGER DEFAULT 0,
    last_login TEXT, created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS bikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brand TEXT NOT NULL, model TEXT NOT NULL, price_orig REAL NOT NULL,
    type_nl TEXT, type_fr TEXT, type_en TEXT, type_tr TEXT, type_ru TEXT,
    desc_nl TEXT, desc_fr TEXT, desc_en TEXT, desc_tr TEXT, desc_ru TEXT,
    sizes TEXT DEFAULT '[]', motor_badge INTEGER DEFAULT 0, img TEXT,
    motor_type TEXT DEFAULT '', batteries TEXT DEFAULT '[]',
    discount_percent REAL DEFAULT 0, price_disc REAL DEFAULT NULL,
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL, logo_html TEXT,
    primary_color TEXT DEFAULT '#2d8f4e', dark_color TEXT DEFAULT '#1a3a2a',
    contact_email TEXT, languages TEXT DEFAULT '["nl"]',
    active INTEGER DEFAULT 1, created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS client_bikes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
    bike_id INTEGER REFERENCES bikes(id) ON DELETE CASCADE,
    discount_percent REAL DEFAULT 0,
    price_disc REAL DEFAULT NULL,
    UNIQUE(client_id, bike_id)
);
CREATE TABLE IF NOT EXISTS client_stores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id INTEGER REFERENCES clients(id) ON DELETE CASCADE,
    city TEXT NOT NULL, name TEXT, address TEXT,
    phone TEXT, email TEXT, note TEXT, img TEXT, sort_order INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_slug TEXT, bike_brand TEXT, bike_model TEXT,
    store_name TEXT, store_email TEXT,
    voornaam TEXT, achternaam TEXT, email TEXT, tel TEXT,
    bedrijf TEXT, maat TEXT, batterij TEXT DEFAULT '',
    betaling TEXT, opmerking TEXT,
    lang TEXT DEFAULT 'nl', status TEXT DEFAULT 'nieuw',
    created_at TEXT DEFAULT (datetime('now'))
);
"""

def init_db():
    conn = get_db()
    if USE_PG:
        cur = conn.cursor()
        for stmt in PG_SCHEMA:
            cur.execute(stmt)
        conn.commit()
    else:
        conn.executescript(SQLITE_SCHEMA)
    conn.close()

# ── DB MIGRATIONS ─────────────────────────────────────────────────────────────
def _columns(conn, table):
    if USE_PG:
        cur = conn.cursor()
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table,))
        return [r[0] for r in cur.fetchall()]
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]

def _add_col(conn, table, col, ddl):
    if col not in _columns(conn, table):
        if USE_PG:
            conn.cursor().execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        else:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

def migrate_db():
    conn = get_db()
    _add_col(conn, "bikes", "motor_type", "TEXT DEFAULT ''")
    _add_col(conn, "bikes", "batteries", "TEXT DEFAULT '[]'")
    _add_col(conn, "bikes", "discount_percent", "REAL DEFAULT 0")
    _add_col(conn, "bikes", "price_disc", "REAL DEFAULT NULL")
    _add_col(conn, "bikes", "supplier", "TEXT DEFAULT ''")
    _add_col(conn, "bikes", "dealer_id", "INTEGER REFERENCES dealers(id) ON DELETE SET NULL")
    _add_col(conn, "client_bikes", "price_disc", "REAL DEFAULT NULL")
    _add_col(conn, "submissions", "batterij", "TEXT DEFAULT ''")
    _add_col(conn, "submissions", "bike_id", "INTEGER")
    _add_col(conn, "submissions", "dealer_id", "INTEGER")
    _add_col(conn, "submissions", "updated_at", "TEXT")
    conn.commit()

    # Standaard handelaars + elke bestaande leverancier wordt een handelaar
    names = list(DEFAULT_DEALERS)
    for r in db_fetchall(conn, "SELECT DISTINCT supplier FROM bikes WHERE supplier IS NOT NULL AND supplier<>''"):
        if r["supplier"] not in names: names.append(r["supplier"])
    for name in names:
        if not db_fetchone(conn, "SELECT id FROM dealers WHERE LOWER(name)=LOWER(%s)", (name,)):
            db_insert(conn, "INSERT INTO dealers (name,email) VALUES (%s,'')", (name,))

    # Fietsen zonder dealer_id koppelen op basis van de oude 'supplier' tekst
    db_run(conn,
        "UPDATE bikes SET dealer_id=(SELECT d.id FROM dealers d WHERE LOWER(d.name)=LOWER(bikes.supplier)) "
        "WHERE dealer_id IS NULL AND supplier IS NOT NULL AND supplier<>''")

    # Oude aanvragen koppelen aan fiets + dealer via merk/model
    db_run(conn,
        "UPDATE submissions SET bike_id=(SELECT b.id FROM bikes b WHERE LOWER(b.brand)=LOWER(submissions.bike_brand) "
        "AND LOWER(b.model)=LOWER(submissions.bike_model) ORDER BY b.id LIMIT 1) WHERE bike_id IS NULL")
    db_run(conn,
        "UPDATE submissions SET dealer_id=(SELECT b.dealer_id FROM bikes b WHERE b.id=submissions.bike_id) "
        "WHERE dealer_id IS NULL AND bike_id IS NOT NULL")
    conn.close()

# ── PASSWORDS & SESSIONS ─────────────────────────────────────────────────────
PBKDF2_ITER = 310_000

def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ITER)
    return f"pbkdf2_sha256${PBKDF2_ITER}${salt.hex()}${dk.hex()}"

_DUMMY_HASH = hash_password(secrets.token_hex(8))

def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, it, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256": return False
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False

def generate_password() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))

def _b64(b: bytes) -> str: return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
def _unb64(s: str) -> bytes: return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

def make_token(user: dict) -> str:
    payload = _b64(json.dumps({"uid": user["id"], "tv": user["token_version"] or 0,
                               "exp": int(time.time()) + SESSION_HOURS * 3600}).encode())
    sig = _b64(hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"

def read_token(token: str) -> Optional[dict]:
    try:
        payload, sig = token.split(".")
        good = _b64(hmac.new(SECRET_KEY.encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good): return None
        data = json.loads(_unb64(payload))
        if data["exp"] < time.time(): return None
        return data
    except Exception:
        return None

COOKIE_NAME = "wl_session"

def set_session_cookie(resp: Response, user: dict):
    resp.set_cookie(COOKIE_NAME, make_token(user), max_age=SESSION_HOURS * 3600,
                    httponly=True, secure=COOKIE_SECURE, samesite="strict", path="/")

def bootstrap_users():
    conn = get_db()
    if not db_fetchone(conn, "SELECT id FROM users WHERE role='admin'"):
        pw = ADMIN_PASSWORD or (LEGACY_ADMIN_KEY if LEGACY_ADMIN_KEY and LEGACY_ADMIN_KEY != "velektro2024" else "")
        generated = not pw
        if generated: pw = generate_password()
        db_insert(conn, "INSERT INTO users (username,password_hash,role,active) VALUES (%s,%s,'admin',1)",
                  (ADMIN_USERNAME, hash_password(pw)))
        if generated:
            print("=" * 64)
            print(f"[SETUP] Admin-account aangemaakt: gebruikersnaam '{ADMIN_USERNAME}'")
            print(f"[SETUP] Tijdelijk wachtwoord: {pw}")
            print("[SETUP] Log in en wijzig dit wachtwoord meteen.")
            print("=" * 64)
        else:
            print(f"[SETUP] Admin-account '{ADMIN_USERNAME}' aangemaakt met wachtwoord uit de omgevingsvariabelen.")
    # Noodreset: ADMIN_RESET_PASSWORD=1 zet het admin-wachtwoord terug op ADMIN_PASSWORD
    elif os.getenv("ADMIN_RESET_PASSWORD") == "1" and ADMIN_PASSWORD:
        db_run(conn, "UPDATE users SET password_hash=%s, active=1, token_version=token_version+1 "
                     "WHERE role='admin' AND LOWER(username)=LOWER(%s)", (hash_password(ADMIN_PASSWORD), ADMIN_USERNAME))
        print(f"[SETUP] Wachtwoord van '{ADMIN_USERNAME}' teruggezet op ADMIN_PASSWORD. "
              "Verwijder ADMIN_RESET_PASSWORD nu uit de variabelen.")
    # Account per standaardhandelaar (zonder wachtwoord: admin genereert dat in het portaal)
    for name in DEFAULT_DEALERS:
        d = db_fetchone(conn, "SELECT id FROM dealers WHERE LOWER(name)=LOWER(%s)", (name,))
        if d and not db_fetchone(conn, "SELECT id FROM users WHERE dealer_id=%s", (d["id"],)):
            uname = re.sub(r"[^a-z0-9]", "", name.lower())
            if not db_fetchone(conn, "SELECT id FROM users WHERE username=%s", (uname,)):
                db_insert(conn, "INSERT INTO users (username,password_hash,role,dealer_id,active) "
                                "VALUES (%s,'','dealer',%s,1)", (uname, d["id"]))
    conn.close()

init_db()
migrate_db()
bootstrap_users()

# ── RATE LIMITING (in-memory) ────────────────────────────────────────────────
_hits: dict = defaultdict(deque)

def client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip()   # laatste hop = toegevoegd door Railway-proxy
    return request.client.host if request.client else "?"

def rate_limit(key: str, limit: int, window: int):
    now = time.time()
    q = _hits[key]
    while q and q[0] < now - window: q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Te veel pogingen. Probeer het later opnieuw.")
    q.append(now)

# ── AUTH DEPENDENCIES ────────────────────────────────────────────────────────
def current_user(request: Request) -> dict:
    # CSRF-bescherming: naast SameSite=Strict moet elke wijziging een eigen header meesturen
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-requested-with") != "welease":
        raise HTTPException(403, "Ongeldige aanvraag")
    tok = request.cookies.get(COOKIE_NAME)
    data = read_token(tok) if tok else None
    if not data:
        raise HTTPException(401, "Niet ingelogd")
    conn = get_db()
    user = db_fetchone(conn,
        "SELECT u.id,u.username,u.role,u.dealer_id,u.active,u.token_version,d.name AS dealer_name "
        "FROM users u LEFT JOIN dealers d ON d.id=u.dealer_id WHERE u.id=%s", (data["uid"],))
    conn.close()
    if not user or not user["active"] or (user["token_version"] or 0) != data["tv"]:
        raise HTTPException(401, "Sessie verlopen")
    if user["role"] == "dealer" and not user["dealer_id"]:
        raise HTTPException(403, "Account niet gekoppeld aan een handelaar")
    return user

def require_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "Alleen voor beheerders")
    return user

def is_admin(user): return user["role"] == "admin"

# ── VALIDATIE ────────────────────────────────────────────────────────────────
EMAIL_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[^@\s<>\"']+$")
STATUSES = ("nieuw", "in behandeling", "behandeld", "geannuleerd")

def _check_img(v):
    if v in (None, ""): return None
    if len(v) > 4_000_000: raise ValueError("Afbeelding te groot (max ±3 MB)")
    if not (v.startswith("data:image/") or v.startswith("https://") or v.startswith("/")):
        raise ValueError("Ongeldige afbeelding")
    if v.startswith("data:image/svg"): raise ValueError("SVG niet toegestaan")
    return v

def _check_email(v):
    v = (v or "").strip()
    if v and not EMAIL_RE.match(v): raise ValueError("Ongeldig e-mailadres")
    return v

ImgStr   = Annotated[Optional[str], AfterValidator(_check_img)]
EmailStr = Annotated[str, Field(max_length=200), AfterValidator(_check_email)]

# ── MODELS ───────────────────────────────────────────────────────────────────
S = lambda n=200: Field("", max_length=n)

class LoginIn(BaseModel):
    username: str = Field(max_length=100); password: str = Field(max_length=200)

class PasswordChangeIn(BaseModel):
    current_password: str = Field(max_length=200)
    new_password: str = Field(min_length=10, max_length=200)

class BikeIn(BaseModel):
    brand: str = Field(min_length=1, max_length=100); model: str = Field(min_length=1, max_length=150)
    price_orig: float = Field(gt=0, lt=100_000)
    type_nl: str=S(); type_fr: str=S(); type_en: str=S(); type_tr: str=S(); type_ru: str=S()
    desc_nl: str=S(4000); desc_fr: str=S(4000); desc_en: str=S(4000); desc_tr: str=S(4000); desc_ru: str=S(4000)
    sizes: list[str] = Field(default_factory=list, max_length=30)
    motor_badge: int = Field(0, ge=0, le=1); img: ImgStr = None
    motor_type: str=S(100); batteries: list[str] = Field(default_factory=list, max_length=20)
    discount_percent: float = Field(0, ge=0, le=100)
    price_disc: Optional[float] = Field(None, ge=0, lt=100_000)
    dealer_id: Optional[int] = None          # genegeerd voor handelaars (altijd hun eigen id)

class ClientIn(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9-]{1,60}$"); name: str = Field(min_length=1, max_length=120)
    logo_html: str = S(20000)
    primary_color: str = Field("#2d8f4e", pattern=r"^#[0-9a-fA-F]{3,8}$")
    dark_color: str = Field("#1a3a2a", pattern=r"^#[0-9a-fA-F]{3,8}$")
    contact_email: EmailStr = ""; languages: list[str] = ["nl"]; active: int = Field(1, ge=0, le=1)

class ClientBikeIn(BaseModel):
    bike_id: int
    discount_percent: float = Field(0, ge=0, le=100)
    price_disc: Optional[float] = Field(None, ge=0)

class StoreIn(BaseModel):
    city: str = Field(min_length=1, max_length=100); name: str=S(); address: str=S(300); phone: str=S(50)
    email: EmailStr = ""; note: str=S(1000); img: ImgStr=None; sort_order: int=0

class SubmissionIn(BaseModel):
    client_slug: str = Field(max_length=60)
    bike_id: Optional[int] = None
    bike_brand: str=S(100); bike_model: str=S(150)
    store_name: str=S(); store_email: EmailStr = ""
    voornaam: str = Field(min_length=1, max_length=100); achternaam: str = Field(min_length=1, max_length=100)
    email: EmailStr; tel: str = Field(min_length=1, max_length=50)
    bedrijf: str=S(); maat: str=S(50); batterij: str=S(50)
    betaling: str=S(100); opmerking: str=S(3000); lang: str=S(5)

class SubmissionStatus(BaseModel):
    status: Literal["nieuw", "in behandeling", "behandeld", "geannuleerd"]

class BikePrice(BaseModel):
    discount_percent: float = Field(0, ge=0, le=100)
    price_disc: Optional[float] = Field(None, ge=0)

class DealerIn(BaseModel):
    name: str = Field(min_length=1, max_length=100); email: EmailStr = ""

class DealerUserIn(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9._-]{3,40}$")

class UserUpdate(BaseModel):
    active: int = Field(ge=0, le=1)

# ── HELPERS ──────────────────────────────────────────────────────────────────
def monthly_price(price_disc):
    return round((price_disc - 500) / 36, 2)

def e(v) -> str:
    return html.escape(str(v or ""), quote=True)

BIKE_SELECT = ("SELECT b.*, d.name AS dealer_name FROM bikes b "
               "LEFT JOIN dealers d ON d.id=b.dealer_id")

def get_bike_for(conn, bike_id: int, user: dict) -> dict:
    bike = db_fetchone_p(conn, BIKE_SELECT + " WHERE b.id=%s", (bike_id,))
    if not bike or (not is_admin(user) and bike["dealer_id"] != user["dealer_id"]):
        conn.close(); raise HTTPException(404, "Niet gevonden")
    return bike

def dealer_name(conn, dealer_id):
    if not dealer_id: return ""
    d = db_fetchone(conn, "SELECT name FROM dealers WHERE id=%s", (dealer_id,))
    if not d: raise HTTPException(400, "Onbekende handelaar")
    return d["name"]

# ── EMAIL (via Resend API) ───────────────────────────────────────────────────
def send_email(to: str, subject: str, body_html: str):
    if not RESEND_API_KEY:
        print(f"[EMAIL] RESEND_API_KEY niet ingesteld — mail naar {to} niet verstuurd.")
        return
    try:
        resend.Emails.send({"from": EMAIL_FROM, "to": [to],
                            "subject": subject.replace("\r", " ").replace("\n", " ")[:200],
                            "html": body_html})
        print(f"[EMAIL] Verstuurd naar {to}")
    except Exception as ex:
        print(f"[EMAIL] Fout bij versturen naar {to}: {ex}")

def build_email_html(sub: SubmissionIn, dealer: str, store_email: str, banner: str = "") -> str:
    rows = [
        ("Naam",             f"{e(sub.voornaam)} {e(sub.achternaam)}"),
        ("E-mail",           f'<a href="mailto:{e(sub.email)}" style="color:#1270B3">{e(sub.email)}</a>'),
        ("Telefoon",         f'<a href="tel:{e(sub.tel)}" style="color:#1270B3">{e(sub.tel)}</a>'),
        ("Bedrijf/Afdeling", e(sub.bedrijf) or "–"),
        ("Fiets",            f"<strong>{e(sub.bike_brand)} {e(sub.bike_model)}</strong>"),
        ("Handelaar",        e(dealer) or "–"),
        ("Maat",             e(sub.maat) or "–"),
        ("Batterij",         e(sub.batterij) or "–"),
        ("Betaling",         e(sub.betaling) or "–"),
        ("Gewenste winkel",  e(sub.store_name) or "–"),
        ("Winkel e-mail",    e(store_email) or "–"),
        ("Klant",            e(sub.client_slug)),
        ("Taal",             e(sub.lang)),
        ("Opmerkingen",      e(sub.opmerking).replace("\n", "<br>") or "–"),
    ]
    rows_html = "".join(
        f"<tr><td style='padding:10px 14px;font-weight:700;color:#5C5C63;white-space:nowrap;font-size:13px;"
        f"border-bottom:1px solid #E3E5E8'>{k}</td>"
        f"<td style='padding:10px 14px;color:#0A0A0A;font-size:13px;border-bottom:1px solid #E3E5E8'>{v}</td></tr>"
        for k, v in rows)
    banner_html = (f"<div style='background:#FFF4EF;border:1px solid #F8C4B0;border-radius:6px;padding:10px 14px;"
                   f"margin-bottom:16px;font-size:12px;color:#C8400F'>{banner}</div>") if banner else ""
    return f"""
    <div style="font-family:Figtree,Arial,sans-serif;max-width:600px;margin:0 auto;background:#fff;border:1px solid #E3E5E8;border-radius:8px;overflow:hidden">
      <div style="background:#0A0A0A;padding:24px 28px">
        <img src="{e(PORTAL_URL)}/static/welease-logo-light.png" alt="Welease" height="40" style="display:block;height:40px;width:auto;margin-bottom:18px;border:0"/>
        <div style="color:#F05221;font-size:11px;font-weight:800;letter-spacing:1.5px;text-transform:uppercase">Nieuwe aanvraag</div>
        <h2 style="color:#fff;margin:6px 0 0;font-size:22px;font-weight:900;letter-spacing:-.5px">{e(sub.bike_brand)} {e(sub.bike_model)}</h2>
      </div>
      <div style="padding:22px 24px">
        {banner_html}
        <table style="width:100%;border-collapse:collapse">{rows_html}</table>
        <p style="margin:20px 0 0;font-size:13px;color:#5C5C63">Neem zo snel mogelijk contact op met de klant om een afspraak te plannen.</p>
      </div>
      <div style="padding:14px 24px;border-top:1px solid #E3E5E8;text-align:center">
        <a href="{e(PORTAL_URL)}" style="display:inline-block;background:#0A0A0A;color:#fff;text-decoration:none;font-size:12px;font-weight:800;letter-spacing:1px;text-transform:uppercase;padding:10px 18px;border-radius:5px">Open het portaal</a>
      </div>
    </div>"""

# ── STATIC ───────────────────────────────────────────────────────────────────
ADMIN_HTML = os.path.join(os.path.dirname(__file__), "admin.html")
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")

@app.get("/", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
async def serve_admin():
    try:
        with open(ADMIN_HTML, encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers={"Cache-Control": "no-cache"})
    except FileNotFoundError:
        return HTMLResponse("<h1>admin.html niet gevonden</h1>", status_code=404)

# ════════════════════════════════════════════════════════════════════════════
# AUTH
# ════════════════════════════════════════════════════════════════════════════
def _me(user):
    return {"id": user["id"], "username": user["username"], "role": user["role"],
            "dealer_id": user["dealer_id"], "dealer_name": user.get("dealer_name")}

@app.post("/api/auth/login")
async def login(body: LoginIn, request: Request, response: Response):
    ip = client_ip(request)
    rate_limit(f"login:{ip}", 10, 900)
    rate_limit(f"login-user:{body.username.lower()}", 10, 900)
    conn = get_db()
    user = db_fetchone(conn,
        "SELECT u.*, d.name AS dealer_name FROM users u LEFT JOIN dealers d ON d.id=u.dealer_id "
        "WHERE LOWER(u.username)=LOWER(%s)", (body.username.strip(),))
    if user and user["password_hash"]:
        ok = verify_password(body.password, user["password_hash"])
    else:
        verify_password(body.password, _DUMMY_HASH)   # zelfde rekentijd: verraadt niet of de gebruiker bestaat
        ok = False
    if not ok or not user["active"]:
        conn.close(); raise HTTPException(401, "Gebruikersnaam of wachtwoord klopt niet")
    db_run(conn, "UPDATE users SET last_login=%s WHERE id=%s", (time.strftime("%Y-%m-%d %H:%M:%S"), user["id"]))
    conn.close()
    _hits.pop(f"login-user:{body.username.lower()}", None)
    set_session_cookie(response, user)
    return _me(user)

@app.post("/api/auth/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}

@app.get("/api/auth/me")
async def me(user=Depends(current_user)):
    return _me(user)

@app.post("/api/auth/password")
async def change_password(body: PasswordChangeIn, request: Request, response: Response, user=Depends(current_user)):
    rate_limit(f"pw:{user['id']}", 5, 900)
    conn = get_db()
    row = db_fetchone(conn, "SELECT * FROM users WHERE id=%s", (user["id"],))
    if not verify_password(body.current_password, row["password_hash"]):
        conn.close(); raise HTTPException(400, "Huidig wachtwoord klopt niet")
    db_run(conn, "UPDATE users SET password_hash=%s, token_version=token_version+1 WHERE id=%s",
           (hash_password(body.new_password), user["id"]))
    row = db_fetchone(conn, "SELECT * FROM users WHERE id=%s", (user["id"],))
    conn.close()
    set_session_cookie(response, row)     # andere sessies worden ongeldig, deze blijft actief
    return {"ok": True}

# ════════════════════════════════════════════════════════════════════════════
# BACKUP
# ════════════════════════════════════════════════════════════════════════════
@app.get("/api/admin/backup")
async def backup_db(auth=Depends(require_admin)):
    conn = get_db()
    data = {
        "dealers":      db_fetchall(conn,   "SELECT * FROM dealers"),
        "users":        db_fetchall(conn,   "SELECT id,username,role,dealer_id,active,created_at,last_login FROM users"),
        "bikes":        db_fetchall_p(conn, "SELECT * FROM bikes"),
        "clients":      db_fetchall_p(conn, "SELECT * FROM clients"),
        "client_bikes": db_fetchall(conn,   "SELECT * FROM client_bikes"),
        "client_stores":db_fetchall(conn,   "SELECT * FROM client_stores"),
        "submissions":  db_fetchall(conn,   "SELECT * FROM submissions"),
    }
    conn.close()
    return data

# ════════════════════════════════════════════════════════════════════════════
# DEALERS & ACCOUNTS (alleen admin)
# ════════════════════════════════════════════════════════════════════════════
@app.get("/api/admin/dealers")
async def list_dealers(user=Depends(current_user)):
    conn = get_db()
    if not is_admin(user):
        rows = db_fetchall(conn, "SELECT id,name FROM dealers WHERE id=%s", (user["dealer_id"],))
        conn.close(); return rows
    dealers = db_fetchall(conn,
        "SELECT d.*, "
        "(SELECT COUNT(*) FROM bikes b WHERE b.dealer_id=d.id) AS bike_count, "
        "(SELECT COUNT(*) FROM submissions s WHERE s.dealer_id=d.id AND s.status='nieuw') AS new_count, "
        "(SELECT COUNT(*) FROM submissions s WHERE s.dealer_id=d.id) AS sub_count "
        "FROM dealers d ORDER BY d.name")
    users = db_fetchall(conn,
        "SELECT id,username,role,dealer_id,active,last_login,"
        "CASE WHEN password_hash<>'' THEN 1 ELSE 0 END AS has_password FROM users WHERE dealer_id IS NOT NULL")
    conn.close()
    for d in dealers:
        d["users"] = [u for u in users if u["dealer_id"] == d["id"]]
    return dealers

@app.post("/api/admin/dealers", status_code=201)
async def create_dealer(body: DealerIn, auth=Depends(require_admin)):
    conn = get_db()
    if db_fetchone(conn, "SELECT id FROM dealers WHERE LOWER(name)=LOWER(%s)", (body.name.strip(),)):
        conn.close(); raise HTTPException(400, "Deze handelaar bestaat al")
    new_id = db_insert(conn, "INSERT INTO dealers (name,email) VALUES (%s,%s)", (body.name.strip(), body.email))
    row = db_fetchone(conn, "SELECT * FROM dealers WHERE id=%s", (new_id,))
    conn.close(); return row

@app.put("/api/admin/dealers/{dealer_id}")
async def update_dealer(dealer_id: int, body: DealerIn, auth=Depends(require_admin)):
    conn = get_db()
    clash = db_fetchone(conn, "SELECT id FROM dealers WHERE LOWER(name)=LOWER(%s) AND id<>%s", (body.name.strip(), dealer_id))
    if clash:
        conn.close(); raise HTTPException(400, "Naam al in gebruik")
    db_run(conn, "UPDATE dealers SET name=%s, email=%s WHERE id=%s", (body.name.strip(), body.email, dealer_id))
    db_run(conn, "UPDATE bikes SET supplier=%s WHERE dealer_id=%s", (body.name.strip(), dealer_id))
    row = db_fetchone(conn, "SELECT * FROM dealers WHERE id=%s", (dealer_id,))
    conn.close()
    if not row: raise HTTPException(404, "Niet gevonden")
    return row

@app.delete("/api/admin/dealers/{dealer_id}")
async def delete_dealer(dealer_id: int, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn, "UPDATE bikes SET dealer_id=NULL, supplier='' WHERE dealer_id=%s", (dealer_id,))
    db_run(conn, "DELETE FROM users WHERE dealer_id=%s", (dealer_id,))
    db_run(conn, "UPDATE submissions SET dealer_id=NULL WHERE dealer_id=%s", (dealer_id,))
    db_run(conn, "DELETE FROM dealers WHERE id=%s", (dealer_id,))
    conn.close(); return {"ok": True}

@app.post("/api/admin/dealers/{dealer_id}/users", status_code=201)
async def create_dealer_user(dealer_id: int, body: DealerUserIn, auth=Depends(require_admin)):
    conn = get_db()
    if not db_fetchone(conn, "SELECT id FROM dealers WHERE id=%s", (dealer_id,)):
        conn.close(); raise HTTPException(404, "Handelaar niet gevonden")
    if db_fetchone(conn, "SELECT id FROM users WHERE LOWER(username)=LOWER(%s)", (body.username,)):
        conn.close(); raise HTTPException(400, "Gebruikersnaam bestaat al")
    pw = generate_password()
    new_id = db_insert(conn, "INSERT INTO users (username,password_hash,role,dealer_id,active) VALUES (%s,%s,'dealer',%s,1)",
                       (body.username, hash_password(pw), dealer_id))
    conn.close()
    return {"id": new_id, "username": body.username, "password": pw}

@app.post("/api/admin/users/{user_id}/reset-password")
async def reset_user_password(user_id: int, auth=Depends(require_admin)):
    conn = get_db()
    u = db_fetchone(conn, "SELECT * FROM users WHERE id=%s", (user_id,))
    if not u or u["role"] == "admin":
        conn.close(); raise HTTPException(404, "Niet gevonden")
    pw = generate_password()
    db_run(conn, "UPDATE users SET password_hash=%s, token_version=token_version+1 WHERE id=%s",
           (hash_password(pw), user_id))
    conn.close()
    return {"username": u["username"], "password": pw}

@app.put("/api/admin/users/{user_id}")
async def update_user(user_id: int, body: UserUpdate, auth=Depends(require_admin)):
    conn = get_db()
    u = db_fetchone(conn, "SELECT * FROM users WHERE id=%s", (user_id,))
    if not u or u["role"] == "admin":
        conn.close(); raise HTTPException(404, "Niet gevonden")
    db_run(conn, "UPDATE users SET active=%s, token_version=token_version+1 WHERE id=%s", (body.active, user_id))
    conn.close(); return {"ok": True}

@app.delete("/api/admin/users/{user_id}")
async def delete_user(user_id: int, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn, "DELETE FROM users WHERE id=%s AND role<>'admin'", (user_id,))
    conn.close(); return {"ok": True}

# ════════════════════════════════════════════════════════════════════════════
# BIKES (admin: alles — handelaar: enkel eigen fietsen)
# ════════════════════════════════════════════════════════════════════════════
@app.get("/api/admin/bikes")
async def list_bikes(user=Depends(current_user)):
    conn = get_db()
    if is_admin(user):
        rows = db_fetchall_p(conn, BIKE_SELECT + " ORDER BY b.brand,b.model")
    else:
        rows = db_fetchall_p(conn, BIKE_SELECT + " WHERE b.dealer_id=%s ORDER BY b.brand,b.model", (user["dealer_id"],))
    conn.close(); return rows

BIKE_COLS = ("brand,model,price_orig,type_nl,type_fr,type_en,type_tr,type_ru,"
             "desc_nl,desc_fr,desc_en,desc_tr,desc_ru,sizes,motor_badge,img,motor_type,batteries,"
             "discount_percent,price_disc,supplier,dealer_id")

def _bike_values(bike: BikeIn, dealer_id, supplier):
    return (bike.brand.strip(), bike.model.strip(), bike.price_orig, bike.type_nl, bike.type_fr, bike.type_en,
            bike.type_tr, bike.type_ru, bike.desc_nl, bike.desc_fr, bike.desc_en, bike.desc_tr, bike.desc_ru,
            json.dumps([s.strip()[:20] for s in bike.sizes if s.strip()]), bike.motor_badge, bike.img,
            bike.motor_type, json.dumps([s.strip()[:20] for s in bike.batteries if s.strip()]),
            bike.discount_percent, bike.price_disc, supplier, dealer_id)

@app.post("/api/admin/bikes", status_code=201)
async def create_bike(bike: BikeIn, user=Depends(current_user)):
    conn = get_db()
    dealer_id = bike.dealer_id if is_admin(user) else user["dealer_id"]
    supplier = dealer_name(conn, dealer_id)
    new_id = db_insert(conn, f"INSERT INTO bikes ({BIKE_COLS}) VALUES ({','.join(['%s']*22)})",
                       _bike_values(bike, dealer_id, supplier))
    row = db_fetchone_p(conn, BIKE_SELECT + " WHERE b.id=%s", (new_id,))
    conn.close(); return row

@app.put("/api/admin/bikes/{bike_id}")
async def update_bike(bike_id: int, bike: BikeIn, user=Depends(current_user)):
    conn = get_db()
    get_bike_for(conn, bike_id, user)
    dealer_id = bike.dealer_id if is_admin(user) else user["dealer_id"]
    supplier = dealer_name(conn, dealer_id)
    sets = ",".join(f"{c}=%s" for c in BIKE_COLS.split(","))
    db_run(conn, f"UPDATE bikes SET {sets} WHERE id=%s", _bike_values(bike, dealer_id, supplier) + (bike_id,))
    row = db_fetchone_p(conn, BIKE_SELECT + " WHERE b.id=%s", (bike_id,))
    conn.close(); return row

@app.patch("/api/admin/bikes/{bike_id}/pricing")
async def patch_bike_pricing(bike_id: int, price: BikePrice, user=Depends(current_user)):
    conn = get_db()
    get_bike_for(conn, bike_id, user)
    db_run(conn, "UPDATE bikes SET discount_percent=%s, price_disc=%s WHERE id=%s",
           (price.discount_percent, price.price_disc, bike_id))
    row = db_fetchone_p(conn, BIKE_SELECT + " WHERE b.id=%s", (bike_id,))
    conn.close(); return row

@app.delete("/api/admin/bikes/{bike_id}")
async def delete_bike(bike_id: int, user=Depends(current_user)):
    conn = get_db()
    get_bike_for(conn, bike_id, user)
    db_run(conn, "DELETE FROM client_bikes WHERE bike_id=%s", (bike_id,))
    db_run(conn, "DELETE FROM bikes WHERE id=%s", (bike_id,))
    conn.close(); return {"ok": True}

@app.post("/api/admin/bikes/{bike_id}/assign-all")
async def assign_bike_to_all(bike_id: int, auth=Depends(require_admin)):
    conn = get_db()
    for c in db_fetchall(conn, "SELECT id FROM clients WHERE active=1"):
        if not db_fetchone(conn, "SELECT id FROM client_bikes WHERE client_id=%s AND bike_id=%s", (c["id"], bike_id)):
            db_insert(conn, "INSERT INTO client_bikes (client_id,bike_id,discount_percent,price_disc) VALUES (%s,%s,0,NULL)",
                      (c["id"], bike_id))
    conn.close(); return {"ok": True}

@app.get("/api/admin/matrix")
async def get_assignment_matrix(user=Depends(current_user)):
    conn = get_db()
    if is_admin(user):
        rows = db_fetchall(conn, "SELECT client_id, bike_id FROM client_bikes")
    else:
        rows = db_fetchall(conn, "SELECT cb.client_id, cb.bike_id FROM client_bikes cb "
                                 "JOIN bikes b ON b.id=cb.bike_id WHERE b.dealer_id=%s", (user["dealer_id"],))
    conn.close(); return rows

# ════════════════════════════════════════════════════════════════════════════
# CLIENTS (admin — handelaars zien enkel namen)
# ════════════════════════════════════════════════════════════════════════════
@app.get("/api/admin/clients")
async def list_clients(user=Depends(current_user)):
    conn = get_db()
    if is_admin(user):
        rows = db_fetchall_p(conn, "SELECT * FROM clients ORDER BY name")
    else:
        rows = db_fetchall(conn, "SELECT id, slug, name FROM clients ORDER BY name")
    conn.close(); return rows

@app.post("/api/admin/clients", status_code=201)
async def create_client(client: ClientIn, auth=Depends(require_admin)):
    conn = get_db()
    if db_fetchone(conn, "SELECT id FROM clients WHERE slug=%s", (client.slug,)):
        conn.close(); raise HTTPException(400, "Slug bestaat al")
    new_id = db_insert(conn,
        "INSERT INTO clients (slug,name,logo_html,primary_color,dark_color,contact_email,languages,active) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (client.slug, client.name, client.logo_html, client.primary_color, client.dark_color,
         client.contact_email, json.dumps(client.languages), client.active))
    row = db_fetchone_p(conn, "SELECT * FROM clients WHERE id=%s", (new_id,))
    conn.close(); return row

@app.put("/api/admin/clients/{client_id}")
async def update_client(client_id: int, client: ClientIn, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn,
        "UPDATE clients SET slug=%s,name=%s,logo_html=%s,primary_color=%s,dark_color=%s,"
        "contact_email=%s,languages=%s,active=%s WHERE id=%s",
        (client.slug, client.name, client.logo_html, client.primary_color, client.dark_color,
         client.contact_email, json.dumps(client.languages), client.active, client_id))
    row = db_fetchone_p(conn, "SELECT * FROM clients WHERE id=%s", (client_id,))
    conn.close()
    if not row: raise HTTPException(404, "Niet gevonden")
    return row

@app.delete("/api/admin/clients/{client_id}")
async def delete_client(client_id: int, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn, "DELETE FROM client_bikes WHERE client_id=%s", (client_id,))
    db_run(conn, "DELETE FROM client_stores WHERE client_id=%s", (client_id,))
    db_run(conn, "DELETE FROM clients WHERE id=%s", (client_id,))
    conn.close(); return {"ok": True}

@app.get("/api/admin/clients/{client_id}/bikes")
async def list_client_bikes(client_id: int, auth=Depends(require_admin)):
    conn = get_db()
    rows = db_fetchall_p(conn,
        "SELECT b.*, cb.discount_percent FROM bikes b "
        "JOIN client_bikes cb ON b.id=cb.bike_id WHERE cb.client_id=%s ORDER BY b.brand,b.model", (client_id,))
    conn.close(); return rows

@app.post("/api/admin/clients/{client_id}/bikes", status_code=201)
async def assign_bike(client_id: int, cb: ClientBikeIn, auth=Depends(require_admin)):
    conn = get_db()
    if db_fetchone(conn, "SELECT id FROM client_bikes WHERE client_id=%s AND bike_id=%s", (client_id, cb.bike_id)):
        db_run(conn, "UPDATE client_bikes SET discount_percent=%s, price_disc=%s WHERE client_id=%s AND bike_id=%s",
               (cb.discount_percent, cb.price_disc, client_id, cb.bike_id))
    else:
        db_insert(conn, "INSERT INTO client_bikes (client_id,bike_id,discount_percent,price_disc) VALUES (%s,%s,%s,%s)",
                  (client_id, cb.bike_id, cb.discount_percent, cb.price_disc))
    conn.close(); return {"ok": True}

@app.put("/api/admin/clients/{client_id}/bikes/{bike_id}")
async def update_client_bike(client_id: int, bike_id: int, cb: ClientBikeIn, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn, "UPDATE client_bikes SET discount_percent=%s, price_disc=%s WHERE client_id=%s AND bike_id=%s",
           (cb.discount_percent, cb.price_disc, client_id, bike_id))
    conn.close(); return {"ok": True}

@app.delete("/api/admin/clients/{client_id}/bikes/{bike_id}")
async def remove_client_bike(client_id: int, bike_id: int, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn, "DELETE FROM client_bikes WHERE client_id=%s AND bike_id=%s", (client_id, bike_id))
    conn.close(); return {"ok": True}

@app.get("/api/admin/clients/{client_id}/stores")
async def list_stores(client_id: int, auth=Depends(require_admin)):
    conn = get_db()
    rows = db_fetchall(conn, "SELECT * FROM client_stores WHERE client_id=%s ORDER BY sort_order,id", (client_id,))
    conn.close(); return rows

@app.post("/api/admin/clients/{client_id}/stores", status_code=201)
async def create_store(client_id: int, store: StoreIn, auth=Depends(require_admin)):
    conn = get_db()
    new_id = db_insert(conn,
        "INSERT INTO client_stores (client_id,city,name,address,phone,email,note,img,sort_order) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (client_id, store.city, store.name, store.address, store.phone, store.email, store.note, store.img, store.sort_order))
    row = db_fetchone(conn, "SELECT * FROM client_stores WHERE id=%s", (new_id,))
    conn.close(); return row

@app.put("/api/admin/clients/{client_id}/stores/{store_id}")
async def update_store(client_id: int, store_id: int, store: StoreIn, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn,
        "UPDATE client_stores SET city=%s,name=%s,address=%s,phone=%s,email=%s,note=%s,img=%s,sort_order=%s "
        "WHERE id=%s AND client_id=%s",
        (store.city, store.name, store.address, store.phone, store.email, store.note, store.img, store.sort_order,
         store_id, client_id))
    row = db_fetchone(conn, "SELECT * FROM client_stores WHERE id=%s", (store_id,))
    conn.close(); return row

@app.delete("/api/admin/clients/{client_id}/stores/{store_id}")
async def delete_store(client_id: int, store_id: int, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn, "DELETE FROM client_stores WHERE id=%s AND client_id=%s", (store_id, client_id))
    conn.close(); return {"ok": True}

# ════════════════════════════════════════════════════════════════════════════
# SUBMISSIONS
# ════════════════════════════════════════════════════════════════════════════
def _send_submission_emails(sub: SubmissionIn, store_email: str, dealer: Optional[dict]):
    subject = f"Nieuwe aanvraag: {sub.bike_brand} {sub.bike_model} – {sub.voornaam} {sub.achternaam}"
    dname = dealer["name"] if dealer else ""
    sent = set()
    if store_email:
        send_email(store_email, subject, build_email_html(sub, dname, store_email)); sent.add(store_email.lower())
    if dealer and dealer.get("email") and dealer["email"].lower() not in sent:
        send_email(dealer["email"], subject,
                   build_email_html(sub, dname, store_email, "Deze aanvraag staat ook in je dashboard op het portaal."))
        sent.add(dealer["email"].lower())
    if NOTIFY_EMAIL and NOTIFY_EMAIL.lower() not in sent:
        send_email(NOTIFY_EMAIL, f"[KOPIE] {subject}",
                   build_email_html(sub, dname, store_email, "Interne kopie voor Welease."))

@app.post("/api/submit", status_code=201)
async def submit_request(sub: SubmissionIn, request: Request, background_tasks: BackgroundTasks):
    rate_limit(f"submit:{client_ip(request)}", 8, 600)
    conn = get_db()
    client = db_fetchone(conn, "SELECT id FROM clients WHERE slug=%s AND active=1", (sub.client_slug,))
    if not client:
        conn.close(); raise HTTPException(404, "Onbekende klant")

    # Fiets bepalen: via bike_id of anders merk + model — en enkel fietsen van deze klant
    bike = None
    if sub.bike_id:
        bike = db_fetchone(conn, "SELECT b.* FROM bikes b JOIN client_bikes cb ON cb.bike_id=b.id "
                                 "WHERE b.id=%s AND cb.client_id=%s", (sub.bike_id, client["id"]))
    if not bike and sub.bike_brand and sub.bike_model:
        bike = db_fetchone(conn, "SELECT b.* FROM bikes b JOIN client_bikes cb ON cb.bike_id=b.id "
                                 "WHERE cb.client_id=%s AND LOWER(b.brand)=LOWER(%s) AND LOWER(b.model)=LOWER(%s) "
                                 "ORDER BY b.id LIMIT 1", (client["id"], sub.bike_brand.strip(), sub.bike_model.strip()))
    if bike:
        sub.bike_brand, sub.bike_model = bike["brand"], bike["model"]
    dealer = db_fetchone(conn, "SELECT * FROM dealers WHERE id=%s", (bike["dealer_id"],)) if bike and bike["dealer_id"] else None

    # Mail enkel naar een adres dat in het platform gekend is (winkel of handelaar) — geen open mailrelay
    store_email = ""
    if sub.store_email:
        st = db_fetchone(conn, "SELECT email FROM client_stores WHERE LOWER(email)=LOWER(%s) "
                               "UNION SELECT email FROM dealers WHERE LOWER(email)=LOWER(%s)",
                         (sub.store_email, sub.store_email))
        store_email = st["email"] if st else ""
        if not st:
            print(f"[SECURITY] Onbekend winkeladres genegeerd bij aanvraag voor {sub.client_slug}")

    new_id = db_insert(conn,
        "INSERT INTO submissions (client_slug,bike_id,dealer_id,bike_brand,bike_model,store_name,store_email,"
        "voornaam,achternaam,email,tel,bedrijf,maat,batterij,betaling,opmerking,lang) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (sub.client_slug, bike["id"] if bike else None, dealer["id"] if dealer else None,
         sub.bike_brand, sub.bike_model, sub.store_name, store_email,
         sub.voornaam, sub.achternaam, sub.email, sub.tel, sub.bedrijf, sub.maat, sub.batterij,
         sub.betaling, sub.opmerking, sub.lang or "nl"))
    conn.close()
    background_tasks.add_task(_send_submission_emails, sub, store_email, dealer)
    return {"ok": True, "id": new_id}

SUB_SELECT = ("SELECT s.*, d.name AS dealer_name FROM submissions s LEFT JOIN dealers d ON d.id=s.dealer_id WHERE 1=1")

@app.get("/api/admin/submissions")
async def list_submissions(client_slug: Optional[str] = None, status: Optional[str] = None,
                           dealer_id: Optional[int] = None, user=Depends(current_user)):
    conn = get_db()
    q = SUB_SELECT; params = []
    if not is_admin(user):
        q += " AND s.dealer_id=%s"; params.append(user["dealer_id"])
    elif dealer_id is not None:
        if dealer_id == 0: q += " AND s.dealer_id IS NULL"
        else: q += " AND s.dealer_id=%s"; params.append(dealer_id)
    if client_slug: q += " AND s.client_slug=%s"; params.append(client_slug)
    if status:      q += " AND s.status=%s";      params.append(status)
    q += " ORDER BY s.created_at DESC, s.id DESC"
    rows = db_fetchall(conn, q, params)
    conn.close(); return rows

@app.get("/api/admin/submissions/stats")
async def submission_stats(user=Depends(current_user)):
    conn = get_db()
    where, params = ("", ()) if is_admin(user) else (" WHERE dealer_id=%s", (user["dealer_id"],))
    and_ = " AND " if where else " WHERE "
    total = db_fetchone(conn, f"SELECT COUNT(*) AS n FROM submissions{where}", params)["n"]
    new   = db_fetchone(conn, f"SELECT COUNT(*) AS n FROM submissions{where}{and_}status='nieuw'", params)["n"]
    busy  = db_fetchone(conn, f"SELECT COUNT(*) AS n FROM submissions{where}{and_}status='in behandeling'", params)["n"]
    done  = db_fetchone(conn, f"SELECT COUNT(*) AS n FROM submissions{where}{and_}status='behandeld'", params)["n"]
    by_client = db_fetchall(conn, f"SELECT client_slug, COUNT(*) AS cnt FROM submissions{where} "
                                  "GROUP BY client_slug ORDER BY cnt DESC", params)
    conn.close()
    return {"total": total, "new": new, "busy": busy, "done": done, "by_client": by_client}

@app.put("/api/admin/submissions/{sub_id}")
async def update_submission_status(sub_id: int, body: SubmissionStatus, user=Depends(current_user)):
    conn = get_db()
    s = db_fetchone(conn, "SELECT id, dealer_id FROM submissions WHERE id=%s", (sub_id,))
    if not s or (not is_admin(user) and s["dealer_id"] != user["dealer_id"]):
        conn.close(); raise HTTPException(404, "Niet gevonden")
    db_run(conn, "UPDATE submissions SET status=%s, updated_at=%s WHERE id=%s",
           (body.status, time.strftime("%Y-%m-%d %H:%M:%S"), sub_id))
    conn.close(); return {"ok": True}

@app.delete("/api/admin/submissions/{sub_id}")
async def delete_submission(sub_id: int, auth=Depends(require_admin)):
    conn = get_db()
    db_run(conn, "DELETE FROM submissions WHERE id=%s", (sub_id,))
    conn.close(); return {"ok": True}

# ════════════════════════════════════════════════════════════════════════════
# PUBLIC CLIENT API
# ════════════════════════════════════════════════════════════════════════════
@app.get("/api/client/{slug}")
async def get_client_config(slug: str):
    conn = get_db()
    client = db_fetchone_p(conn, "SELECT id,slug,name,logo_html,primary_color,dark_color,contact_email,languages,active "
                                 "FROM clients WHERE slug=%s AND active=1", (slug,))
    if not client:
        conn.close(); raise HTTPException(404, "Klant niet gevonden")
    rows = db_fetchall_p(conn,
        "SELECT b.*, d.name AS dealer_name FROM bikes b JOIN client_bikes cb ON b.id=cb.bike_id "
        "LEFT JOIN dealers d ON d.id=b.dealer_id WHERE cb.client_id=%s ORDER BY b.brand,b.model", (client["id"],))
    bikes = []
    for b in rows:
        if b.get("price_disc") is not None:
            price_disc = round(float(b["price_disc"]), 2)
            disc_pct = round((1 - price_disc / b["price_orig"]) * 100, 1) if b["price_orig"] else 0
        else:
            disc_pct = b.get("discount_percent") or 0
            price_disc = round(b["price_orig"] * (1 - disc_pct / 100), 2)
        b["priceDisc"] = price_disc
        b["savings"] = round(b["price_orig"] - price_disc, 2)
        b["discount_percent"] = disc_pct
        b["monthly"] = monthly_price(price_disc)
        bikes.append(b)
    stores = db_fetchall(conn, "SELECT * FROM client_stores WHERE client_id=%s ORDER BY sort_order,id", (client["id"],))
    conn.close()
    return {"client": client, "bikes": bikes, "stores": stores}

@app.get("/api/clients")
async def list_active_clients():
    conn = get_db()
    rows = db_fetchall(conn, "SELECT slug, name FROM clients WHERE active=1 ORDER BY name")
    conn.close(); return rows

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
