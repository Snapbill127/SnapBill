"""
SnapBill POS - NiceGUI (web) edition.
Made by: Prabhakar Sharma
Automatic layout: the page detects phone vs desktop by itself.
  * Desktop  -> side rail, glass home, live invoice preview (unchanged).
  * Phone    -> bottom navigation bar, touch-size buttons, 2-column home,
                sticky "Net + Save" bar on the billing screen, no hero panel.
Install:   python -m pip install nicegui psycopg2-binary
           (or  pg8000  if psycopg2 is blocked on your PC)
Optional:  pyserial (Bluetooth/COM printers), pywin32 (Windows USB printers)
Run:       python app.py     ->  open http://localhost:8080
           On your phone (same Wi-Fi) open  http://<your-PC-IP>:8080
"""
import base64
from datetime import datetime, timedelta
import hashlib
import html
import json
import mimetypes
import os
import queue
import random
import re
import secrets
import socket
import ssl
import string
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse
def _storage_dir():
  base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
  path = os.path.join(base, "SnapBill", ".nicegui")
  try:
    os.makedirs(path, exist_ok=True)
  except Exception:
    path = os.path.join(os.path.expanduser("~"), ".snapbill_nicegui")
    os.makedirs(path, exist_ok=True)
  return path
os.environ.setdefault("NICEGUI_STORAGE_PATH", _storage_dir())
from nicegui import app, run, ui
# ---------------------------------------------------------------------------
# PostgreSQL driver: prefer psycopg2, fall back to pure-Python pg8000.
# ---------------------------------------------------------------------------
DB_DRIVER = None
DB_DRIVER_ERROR = ""
_pg_driver = None
try:
  import psycopg2 as _pg_driver
  DB_DRIVER = "psycopg2"
  DB_Error = _pg_driver.Error
  DB_IntegrityError = _pg_driver.IntegrityError
except ImportError as _psycopg_import_error:
  DB_DRIVER_ERROR = str(_psycopg_import_error)
  try:
    import pg8000.dbapi as _pg_driver
    DB_DRIVER = "pg8000"
    DB_Error = _pg_driver.Error
    DB_IntegrityError = _pg_driver.IntegrityError
  except ImportError:
    _pg_driver = None
    class DB_Error(Exception):
      pass
    class DB_IntegrityError(DB_Error):
      pass
try:
  import win32print
  WIN32PRINT_AVAILABLE = True
except ImportError:
  WIN32PRINT_AVAILABLE = False
try:
  import serial
  SERIAL_AVAILABLE = True
except ImportError:
  SERIAL_AVAILABLE = False
# ---------------------------------------------------------------------------
# DATABASE CONNECTION & FAST CONNECTION POOL (Supabase / PostgreSQL)
# ---------------------------------------------------------------------------
_DEFAULT_DATABASE_URL = (
    "postgresql://postgres:Deepak%40197803@db.slbogpfmwwomfiazmkkt.supabase.co:5432/postgres"
)
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip() or _DEFAULT_DATABASE_URL
RESET_DB_ON_START = False
class DatabaseUnavailableError(Exception):
  """Raised when no configured database URL could be reached."""
DB_ERRORS = (DatabaseUnavailableError, DB_Error)
_DB_STATE = {"preferred": None}
_DB_READY = {"ok": False}
_DB_INIT_LOCK = threading.Lock()
_CONN_POOL = queue.LifoQueue(maxsize=6)
def _candidate_folders():
  folders = []
  try:
    folders.append(os.path.dirname(os.path.abspath(__file__)))
  except Exception:
    pass
  folders.append(os.getcwd())
  return folders
BASE_DIR = _candidate_folders()[0]
def _clean_url(value):
  return (value or "").strip().strip('"').strip("'").strip()
def _read_local_database_urls():
  urls = []
  for folder in _candidate_folders():
    for fname in (".env", "database_url.txt"):
      path = os.path.join(folder, fname)
      try:
        if not os.path.isfile(path):
          continue
        with open(path, "r", encoding="utf-8") as fh:
          for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
              continue
            if "=" in line:
              key, val = line.split("=", 1)
              if key.strip().upper() in (
                  "DATABASE_URL",
                  "DATABASE_URL_FALLBACK",
                  "SUPABASE_DB_URL",
              ):
                line = val
            line = _clean_url(line)
            if line.lower().startswith(("postgres://", "postgresql://")):
              urls.append(line)
      except Exception:
        continue
  return urls
def get_database_urls():
  candidates = [_DB_STATE.get("preferred")]
  candidates.append(os.environ.get("DATABASE_URL"))
  candidates.append(os.environ.get("DATABASE_URL_FALLBACK"))
  candidates.append(os.environ.get("SUPABASE_DB_URL"))
  candidates.extend(_read_local_database_urls())
  candidates.append(_DEFAULT_DATABASE_URL)
  urls = []
  for c in candidates:
    c = _clean_url(c)
    if c and c not in urls:
      urls.append(c)
  return urls
def describe_db_failure(exc):
  text = str(exc or "").strip()
  low = text.lower()
  if not text:
    return "Could not connect to the database."
  if any(
      k in low
      for k in (
          "could not translate host name",
          "name or service not known",
          "getaddrinfo",
          "temporary failure in name resolution",
          "nodename nor servname",
          "name resolution",
      )
  ):
    return (
        "Can't reach the database server (DNS lookup failed). Check your"
        " internet connection and that the Supabase project is active, or set"
        " DATABASE_URL to your Supabase pooler connection string."
    )
  if "timeout" in low or "timed out" in low:
    return (
        "Database connection timed out. Check your internet connection or"
        " firewall and try again."
    )
  if "password authentication failed" in low or "authentication failed" in low:
    return "Database login was rejected. Check the credentials in DATABASE_URL."
  if "connection refused" in low:
    return (
        "The database server refused the connection. It may be paused or the"
        " port in DATABASE_URL is wrong."
    )
  if "invalid dsn" in low or "invalid connection option" in low:
    return "DATABASE_URL is not a valid PostgreSQL connection string."
  first = text.splitlines()[0][:160]
  return f"Could not connect to the database: {first}"
def friendly_db_error(exc):
  if isinstance(exc, DatabaseUnavailableError):
    return str(exc)
  text = str(exc).strip()
  first = text.splitlines()[0][:180] if text else exc.__class__.__name__
  return f"Database error: {first}"
def _connect_with_driver(url):
  if DB_DRIVER == "psycopg2":
    return _pg_driver.connect(url, connect_timeout=4)
  if DB_DRIVER == "pg8000":
    parts = urlparse(url)
    query = parse_qs(parts.query)
    ssl_context = None
    if (query.get("sslmode") or [""])[0] != "disable":
      ssl_context = ssl.create_default_context()
      ssl_context.check_hostname = False
      ssl_context.verify_mode = ssl.CERT_NONE
    return _pg_driver.connect(
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
        host=parts.hostname or "localhost",
        port=parts.port or 5432,
        database=(parts.path or "").lstrip("/") or "postgres",
        timeout=4,
        ssl_context=ssl_context,
    )
  raise DatabaseUnavailableError(
      "No PostgreSQL driver could be loaded. Run:  python -m pip install"
      " pg8000   (psycopg2 error: "
      + (DB_DRIVER_ERROR or "not installed")
      + ")"
  )
def _is_conn_alive(conn):
  try:
    if getattr(conn, "closed", 0):
      return False
    cur = conn.cursor()
    cur.execute("SELECT 1")
    cur.fetchone()
    cur.close()
    return True
  except Exception:
    try:
      conn.close()
    except Exception:
      pass
    return False
class _PooledConnection:
  """Wraps a DB connection so .close() returns it to the pool instead of closing TCP/SSL."""
  def __init__(self, raw_conn):
    self._raw = raw_conn
  def cursor(self, *args, **kwargs):
    return self._raw.cursor(*args, **kwargs)
  def commit(self):
    return self._raw.commit()
  def rollback(self):
    return self._raw.rollback()
  def close(self):
    if self._raw is None:
      return
    raw = self._raw
    self._raw = None
    try:
      if getattr(raw, "closed", 0):
        return
      raw.rollback()
      _CONN_POOL.put_nowait(raw)
    except Exception:
      try:
        raw.close()
      except Exception:
        pass
def get_db_connection():
  while True:
    try:
      raw = _CONN_POOL.get_nowait()
    except queue.Empty:
      break
    if _is_conn_alive(raw):
      return _PooledConnection(raw)
  last_exc = None
  for url in get_database_urls():
    try:
      raw = _connect_with_driver(url)
      _DB_STATE["preferred"] = url
      return _PooledConnection(raw)
    except (DB_Error, OSError, UnicodeError, ValueError) as exc:
      last_exc = exc
      if _DB_STATE.get("preferred") == url:
        _DB_STATE["preferred"] = None
      continue
  raise DatabaseUnavailableError(describe_db_failure(last_exc))
# ---------------------------------------------------------------------------
# BUSINESS LOGIC
# ---------------------------------------------------------------------------
def resolve_logo_file():
  exact_names = [
      "logo.png",
      "logo.jpg",
      "logo.jpeg",
      "logo.webp",
      "Gemini_Generated_Image_5squ7g5squ7g5squ (1).jpg",
      "Gemini_Generated_Image_5squ7g5squ7g5squ.jpg",
  ]
  valid_exts = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
  for folder in _candidate_folders():
    if not folder or not os.path.isdir(folder):
      continue
    for name in exact_names:
      p = os.path.join(folder, name)
      if os.path.isfile(p):
        return p
    try:
      for fname in sorted(os.listdir(folder)):
        lower_f = fname.lower()
        if lower_f.endswith(valid_exts) and (
            lower_f.startswith("logo")
            or lower_f.startswith("gemini_generated_image")
            or "snapbill" in lower_f
        ):
          return os.path.join(folder, fname)
    except Exception:
      pass
  return None
def resolve_mascot_file():
  exact_names = [
      "mascot.png",
      "mascot.jpg",
      "mascot.jpeg",
      "mascot.webp",
      "mascot.svg",
      "loading_mascot.png",
      "loading_mascot.jpg",
      "loading_mascot.webp",
      "bird_mascot.png",
      "bird_mascot.jpg",
  ]
  valid_exts = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".svg")
  for folder in _candidate_folders():
    if not folder or not os.path.isdir(folder):
      continue
    for name in exact_names:
      p = os.path.join(folder, name)
      if os.path.isfile(p):
        return p
    try:
      for fname in sorted(os.listdir(folder)):
        lower_f = fname.lower()
        if lower_f.endswith(valid_exts) and (
            "mascot" in lower_f or "loading" in lower_f
        ):
          return os.path.join(folder, fname)
    except Exception:
      pass
  return None
def reset_database():
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute("""
            DROP TABLE IF EXISTS remember_tokens CASCADE;
            DROP TABLE IF EXISTS bills CASCADE;
            DROP TABLE IF EXISTS printer_settings CASCADE;
            DROP TABLE IF EXISTS session CASCADE;
            DROP TABLE IF EXISTS cashier_info CASCADE;
            DROP TABLE IF EXISTS store_info CASCADE;
            DROP TABLE IF EXISTS pending_keys CASCADE;
            DROP TABLE IF EXISTS admin_settings CASCADE;
            DROP TABLE IF EXISTS users CASCADE;
        """)
    conn.commit()
    cursor.close()
  finally:
    conn.close()
def init_db():
  if RESET_DB_ON_START:
    reset_database()
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                created_at TEXT DEFAULT '',
                expires_at TEXT DEFAULT ''
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS pending_keys (
                id SERIAL PRIMARY KEY,
                target_username TEXT NOT NULL,
                key_code TEXT UNIQUE NOT NULL,
                days INTEGER NOT NULL,
                issued_by TEXT DEFAULT 'admin',
                status TEXT DEFAULT 'pending',
                created_at TEXT DEFAULT '',
                redeemed_at TEXT DEFAULT ''
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS admin_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                sub_qr_path TEXT DEFAULT '',
                whatsapp_no TEXT DEFAULT '',
                phone_no TEXT DEFAULT '',
                price_30 TEXT DEFAULT '$10',
                price_90 TEXT DEFAULT '$25',
                price_365 TEXT DEFAULT '$80'
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS store_info (
                user_id INTEGER PRIMARY KEY,
                store_name TEXT,
                store_address TEXT,
                vat_no TEXT,
                store_pan TEXT,
                store_qr_info TEXT,
                terminal_id TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS cashier_info (
                user_id INTEGER PRIMARY KEY,
                cashier_name TEXT,
                discount_pct REAL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS session (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                logged_in_user_id INTEGER,
                display_mode TEXT,
                FOREIGN KEY(logged_in_user_id) REFERENCES users(id)
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS printer_settings (
                user_id INTEGER PRIMARY KEY,
                print_mode TEXT,
                printer_target TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS bills (
                id SERIAL PRIMARY KEY,
                user_id INTEGER,
                bill_no TEXT,
                date_time TEXT,
                bill_to TEXT,
                net_amount REAL,
                receipt_text TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )""")
    cursor.execute("""
            CREATE TABLE IF NOT EXISTS remember_tokens (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT DEFAULT '',
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )""")
    cursor.execute("""
            INSERT INTO admin_settings (id, sub_qr_path, whatsapp_no, phone_no, price_30, price_90, price_365)
            VALUES (1, '', '', '', '$10', '$25', '$80')
            ON CONFLICT (id) DO NOTHING
        """)
    cursor.execute(
        """
            INSERT INTO users (username, password, created_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (username) DO NOTHING
            RETURNING id
        """,
        ("admin", "admin123", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    admin_row = cursor.fetchone()
    if admin_row:
      admin_id = admin_row[0]
      cursor.execute(
          "INSERT INTO store_info VALUES (%s, %s, %s, %s, %s, %s, %s) ON"
          " CONFLICT (user_id) DO NOTHING",
          (admin_id, "", "", "", "", "", ""),
      )
      cursor.execute(
          "INSERT INTO cashier_info VALUES (%s, %s, %s) ON CONFLICT (user_id)"
          " DO NOTHING",
          (admin_id, "", 0.0),
      )
      cursor.execute(
          "INSERT INTO printer_settings VALUES (%s, %s, %s) ON CONFLICT"
          " (user_id) DO NOTHING",
          (admin_id, "Windows / USB", ""),
      )
    conn.commit()
    cursor.close()
  finally:
    conn.close()
def ensure_db_ready(verify_ping=False):
  if not _DB_READY["ok"]:
    with _DB_INIT_LOCK:
      if not _DB_READY["ok"]:
        init_db()
        _DB_READY["ok"] = True
        return
  if verify_ping:
    conn = get_db_connection()
    try:
      cur = conn.cursor()
      cur.execute("SELECT 1")
      cur.fetchone()
      cur.close()
    finally:
      conn.close()
# ----- persistent login tokens (survives browser close & Render restarts) ---
def db_create_remember_token(user_id):
  ensure_db_ready()
  token = secrets.token_urlsafe(32)
  now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO remember_tokens (token, user_id, created_at) VALUES (%s,"
        " %s, %s)",
        (token, user_id, now_str),
    )
    conn.commit()
    cursor.close()
    return token
  finally:
    conn.close()
def db_lookup_remember_token(token):
  if not token:
    return None
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT u.id, u.username FROM remember_tokens t "
        "JOIN users u ON u.id = t.user_id WHERE t.token = %s",
        (token,),
    )
    row = cursor.fetchone()
    cursor.close()
    _DB_READY["ok"] = True
    return row
  finally:
    conn.close()
def db_delete_remember_token(token):
  if not token:
    return
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute("DELETE FROM remember_tokens WHERE token = %s", (token,))
    conn.commit()
    cursor.close()
  finally:
    conn.close()
# ----- small DB helpers used by the web screens ----------------------------
def db_fetch_user(username):
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, password, username FROM users WHERE LOWER(username) ="
        " LOWER(%s)",
        (username,),
    )
    row = cursor.fetchone()
    cursor.close()
    return row
  finally:
    conn.close()
def db_create_account(username, password):
  now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    try:
      cursor.execute(
          "INSERT INTO users (username, password, created_at) VALUES (%s, %s,"
          " %s) RETURNING id",
          (username, password, now_str),
      )
      user_id = cursor.fetchone()[0]
      cursor.execute(
          "INSERT INTO store_info VALUES (%s, %s, %s, %s, %s, %s, %s)",
          (user_id, "", "", "", "", "", ""),
      )
      cursor.execute(
          "INSERT INTO cashier_info VALUES (%s, %s, %s)", (user_id, "", 0.0)
      )
      cursor.execute(
          "INSERT INTO printer_settings VALUES (%s, %s, %s)",
          (user_id, "Windows / USB", ""),
      )
      conn.commit()
      cursor.close()
      return "ok"
    except DB_Error as exc:
      try:
        conn.rollback()
      except Exception:
        pass
      low = str(exc).lower()
      if (
          isinstance(exc, DB_IntegrityError)
          or "23505" in low
          or "duplicate key" in low
          or "unique" in low
      ):
        return "exists"
      raise
  finally:
    conn.close()
def default_config():
  return {
      "store_name": "",
      "store_address": "",
      "vat_no": "",
      "store_pan": "",
      "store_qr_info": "",
      "terminal": "",
      "cashier": "",
      "discount_pct": 0.0,
      "print_mode": "Windows / USB",
      "printer_target": "",
  }
def db_load_config(user_id):
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT
            s.store_name, s.store_address, s.vat_no, s.store_pan,
            s.store_qr_info, s.terminal_id,
            c.cashier_name, c.discount_pct,
            p.print_mode, p.printer_target,
            u.username
        FROM users u
        LEFT JOIN store_info s ON s.user_id = u.id
        LEFT JOIN cashier_info c ON c.user_id = u.id
        LEFT JOIN printer_settings p ON p.user_id = u.id
        WHERE u.id = %s
        """,
        (user_id,),
    )
    row = cursor.fetchone()
    if row and row[8] is None:
      cursor.execute(
          "INSERT INTO printer_settings VALUES (%s, %s, %s) ON CONFLICT"
          " (user_id) DO NOTHING",
          (user_id, "Windows / USB", ""),
      )
      conn.commit()
    cursor.close()
    _DB_READY["ok"] = True
  finally:
    conn.close()
  if not row:
    return default_config()
  return {
      "store_name": row[0] or "",
      "store_address": row[1] or "",
      "vat_no": row[2] or "",
      "store_pan": row[3] or "",
      "store_qr_info": row[4] or "",
      "terminal": row[5] or "",
      "cashier": row[6] or "",
      "discount_pct": row[7] if row[7] is not None else 0.0,
      "print_mode": row[8] or "Windows / USB",
      "printer_target": row[9] or "",
      "_username": row[10] or "",
  }
def db_exec(sql, params):
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute(sql, params)
    conn.commit()
    cursor.close()
  finally:
    conn.close()
def db_insert_bill(user_id, bill_no, date_time_str, bill_to, net, receipt):
  db_exec(
      "INSERT INTO bills (user_id, bill_no, date_time, bill_to, net_amount,"
      " receipt_text) VALUES (%s, %s, %s, %s, %s, %s)",
      (user_id, bill_no, date_time_str, bill_to, net, receipt),
  )
def db_history(user_id):
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT bill_no, date_time, bill_to, net_amount, receipt_text FROM"
        " bills WHERE user_id = %s ORDER BY id DESC",
        (user_id,),
    )
    rows = cursor.fetchall()
    cursor.close()
    return rows
  finally:
    conn.close()
def db_user_sales_overview(user_id):
  today_prefix = datetime.now().strftime("%Y-%m-%d") + "%"
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT "
        "COUNT(CASE WHEN date_time LIKE %s THEN 1 END), "
        "COALESCE(SUM(CASE WHEN date_time LIKE %s THEN net_amount END), 0), "
        "COUNT(*), "
        "COALESCE(SUM(net_amount), 0), "
        "MAX(date_time) "
        "FROM bills WHERE user_id = %s",
        (today_prefix, today_prefix, user_id),
    )
    summary = cursor.fetchone()
    cursor.execute(
        "SELECT bill_no, date_time, bill_to, net_amount, receipt_text "
        "FROM bills WHERE user_id = %s AND date_time LIKE %s ORDER BY id DESC",
        (user_id, today_prefix),
    )
    today_bills = cursor.fetchall()
    cursor.close()
    return summary, today_bills
  finally:
    conn.close()
def db_change_password(user_id, current, new):
  conn = get_db_connection()
  try:
    cursor = conn.cursor()
    cursor.execute("SELECT password FROM users WHERE id = %s", (user_id,))
    row = cursor.fetchone()
    if row and row[0] == current:
      cursor.execute(
          "UPDATE users SET password = %s WHERE id = %s", (new, user_id)
      )
      conn.commit()
      cursor.close()
      return True
    cursor.close()
    return False
  finally:
    conn.close()
# ----- printing --------------------------------------------------------------
def print_receipt_server(config, receipt_text, bill_no):
  mode = config.get("print_mode", "Windows / USB")
  target = (config.get("printer_target", "") or "").strip()
  warnings = []
  formatted_text = receipt_text + "\n\n\n\x1b\x69"
  if mode == "Network / Wi-Fi (IP:Port)" and target:
    try:
      if ":" in target:
        ip, port_str = target.split(":")
        port = int(port_str)
      else:
        ip, port = target, 9100
      s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
      s.settimeout(3.0)
      s.connect((ip, port))
      s.sendall(formatted_text.encode("utf-8"))
      s.close()
      return True, warnings
    except Exception as e:
      warnings.append(f"Could not connect to Wi-Fi printer at {target}: {e}")
  elif mode == "Bluetooth (COM Port)" and target:
    if SERIAL_AVAILABLE:
      try:
        ser = serial.Serial(target, baudrate=9600, timeout=2.0)
        ser.write(formatted_text.encode("utf-8"))
        ser.close()
        return True, warnings
      except Exception as e:
        warnings.append(f"Could not connect to Bluetooth port {target}: {e}")
    else:
      warnings.append("pyserial is not installed.")
  if WIN32PRINT_AVAILABLE and target:
    try:
      hPrinter = win32print.OpenPrinter(target)
      try:
        win32print.StartDocPrinter(
            hPrinter, 1, (f"Tax Invoice {bill_no}", None, "RAW")
        )
        win32print.StartPagePrinter(hPrinter)
        win32print.WritePrinter(hPrinter, formatted_text.encode("utf-8"))
        win32print.EndPagePrinter(hPrinter)
        win32print.EndDocPrinter(hPrinter)
      finally:
        win32print.ClosePrinter(hPrinter)
      return True, warnings
    except Exception:
      pass
  try:
    os.makedirs(os.path.join(BASE_DIR, "bills"), exist_ok=True)
    with open(
        os.path.join(BASE_DIR, "bills", f"{bill_no}.txt"), "w", encoding="utf-8"
    ) as f:
      f.write(receipt_text)
  except Exception:
    pass
  return False, warnings
_PRINT_JS = """
(() => {
  const doc = __DOC__;
  const f = document.createElement('iframe');
  f.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0';
  document.body.appendChild(f);
  const d = f.contentWindow.document;
  d.open(); d.write(doc); d.close();
  setTimeout(() => {
    f.contentWindow.focus(); f.contentWindow.print();
    setTimeout(() => f.remove(), 3000);
  }, 300);
})();
"""
def browser_print(receipt_text, title="Tax Invoice"):
  safe = html.escape(receipt_text)
  doc = (
      f"<html><head><title>{html.escape(title)}</title><style>@page{{margin:4mm}}"
      "body{margin:0}pre{font-family:'Courier New',monospace;font-size:12px;"
      f"line-height:1.25;margin:0}}</style></head><body><pre>{safe}</pre></body></html>"
  )
  ui.run_javascript(_PRINT_JS.replace("__DOC__", json.dumps(doc)))
def file_data_url(path):
  try:
    if not path or not os.path.isfile(path):
      return None
    mime = mimetypes.guess_type(path)[0] or "image/png"
    with open(path, "rb") as fh:
      return f"data:{mime};base64," + base64.b64encode(fh.read()).decode()
  except Exception:
    return None
# ---------------------------------------------------------------------------
# STATIC ASSETS & MASCOT
# ---------------------------------------------------------------------------
def build_clean_logo(src, prefix="logo_clean"):
  if not src or src.lower().endswith(".svg"):
    return src
  try:
    from PIL import Image, ImageDraw, ImageFilter
  except ImportError:
    return src
  try:
    cache_dir = os.path.dirname(_storage_dir())
    out = os.path.join(
        cache_dir, f"{prefix}_{int(os.path.getmtime(src))}.png"
    )
    if os.path.isfile(out):
      return out
    im = Image.open(src).convert("RGBA")
    im.thumbnail((420, 420))
    w, h = im.size
    corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    has_alpha = all(im.getpixel(c)[3] < 10 for c in corners)
    if not has_alpha:
      rgb = im.convert("RGB")
      mark = (255, 0, 255)
      for pt in corners:
        px = rgb.getpixel(pt)
        if px != mark and min(px) > 190:
          ImageDraw.floodfill(rgb, pt, mark, thresh=48)
      mask = Image.new("L", (w, h), 255)
      raw = rgb.tobytes()
      mask.putdata([
          0 if raw[k : k + 3] == b"\xff\x00\xff" else 255
          for k in range(0, len(raw), 3)
      ])
      mask = mask.filter(ImageFilter.MinFilter(3)).filter(
          ImageFilter.GaussianBlur(0.8)
      )
      im.putalpha(mask)
    bbox = im.getchannel("A").point(lambda v: 255 if v > 20 else 0).getbbox()
    if bbox:
      pad = 2
      im = im.crop((
          max(0, bbox[0] - pad),
          max(0, bbox[1] - pad),
          min(w, bbox[2] + pad),
          min(h, bbox[3] + pad),
      ))
    im.save(out, optimize=True)
    return out
  except Exception as exc:
    print(f"[LOGO CLEAN ERROR] {exc}")
    return src
LOGO_SRC = resolve_logo_file()
LOGO_PATH = build_clean_logo(LOGO_SRC, "logo_clean")
LOGO_URL = (
    f"/_snap/logo?v={int(os.path.getmtime(LOGO_PATH))}" if LOGO_PATH else ""
)
MASCOT_SRC = resolve_mascot_file()
MASCOT_PATH = (
    build_clean_logo(MASCOT_SRC, "mascot_clean") if MASCOT_SRC else None
)
MASCOT_URL = (
    f"/_snap/mascot?v={int(os.path.getmtime(MASCOT_PATH))}"
    if MASCOT_PATH
    else ""
)
if LOGO_PATH:
  app.add_static_file(local_file=LOGO_PATH, url_path="/_snap/logo")
if MASCOT_PATH:
  app.add_static_file(local_file=MASCOT_PATH, url_path="/_snap/mascot")
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
# ---------------------------------------------------------------------------
# DEVICE DETECTION (phone vs desktop)
# ---------------------------------------------------------------------------
DEVICE_HEAD = """
<meta name="theme-color" content="#2c4663">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<script>
(function () {
  var root = document.documentElement;
  function detect() {
    var ua = navigator.userAgent || '';
    var uaMobile = /Android|iPhone|iPod|Mobile|Opera Mini|IEMobile|BlackBerry|Windows Phone/i.test(ua) ||
      (navigator.userAgentData && navigator.userAgentData.mobile === true);
    var coarse = !!(window.matchMedia && window.matchMedia('(pointer:coarse)').matches);
    var shortSide = Math.min(screen.width || 9999, screen.height || 9999);
    var narrow = window.innerWidth < 800;
    var phoneLandscape = (uaMobile || coarse) && shortSide < 600;
    var mobile = narrow || phoneLandscape;
    root.classList.toggle('m', mobile);
    root.classList.toggle('d', !mobile);
    root.setAttribute('data-device', mobile ? 'mobile' : 'desktop');
  }
  function fixViewport() {
    var c = 'width=device-width, initial-scale=1, viewport-fit=cover';
    var m = document.querySelector('meta[name=viewport]');
    if (m) { m.setAttribute('content', c); }
    else { m = document.createElement('meta'); m.name = 'viewport'; m.content = c; document.head.appendChild(m); }
  }
  detect();
  fixViewport();
  document.addEventListener('DOMContentLoaded', fixViewport);
  var t;
  function again() { clearTimeout(t); t = setTimeout(detect, 120); }
  window.addEventListener('resize', again);
  window.addEventListener('orientationchange', again);
})();
</script>
"""
_MOBILE_UA = re.compile(
    r"Android|iPhone|iPod|Mobile|Opera Mini|IEMobile|BlackBerry|Windows Phone",
    re.I,
)
def request_is_mobile():
  try:
    ua = ui.context.client.request.headers.get("user-agent", "")
    return bool(_MOBILE_UA.search(ua or ""))
  except Exception:
    return False
# ---------------------------------------------------------------------------
# CSS
# ---------------------------------------------------------------------------
CSS = r"""
:root{--primary:#3b5978;--primary-h:#4c6f94;--accent:#f5a524;--accent-h:#ffbd4a;--accent-d:#b45309;
--accent-soft:#fff6e0;--ink:#1e293b;--muted:#64748b;--border:#cbd5e1;--hair:#d9e2ec;--tint:#f4f8fc;
--bg:#eef2f6;--dock:#2c4663;--dock-pill:#466587;--rail:#1c3048;--nav-idle:#2a4562;--nav-text:#d3e0ec;
--sky-soft:#dce8f2;--label:#475569;--danger-bg:#fee2e2;--danger-h:#fecaca;--danger-t:#991b1b;
--paper:#fffef9;--frost:#edf4fb;--pill-l:#e2e8f0;--success:#0f766e}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--ink);
font-family:'Segoe UI',system-ui,-apple-system,Roboto,'Helvetica Neue',sans-serif}
.nicegui-content{padding:0!important;gap:0!important;display:block!important;width:100%}
@media (prefers-reduced-motion:reduce){*{animation-duration:.01ms!important;animation-iteration-count:1!important}}
/* ---- buttons ---- */
.pill.q-btn{border-radius:999px;font-weight:700;font-size:12px;padding:0 16px;min-height:34px;
transition:transform .12s,background .18s,box-shadow .18s}
.pill.q-btn:active{transform:scale(.97)}
.pill-primary.q-btn{background:var(--primary)!important;color:#fff!important;border:1px solid #93c5fd}
.pill-primary.q-btn:hover{background:var(--primary-h)!important}
.pill-accent.q-btn{background:var(--accent)!important;color:var(--ink)!important;border:1px solid var(--accent)}
.pill-accent.q-btn:hover{background:var(--accent-h)!important}
.pill-frost.q-btn{background:var(--frost)!important;color:var(--ink)!important;border:1px solid var(--border)}
.pill-frost.q-btn:hover{background:#fff!important}
.pill-light.q-btn{background:var(--pill-l)!important;color:var(--ink)!important;border:1px solid var(--border)}
.pill-danger.q-btn{background:var(--danger-bg)!important;color:var(--danger-t)!important;border:1px solid #fff}
.pill-danger.q-btn:hover{background:var(--danger-h)!important}
.pill-block.q-btn{width:100%}
/* ---- inputs ---- */
.snap-input{width:100%}
.snap-input .q-field__control{background:#f8fafc;border-radius:8px}
.snap-input.q-field--outlined .q-field__control:before{border:1px solid var(--border)}
.snap-input.q-field--outlined .q-field__control:hover:before{border-color:var(--primary-h)}
.snap-input.q-field--outlined.q-field--focused .q-field__control:after{border:1px solid var(--primary-h);border-width:1px}
.snap-input input,.snap-input .q-field__native{font-size:14px;color:var(--ink)}
.mono input{font-family:'Courier New',monospace;font-weight:700}
.key-box .q-field__control{background:var(--accent-soft)!important}
.key-box input{color:var(--accent-d)!important;text-align:center}
.flabel{font-size:11px;font-weight:700;color:var(--label);letter-spacing:.3px;margin:8px 0 3px}
/* ---- cards / tables ---- */
.card{background:#fff;border:1px solid var(--hair);padding:12px}
.card-tint{background:var(--tint)}
.sec-title{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.sec-bar{width:4px;height:16px;background:var(--accent)}
.accent-line{width:44px;height:3px;background:var(--accent);margin:4px 0}
.snap-table.q-table__container{box-shadow:none;border-radius:0;background:#fff;width:100%}
.snap-table thead tr th{background:var(--dock);color:#fff;font-weight:700;font-size:12px}
.snap-table tbody tr:nth-child(odd){background:#f4f8fc}
.snap-table tbody td{font-size:13px}
.snap-table tbody tr.selected{background:var(--primary)!important;color:#fff}
.paper{background:var(--paper);border:1px solid var(--border);padding:10px 12px;white-space:pre;overflow:auto;
font-family:'Courier New',monospace;font-size:12px;line-height:1.3;min-height:160px}
/* ---- sales overview metrics ---- */
.ov-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:10px;margin-bottom:12px}
.ov-card{background:#fff;border:1px solid var(--hair);padding:14px 16px;position:relative}
.ov-card.featured{background:var(--accent-soft);border-color:var(--accent)}
.ov-kicker{font-size:11px;font-weight:700;color:var(--label);letter-spacing:.4px;text-transform:uppercase}
.ov-val{font-size:24px;font-weight:800;color:var(--ink);margin-top:4px;line-height:1.15}
.ov-card.featured .ov-val{color:var(--accent-d)}
.ov-sub{font-size:11.5px;color:var(--muted);margin-top:4px}
/* ---- duolingo-style animated login & workspace loading screen ---- */
.duo-loader{position:fixed;inset:0;z-index:9999;display:flex;flex-direction:column;
background:linear-gradient(180deg,#f8fbff 0%,#ffffff 68%,#f1f5f9 100%);
animation:duoFadeIn .2s ease both;transition:opacity .25s ease}
@keyframes duoFadeIn{from{opacity:0}to{opacity:1}}
.duo-center{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;
padding:24px 28px;text-align:center;max-width:460px;margin:0 auto}
.duo-stage{position:relative;width:190px;height:185px;display:flex;align-items:center;justify-content:center}
.duo-mascot-wrap{position:relative;z-index:2;display:flex;align-items:center;justify-content:center;
will-change:transform;animation:duoHop 1.55s cubic-bezier(.34,1.56,.64,1) infinite}
@keyframes duoHop{
  0%,100%{transform:translate3d(0,4px,0) rotate(-2deg) scale(1,1)}
  35%{transform:translate3d(0,-16px,0) rotate(3deg) scale(.98,1.03)}
  70%{transform:translate3d(0,2px,0) rotate(-1deg) scale(1.03,.97)}
}
.duo-shadow{position:absolute;bottom:8px;width:96px;height:14px;border-radius:50%;
background:rgba(30,41,59,.14);will-change:transform,opacity;
animation:duoShadow 1.55s ease-in-out infinite}
@keyframes duoShadow{
  0%,100%{transform:scale(1);opacity:.55}
  35%{transform:scale(.68);opacity:.25}
  70%{transform:scale(1.06);opacity:.65}
}
.duo-note{position:absolute;top:14px;right:12px;font-size:22px;font-weight:800;color:#60a5fa;
animation:duoNote 2.1s ease-in-out infinite}
@keyframes duoNote{
  0%{opacity:0;transform:translate3d(0,6px,0) rotate(-10deg)}
  30%{opacity:1}
  100%{opacity:0;transform:translate3d(16px,-22px,0) rotate(14deg)}
}
.duo-sparkle{position:absolute;top:24px;left:18px;font-size:16px;color:#f59e0b;
animation:duoSpark 1.8s ease-in-out infinite}
@keyframes duoSpark{
  0%,100%{opacity:.25;transform:scale(.85) rotate(0deg)}
  50%{opacity:1;transform:scale(1.2) rotate(20deg)}
}
.duo-title{font-size:20px;font-weight:800;letter-spacing:1.2px;color:#334155;margin-top:10px}
.duo-tip-box{margin-top:16px;min-height:76px;display:flex;align-items:center;justify-content:center;
animation:duoTipIn .35s ease both}
@keyframes duoTipIn{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.duo-tip{font-size:18px;font-weight:600;line-height:1.45;color:#475569;margin:0}
.duo-tip b{color:#1e293b;font-weight:700}
.duo-banner{background:var(--rail);color:#fff;padding:15px 20px;text-align:center;
font-size:16px;font-weight:700;letter-spacing:.2px;
padding-bottom:calc(15px + env(safe-area-inset-bottom))}
/* ---- app shell ---- */
.sb-app{display:flex;min-height:100vh;width:100%}
.sb-rail{display:none;flex-direction:column;gap:6px;width:84px;flex:0 0 84px;background:var(--rail);padding:14px 9px;
position:sticky;top:0;height:100vh;align-items:stretch;overflow:auto}
.sb-logo-chip{background:var(--frost);padding:4px;display:flex;justify-content:center;margin-bottom:6px}
.sb-rail-line{height:2px;background:var(--accent);margin:2px 0 6px}
.sb-shell{flex:1;min-width:0;display:flex;flex-direction:column;min-height:100vh}
.sb-top{display:flex;align-items:center;gap:10px;background:var(--sky-soft);padding:10px 16px;flex-wrap:wrap}
.sb-title{font-size:17px;font-weight:700}
.sb-chip{font-size:11px;font-weight:700;padding:4px 10px;border-radius:6px}
.sb-spacer{flex:1}
.sb-clock{display:none;font-size:12px;color:var(--label);margin-right:8px}
.sb-accent-holder{height:3px;background:var(--hair)}
.accent-grow{height:3px;background:var(--accent);width:140px;animation:grow .35s cubic-bezier(.2,.8,.2,1) both}
@keyframes grow{from{width:0}to{width:140px}}
.sb-panel{flex:1;padding:8px 16px 16px;position:relative}
.sb-panel.is-home{padding:0}
.sb-dock{position:sticky;bottom:0;display:flex;gap:6px;background:var(--dock);padding:6px 8px;z-index:20}
.sb-dock>*{flex:1}
.panel-in{animation:panelIn .28s ease both}
@keyframes panelIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
@media(min-width:800px){.sb-rail{display:flex}.sb-dock{display:none}.sb-clock{display:block}}
.nav-btn.q-btn{width:100%;border-radius:999px;background:var(--nav-idle)!important;color:var(--nav-text)!important;
font-weight:700;font-size:11px;min-height:32px;padding:0 6px}
.nav-btn.q-btn:hover{background:var(--primary-h)!important}
.nav-btn.nav-admin.q-btn{background:var(--primary)!important;color:#fff!important}
.sb-dock .nav-btn.q-btn{background:var(--dock-pill)!important;color:#fff!important}
.nav-btn.nav-active.q-btn,.sb-dock .nav-btn.nav-active.q-btn{background:var(--accent)!important;color:var(--ink)!important}
.form-card{width:100%}
/* ---- billing ---- */
.bill-grid{display:grid;grid-template-columns:1fr;gap:12px;align-items:start}
@media(min-width:900px){.bill-grid{grid-template-columns:64% 1fr}.bill-preview{display:block!important}}
.bill-preview{display:none}
.col{display:flex;flex-direction:column;gap:8px}
.two-col{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.sum-row{background:var(--dock);padding:8px 12px;display:flex;gap:12px;align-items:baseline;flex-wrap:wrap;margin-top:8px}
.live-dot{width:10px;height:10px;border-radius:50%;background:#10b981;animation:pulse 1.4s ease-in-out infinite}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(16,185,129,.6)}50%{box-shadow:0 0 0 7px rgba(16,185,129,0)}}
.plan-row{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.plan-tile{padding:10px;background:var(--tint);border:1px solid var(--hair)}
.plan-tile.best{background:var(--accent-soft);border-color:var(--accent)}
.save-bar{display:flex;gap:10px;align-items:center}
.net-m{display:none}
/* ---- home (glass + matching login hero sky) ---- */
.glass{background:rgba(255,255,255,.52);backdrop-filter:blur(16px) saturate(1.25);
-webkit-backdrop-filter:blur(16px) saturate(1.25);border:1px solid rgba(255,255,255,.85);border-radius:22px;
box-shadow:0 8px 28px rgba(15,30,50,.16),inset 0 1px 0 rgba(255,255,255,.7)}
.home-wall{position:relative;min-height:calc(100vh - 66px);overflow:hidden;padding:20px;
background:linear-gradient(165deg,#2f4d69 0%,#4f7aa6 28%,#8fb4d6 60%,#dce8f2 100%)}
.home-sky-layer{position:absolute;inset:0;z-index:0;pointer-events:none;overflow:hidden}
.home-sky-layer .sun{position:absolute;top:-140px;right:-90px;width:480px;height:480px;border-radius:50%;
background:radial-gradient(circle,rgba(255,214,120,.9) 0%,rgba(255,190,90,.35) 38%,transparent 70%);
will-change:transform;animation:sunPulse 8s ease-in-out infinite}
.home-sky-layer .blob{position:absolute;border-radius:50%;filter:blur(56px);opacity:.48;
will-change:transform;animation:blobMove 18s ease-in-out infinite alternate}
.home-sky-layer .blob.b1{width:380px;height:380px;background:#7dd3fc;left:-90px;bottom:90px}
.home-sky-layer .blob.b2{width:320px;height:320px;background:#fbbf24;right:8%;bottom:-70px;animation-duration:23s}
.home-sky-layer .blob.b3{width:260px;height:260px;background:#a5b4fc;left:38%;top:34%;animation-duration:27s}
.home-sky-layer .cloud{position:absolute;left:-300px;height:54px;width:220px;background:#fff;border-radius:60px;opacity:.82;
will-change:transform;animation:drift linear infinite}
.home-sky-layer .cloud:before,.home-sky-layer .cloud:after{content:'';position:absolute;background:#fff;border-radius:50%}
.home-sky-layer .cloud:before{width:90px;height:90px;top:-40px;left:30px}
.home-sky-layer .cloud:after{width:110px;height:110px;top:-56px;left:92px}
.home-sky-layer .spark{position:absolute;width:4px;height:4px;border-radius:50%;background:#fff;
animation:twinkle 3.5s ease-in-out infinite}
.home-inner{position:relative;z-index:2;max-width:1180px;margin:0 auto;display:flex;flex-direction:column;gap:12px}
.home-banner{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;padding:18px 24px;border-radius:24px;flex-wrap:wrap}
.home-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
@media(min-width:900px){.home-grid{grid-template-columns:repeat(3,1fr)}}
@media(max-width:480px){.home-grid{grid-template-columns:1fr}}
.home-tile{min-height:140px;padding:14px 18px;cursor:pointer;display:flex;flex-direction:column;
transition:transform .2s,background .2s,border-color .2s;animation:tileIn .4s calc(var(--i)*45ms) backwards}
.home-tile:hover{transform:translateY(-4px);background:rgba(255,255,255,.72);border-color:#ffc45c}
.home-tile:hover .tile-open{background:var(--accent);border-color:var(--accent);color:var(--ink)}
@keyframes tileIn{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:none}}
.tile-open{margin-top:auto;align-self:flex-start;font-size:11px;font-weight:700;padding:5px 22px;border-radius:999px;
background:#f8fbff;border:1px solid #fff;color:var(--ink);transition:background .2s}
.tile-open.primary{background:var(--primary);border-color:#93c5fd;color:#fff}
/* ---- login ---- */
.lg-wrap{display:flex;min-height:100vh;background:var(--bg)}
.lg-left{flex:1 1 auto;display:flex;flex-direction:column;min-height:100vh;min-width:0}
@media(min-width:1024px){.lg-left{flex:0 0 min(500px,42vw)}}
.lg-sky{position:relative;height:210px;overflow:hidden;background:linear-gradient(180deg,#7ea3c7,#dce8f2);flex:0 0 auto}
.lg-brand{position:absolute;left:18px;top:14px;color:#fff;font-weight:700;font-size:13px;z-index:3}
.lg-herobox{position:absolute;left:50%;top:50%;transform:translate(-50%,-46%);background:rgba(197,215,232,.85);
padding:8px 22px;display:flex;flex-direction:column;align-items:center;z-index:3;animation:heroIn .7s cubic-bezier(.2,.8,.2,1) both;
backdrop-filter:blur(6px);text-align:center}
@keyframes heroIn{from{opacity:0;transform:translate(-50%,-30%)}to{opacity:1;transform:translate(-50%,-46%)}}
.lg-hero-title{font-size:20px;font-weight:800}
.lg-hero-sub{font-size:12px;color:#334155}
.lg-inner{width:100%;max-width:440px;margin:0 auto;padding:14px 22px 0;flex:1;display:flex;flex-direction:column;gap:12px}
.lg-card{background:#fff;border:1px solid var(--hair);box-shadow:0 10px 30px rgba(30,41,59,.08)}
.lg-card-bar{height:4px;background:var(--accent)}
.lg-card-body{padding:18px 20px}
.lg-btns{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:14px}
.lg-btns .q-btn{min-height:38px;font-size:13px}
.lg-status{font-size:12.5px;font-weight:700;margin-top:12px;min-height:18px}
.lg-tiles{display:grid;grid-template-columns:1fr 1fr;gap:10px}
@media(max-height:820px){.lg-tiles{display:none}}
.lg-foot{margin-top:auto;padding:18px 12px;text-align:center;font-size:12.5px;color:var(--muted)}
.lg-foot b{color:var(--ink)}
.lg-right{display:none}
@media(min-width:1024px){.lg-right{display:block;flex:1;min-width:0;padding:20px 20px 20px 0}}
.sk-cloud{position:absolute;height:26px;width:110px;background:#fff;border-radius:30px;opacity:.8;animation:skDrift linear infinite}
.sk-cloud:before,.sk-cloud:after{content:'';position:absolute;background:#fff;border-radius:50%}
.sk-cloud:before{width:44px;height:44px;top:-20px;left:16px}.sk-cloud:after{width:56px;height:56px;top:-28px;left:50px}
@keyframes skDrift{from{transform:translateX(-200px)}to{transform:translateX(640px)}}
/* ---- hero (right side of login) ---- */
.hero{position:relative;height:calc(100vh - 40px);min-height:600px;border-radius:28px;overflow:hidden;
background:linear-gradient(165deg,#2f4d69 0%,#4f7aa6 28%,#8fb4d6 60%,#dce8f2 100%);box-shadow:0 20px 60px rgba(30,60,95,.3)}
.hero .sun{position:absolute;top:-140px;right:-90px;width:480px;height:480px;border-radius:50%;
background:radial-gradient(circle,rgba(255,214,120,.9) 0%,rgba(255,190,90,.35) 38%,transparent 70%);animation:sunPulse 8s ease-in-out infinite}
@keyframes sunPulse{0%,100%{transform:scale(1);opacity:.9}50%{transform:scale(1.12);opacity:1}}
.hero .blob{position:absolute;border-radius:50%;filter:blur(60px);opacity:.5;animation:blobMove 18s ease-in-out infinite alternate}
.blob.b1{width:380px;height:380px;background:#7dd3fc;left:-90px;bottom:90px}
.blob.b2{width:320px;height:320px;background:#fbbf24;right:8%;bottom:-70px;animation-duration:23s}
.blob.b3{width:260px;height:260px;background:#a5b4fc;left:38%;top:34%;animation-duration:27s}
@keyframes blobMove{from{transform:translate(0,0) scale(1)}to{transform:translate(70px,-50px) scale(1.2)}}
.hero .cloud{position:absolute;left:-300px;height:54px;width:220px;background:#fff;border-radius:60px;opacity:.82;
filter:blur(1px);animation:drift linear infinite}
.hero .cloud:before,.hero .cloud:after{content:'';position:absolute;background:#fff;border-radius:50%}
.hero .cloud:before{width:90px;height:90px;top:-40px;left:30px}.hero .cloud:after{width:110px;height:110px;top:-56px;left:92px}
@keyframes drift{from{transform:translate3d(0,0,0)}to{transform:translate3d(calc(100vw + 700px),0,0)}}
.hero .spark{position:absolute;width:4px;height:4px;border-radius:50%;background:#fff;animation:twinkle 3.5s ease-in-out infinite}
@keyframes twinkle{0%,100%{opacity:.1;transform:scale(.6)}50%{opacity:1;transform:scale(1.5)}}
.hero .ring{position:absolute;border-radius:50%;border:1.5px dashed rgba(255,255,255,.55);animation:spin 40s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.hero-body{position:relative;z-index:5;height:100%;padding:42px 46px;display:flex;flex-direction:column;gap:20px;overflow:auto}
.hero-badge{align-self:flex-start;background:rgba(255,255,255,.22);border:1px solid rgba(255,255,255,.55);color:#fff;
padding:6px 14px;border-radius:999px;font-size:12px;font-weight:700;backdrop-filter:blur(8px)}
.hero-h1{font-size:clamp(30px,3.3vw,54px);line-height:1.08;font-weight:800;color:#fff;margin:0;text-shadow:0 2px 20px rgba(20,40,70,.35)}
.hero-h1 .shine{background:linear-gradient(90deg,#ffe6a8,#fff,#ffbd4a,#fff);background-size:300% 100%;
-webkit-background-clip:text;background-clip:text;color:transparent;text-shadow:none;animation:shine 7s linear infinite}
@keyframes shine{to{background-position:-300% 0}}
.hero-sub{color:#eaf2fb;font-size:15px;max-width:560px;line-height:1.5}
.hero-main{display:grid;grid-template-columns:1fr;gap:22px;align-content:start}
@media(min-width:1380px){.hero-main{grid-template-columns:1.15fr .85fr;align-items:center}}
.benefits{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px}
.b-card{display:flex;gap:12px;padding:14px 16px;border-radius:18px;
animation:fadeUp .8s var(--d) backwards,floaty 7s calc(var(--d) + .8s) ease-in-out infinite}
.b-ico{flex:0 0 42px;height:42px;border-radius:12px;display:flex;align-items:center;justify-content:center;color:#fff;
background:linear-gradient(135deg,#3b5978,#6f9ac4);box-shadow:0 6px 16px rgba(59,89,120,.4)}
.b-card.hot .b-ico{background:linear-gradient(135deg,#f5a524,#ffcf70);color:#1e293b}
.b-title{font-weight:700;font-size:14.5px;color:#0b1b2e}
.b-desc{font-size:12.5px;color:#334155;line-height:1.4;margin-top:2px}
@keyframes fadeUp{from{opacity:0;transform:translateY(24px)}to{opacity:1;transform:none}}
@keyframes floaty{0%,100%{transform:translateY(0)}50%{transform:translateY(-7px)}}
.rcpt-wrap{display:none;position:relative;justify-content:center;align-items:center;min-height:430px}
@media(min-width:1380px){.rcpt-wrap{display:flex}}
.rcpt-wrap .ring.r1{width:400px;height:400px}.rcpt-wrap .ring.r2{width:300px;height:300px;animation-direction:reverse}
.rcpt{position:relative;width:290px;background:var(--paper);border-radius:14px;padding:18px 18px 22px;
box-shadow:0 30px 60px rgba(10,25,45,.38);transform:rotate(2.5deg);font-family:'Courier New',monospace;font-size:12px;
color:#1e293b;animation:rcptFloat 7s ease-in-out infinite}
@keyframes rcptFloat{0%,100%{transform:rotate(2.5deg) translateY(0)}50%{transform:rotate(1.5deg) translateY(-10px)}}
.rcpt .c{text-align:center;font-weight:700}
.rcpt hr{border:0;border-top:1px dashed #94a3b8;margin:8px 0}
.rl{display:flex;justify-content:space-between;gap:8px;padding:2px 0;opacity:0;animation:rline 10s infinite;animation-delay:calc(var(--n)*.7s)}
@keyframes rline{0%{opacity:0;transform:translateY(8px)}6%,88%{opacity:1;transform:none}96%,100%{opacity:0}}
.rl.tot{font-weight:800;font-size:14px}
.stamp{position:absolute;right:16px;bottom:44px;border:2px solid #0f766e;color:#0f766e;padding:2px 10px;border-radius:6px;
font-weight:800;letter-spacing:1px;opacity:0;animation:stamp 10s infinite;animation-delay:5.2s}
@keyframes stamp{0%{opacity:0;transform:rotate(-12deg) scale(2.2)}4%{opacity:1;transform:rotate(-12deg) scale(1)}88%{opacity:1;transform:rotate(-12deg) scale(1)}96%,100%{opacity:0;transform:rotate(-12deg)}}
.hero-stats{display:flex;gap:12px;flex-wrap:wrap;margin-top:auto}
.h-stat{padding:10px 18px;border-radius:16px;animation:fadeUp .8s var(--d) backwards}
.h-stat b{display:block;font-size:19px;color:#0b1b2e}.h-stat span{font-size:12px;color:#334155}
@media(max-height:760px){.hero-sub{display:none}}
"""
EXTRA_CSS = r"""
/* ---- animated sidebar ---- */
.sb-rail{background:linear-gradient(180deg,#14253a 0%,#1c3048 48%,#101f31 100%);overflow-x:hidden;overflow-y:auto;
gap:8px;padding:16px 9px;scrollbar-width:none;isolation:isolate}
.sb-rail::-webkit-scrollbar{display:none}
.sb-rail::before{content:'';position:absolute;left:-50px;top:-70px;width:190px;height:190px;border-radius:50%;
background:radial-gradient(circle,rgba(245,165,36,.5),transparent 70%);animation:railOrb 16s ease-in-out infinite alternate;z-index:-1}
.sb-rail::after{content:'';position:absolute;right:0;top:0;bottom:0;width:2px;
background:linear-gradient(180deg,transparent,#f5a524,#7dd3fc,transparent);background-size:100% 300%;animation:railFlow 6s linear infinite}
@keyframes railOrb{0%{transform:translate(0,0)}100%{transform:translate(30px,calc(100vh - 140px))}}
@keyframes railFlow{from{background-position:0 0}to{background-position:0 300%}}
.sb-logo{display:flex;justify-content:center;padding:2px 0 6px;animation:logoFloat 5s ease-in-out infinite}
.sb-logo img{filter:drop-shadow(0 0 12px rgba(245,165,36,.6)) drop-shadow(0 4px 8px rgba(0,0,0,.4))}
@keyframes logoFloat{0%,100%{transform:translateY(0)}50%{transform:translateY(-4px)}}
.sb-rail-line{height:2px;background:linear-gradient(90deg,transparent,#f5a524,transparent);background-size:200% 100%;animation:lineSlide 3s linear infinite;margin:0 0 6px}
@keyframes lineSlide{to{background-position:-200% 0}}
.nav-btn.q-btn{border-radius:16px;min-height:54px;padding:6px 2px;background:rgba(255,255,255,.07)!important;
color:var(--nav-text)!important;border:1px solid rgba(255,255,255,.1);font-size:10px;font-weight:700;
transition:transform .2s,background .2s,box-shadow .2s;animation:navIn .45s calc(var(--i,0)*55ms) backwards}
.nav-btn.q-btn .q-btn__content,.sb-dock .nav-btn.q-btn .q-btn__content{
display:flex;flex-direction:column;align-items:center;justify-content:center;
width:100%;text-align:center;gap:2px;margin:0 auto}
.nav-btn .q-icon,.sb-dock .nav-btn .q-icon{font-size:20px;margin:0 auto!important;align-self:center}
.nav-btn.q-btn:hover{background:rgba(255,255,255,.17)!important;transform:translateX(3px);box-shadow:0 6px 18px rgba(0,0,0,.35)}
.nav-btn.nav-active.q-btn,.sb-dock .nav-btn.nav-active.q-btn{background:linear-gradient(135deg,#ffbd4a,#f5a524)!important;
color:#1e293b!important;border-color:#ffd98a;animation:navGlow 2.4s ease-in-out infinite}
.sb-dock .nav-btn.q-btn{min-height:48px;background:rgba(255,255,255,.1)!important;color:#fff!important}
@keyframes navGlow{0%,100%{box-shadow:0 0 10px rgba(245,165,36,.4)}50%{box-shadow:0 0 24px rgba(245,165,36,.85)}}
@keyframes navIn{from{opacity:0;transform:translateX(-18px)}to{opacity:1;transform:none}}
/* ---- home extras ---- */
.welcome{font-size:24px;font-weight:800;margin-top:4px;background:linear-gradient(90deg,#0b1b2e,#3b5978,#b45309,#0b1b2e);
background-size:300% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;animation:shine 8s linear infinite}
.logo-orb{position:relative;width:88px;height:88px;flex:0 0 88px;display:flex;align-items:center;justify-content:center}
.logo-orb:before{content:'';position:absolute;inset:0;border-radius:50%;border:2px dashed rgba(255,255,255,.9);animation:spin 24s linear infinite}
.logo-orb:after{content:'';position:absolute;inset:10px;border-radius:50%;opacity:.65;filter:blur(8px);
background:conic-gradient(rgba(245,165,36,.9),transparent 40%,rgba(125,211,252,.85),transparent 80%,rgba(245,165,36,.9));animation:spin 8s linear infinite reverse}
.logo-orb img{position:relative;z-index:2;filter:drop-shadow(0 4px 10px rgba(0,0,0,.35))}
.home-tile::after{content:'';position:absolute;top:0;left:-70%;width:45%;height:100%;transform:skewX(-20deg);
background:linear-gradient(100deg,transparent,rgba(255,255,255,.6),transparent);transition:left .7s;pointer-events:none}
.home-tile:hover::after{left:130%}
.home-tile{position:relative;overflow:hidden}
.t-ico{width:40px;height:40px;border-radius:12px;display:flex;align-items:center;justify-content:center;color:#fff;
background:linear-gradient(135deg,#3b5978,#6f9ac4);box-shadow:0 6px 16px rgba(30,60,95,.4);transition:transform .3s}
.home-tile:hover .t-ico{transform:rotate(-8deg) scale(1.12)}
.home-tile.hot .t-ico{background:linear-gradient(135deg,#f5a524,#ffcf70);color:#1e293b}
/* ---- login fixes ---- */
.lg-brand{display:flex;align-items:center;gap:8px}
.hero-body{overflow-x:hidden;overflow-y:auto;scrollbar-width:none}
.hero-body::-webkit-scrollbar{display:none}
.rcpt-foot{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:10px}
.stamp{position:static;display:inline-block}
"""
MOBILE_CSS = r"""
@media (hover:none){
  .home-tile:hover{transform:none}
  .home-tile:hover::after{left:-70%}
  .home-tile:active{transform:scale(.98);background:rgba(255,255,255,.72)}
  .nav-btn.q-btn:hover{transform:none;box-shadow:none}
  .pill.q-btn:hover{box-shadow:none}
}
html.m,html.m body{overflow-x:hidden;-webkit-text-size-adjust:100%;-webkit-tap-highlight-color:transparent}
html.m *,html.m *::before,html.m *::after{animation-duration:0s!important;transition-duration:0s!important}
html.m .duo-mascot-wrap,html.m .duo-shadow,html.m .duo-note,html.m .duo-sparkle,
html.m .live-dot{animation-duration:1.6s!important}
html.m .home-sky-layer .cloud{animation-duration:45s!important}
html.m .q-btn,html.m .home-tile{touch-action:manipulation}
html.m .sb-rail{display:none!important}
html.m .sb-clock,html.m .top-more,html.m .top-home{display:none!important}
html.m .sb-shell{min-height:100vh;min-height:100dvh}
html.m .sb-top{position:sticky;top:0;z-index:40;padding:calc(8px + env(safe-area-inset-top)) 14px 8px;
box-shadow:0 2px 10px rgba(30,60,95,.12)}
html.m .sb-title{font-size:16px}
html.m .sb-dock{display:flex;position:fixed;left:0;right:0;bottom:0;gap:4px;
padding:6px 6px calc(6px + env(safe-area-inset-bottom));background:#1c3048;
border-top:1px solid rgba(255,255,255,.12);z-index:50}
html.m .sb-dock>*{flex:1;min-width:0}
html.m .sb-dock .nav-btn.q-btn{min-height:50px;border-radius:14px;font-size:10px}
html.m .sb-panel{padding:8px 12px calc(88px + env(safe-area-inset-bottom))}
html.m .sb-panel.is-home{padding:0 0 calc(76px + env(safe-area-inset-bottom))}
html.m .pill.q-btn{min-height:44px!important}
html.m .snap-input .q-field__control{min-height:44px}
html.m .snap-input input,html.m .snap-input .q-field__native,html.m .snap-input .q-field__input{font-size:16px!important}
html.m .flabel{margin:10px 0 4px}
html.m .card{padding:12px}
html.m .form-card{padding:14px!important}
html.m .home-wall{padding:12px;min-height:calc(100vh - 56px);min-height:calc(100dvh - 56px)}
html.m .home-banner{padding:14px 16px;border-radius:20px}
html.m .welcome{font-size:19px;-webkit-text-fill-color:#0b1b2e;color:#0b1b2e;background:none}
html.m .logo-orb{width:64px;height:64px;flex:0 0 64px}
html.m .logo-orb:after{display:none}
html.m .logo-orb img{width:42px!important;height:42px!important}
html.m .home-grid{grid-template-columns:repeat(2,1fr);gap:10px}
html.m .home-tile{min-height:128px;padding:12px;border-radius:18px}
html.m .home-tile::after{display:none}
html.m .home-tile .t-ico{width:34px;height:34px;border-radius:10px}
html.m .glass{background:rgba(255,255,255,.86);backdrop-filter:none;-webkit-backdrop-filter:none;border-radius:18px;
box-shadow:0 4px 14px rgba(15,30,50,.12)}
html.m .home-sky-layer .blob,html.m .home-sky-layer .spark{display:none}
html.m .home-sky-layer .cloud{filter:none;opacity:.72}
@media(max-width:340px){html.m .home-grid{grid-template-columns:1fr}}
html.m .bill-grid{grid-template-columns:1fr}
html.m .bill-preview{display:none!important}
html.m .sum-row{gap:6px 12px}
html.m .save-bar{position:sticky;bottom:calc(66px + env(safe-area-inset-bottom));z-index:30;margin:0 -12px;
padding:8px 12px;background:rgba(238,242,246,.98);
box-shadow:0 -6px 14px rgba(30,60,95,.1)}
html.m .net-m{display:block;font-weight:800;font-size:15px;color:var(--accent-d);white-space:nowrap}
html.m .save-bar .q-btn{width:auto;flex:1}
html.m .snap-table thead tr th{font-size:11px;padding:4px 6px}
html.m .snap-table tbody td{font-size:12px;padding:4px 6px}
html.m .paper{font-size:11px;padding:8px}
html.m .lg-wrap{display:block}
html.m .lg-left{min-height:100vh;min-height:100dvh;flex:none}
html.m .lg-right{display:none!important}
html.m .lg-sky{height:170px}
html.m .lg-herobox{padding:6px 16px;backdrop-filter:none;background:rgba(220,232,242,.95)}
html.m .lg-inner{padding:12px 16px 0;max-width:480px}
html.m .lg-card-body{padding:16px}
html.m .lg-btns .q-btn{min-height:46px}
html.m .lg-foot{padding:16px 12px calc(16px + env(safe-area-inset-bottom))}
html.m .q-dialog .q-card{min-width:0!important;width:92vw;max-width:92vw}
html.m .q-notifications__list{padding:calc(8px + env(safe-area-inset-top)) 8px 0}
"""
CSS += EXTRA_CSS + MOBILE_CSS
def inject_css():
  ui.add_head_html(DEVICE_HEAD)
  ui.add_css(CSS)
# ---------------------------------------------------------------------------
# UI HELPERS
# ---------------------------------------------------------------------------
def div(cls="", style=""):
  e = ui.element("div")
  if cls:
    e.classes(cls)
  if style:
    e.style(style)
  return e
def lbl(text, cls="", style=""):
  e = ui.label(text)
  if cls:
    e.classes(cls)
  if style:
    e.style(style)
  return e
def pill(text, on_click=None, kind="primary", cls="", style=""):
  b = ui.button(text, on_click=on_click, color=None).props("unelevated no-caps")
  b.classes(f"pill pill-{kind} {cls}")
  if style:
    b.style(style)
  return b
def make_input(
    value="",
    password=False,
    placeholder="",
    cls="",
    style="",
    on_change=None,
    debounce=None,
):
  inp = ui.input(
      value=value,
      placeholder=placeholder,
      password=password,
      password_toggle_button=password,
      on_change=on_change,
  )
  props = "outlined dense hide-bottom-space"
  if debounce:
    props += f" debounce={debounce}"
  inp.props(props).classes("snap-input " + cls)
  if style:
    inp.style(style)
  return inp
def field_label(text):
  return lbl(text.upper(), "flabel")
def section_title(text, size=13):
  with div("sec-title"):
    div("sec-bar")
    lbl(text, style=f"font-size:{size}px;font-weight:700")
def card(cls="", style=""):
  return div("card " + cls, style)
def logo_widget(size=72):
  if LOGO_PATH and LOGO_URL:
    ui.html(
        f'<img src="{html.escape(LOGO_URL)}" alt="SnapBill" '
        f'style="width:{size}px;height:{size}px;object-fit:contain;display:block">'
    )
  else:
    with div(
        style=(
            f"width:{size}px;height:{size}px;border-radius:50%;background:#3b5978;"
            "border:2px solid #93c5fd;display:flex;align-items:center;"
            "justify-content:center;color:#fff;font-weight:800;"
            f"font-size:{max(12, int(size * 0.34))}px"
        )
    ):
      ui.label("SB")
def _default_mascot_svg(size=124):
  return f"""
  <svg width="{size}" height="{size}" viewBox="0 0 160 160" fill="none" xmlns="http://www.w3.org/2000/svg" style="display:block">
    <defs>
      <linearGradient id="sbBody" x1="30" y1="20" x2="130" y2="145" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stop-color="#4c6f94"/>
        <stop offset="100%" stop-color="#1c3048"/>
      </linearGradient>
      <linearGradient id="sbBelly" x1="55" y1="68" x2="105" y2="138" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stop-color="#ffffff"/>
        <stop offset="100%" stop-color="#e2edf8"/>
      </linearGradient>
      <linearGradient id="sbGold" x1="55" y1="12" x2="105" y2="44" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stop-color="#ffcf70"/>
        <stop offset="100%" stop-color="#f5a524"/>
      </linearGradient>
    </defs>
    <path d="M58 28 L66 14 L80 24 L94 14 L102 28 Z" fill="url(#sbGold)" stroke="#b45309" stroke-width="2.5" stroke-linejoin="round"/>
    <ellipse cx="32" cy="92" rx="14" ry="26" transform="rotate(-18 32 92)" fill="#2c4663" stroke="#93c5fd" stroke-width="2"/>
    <ellipse cx="128" cy="92" rx="14" ry="26" transform="rotate(18 128 92)" fill="#2c4663" stroke="#93c5fd" stroke-width="2"/>
    <rect x="38" y="26" width="84" height="112" rx="42" fill="url(#sbBody)" stroke="#93c5fd" stroke-width="3"/>
    <rect x="52" y="76" width="56" height="50" rx="22" fill="url(#sbBelly)"/>
    <line x1="65" y1="92" x2="95" y2="92" stroke="#94a3b8" stroke-width="3.5" stroke-linecap="round"/>
    <line x1="65" y1="102" x2="88" y2="102" stroke="#94a3b8" stroke-width="3.5" stroke-linecap="round"/>
    <path d="M68 114 L76 121 L93 107" stroke="#0f766e" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>
    <circle cx="63" cy="56" r="15" fill="#ffffff"/>
    <circle cx="97" cy="56" r="15" fill="#ffffff"/>
    <circle cx="65" cy="56" r="8" fill="#0f172a"/>
    <circle cx="99" cy="56" r="8" fill="#0f172a"/>
    <circle cx="68" cy="53" r="3" fill="#ffffff"/>
    <circle cx="102" cy="53" r="3" fill="#ffffff"/>
    <path d="M74 67 L86 67 L80 76 Z" fill="#f5a524" stroke="#b45309" stroke-width="1.8" stroke-linejoin="round"/>
    <rect x="56" y="135" width="16" height="8" rx="4" fill="#f5a524"/>
    <rect x="88" y="135" width="16" height="8" rx="4" fill="#f5a524"/>
  </svg>
  """
def mascot_widget(size=124):
  """Uses mascot.png (from the app folder) for the loading screen, falling back to SVG."""
  if MASCOT_URL:
    ui.html(
        f'<img src="{html.escape(MASCOT_URL)}" alt="SnapBill Mascot" '
        f'style="width:{size}px;height:{size}px;object-fit:contain;display:block">'
    )
  else:
    ui.html(_default_mascot_svg(size))
LOGIN_TIPS = [
    (
        "Protip: ",
        "Speed up your checkout—tap '+ Add Item' or press Enter to instantly"
        " build your invoice!",
    ),
    (
        "Protip: ",
        "Track your daily performance anytime in Sales Overview—see today's"
        " sales, bill count, and all-time totals.",
    ),
    (
        "Protip: ",
        "Switch to Mobile Banking at checkout to pop up your store's QR code"
        " in one tap.",
    ),
    (
        "Protip: ",
        "Watch your receipt update live while typing items, rates, and"
        " quantities.",
    ),
    (
        "Protip: ",
        "Print via USB, Wi-Fi, or Bluetooth thermal printers—or print"
        " directly from your browser.",
    ),
]
def show_login_loading_overlay(
    banner_text="SnapBill POS — Readying your workspace",
):
  """Duolingo-style animated loading screen using mascot.png."""
  tip_state = {"idx": random.randint(0, len(LOGIN_TIPS) - 1)}
  overlay = div("duo-loader")
  with overlay:
    with div("duo-center"):
      with div("duo-stage"):
        ui.icon("music_note").classes("duo-note")
        ui.icon("auto_awesome").classes("duo-sparkle")
        with div("duo-mascot-wrap"):
          mascot_widget(124)
        div("duo-shadow")
      lbl("LOADING...", "duo-title")
      tip_holder = div("duo-tip-box")
      with tip_holder:
        prefix, body = LOGIN_TIPS[tip_state["idx"]]
        ui.html(
            f"<p class='duo-tip'><b>{html.escape(prefix)}</b>{html.escape(body)}</p>"
        )
    lbl(banner_text, "duo-banner")
  def rotate_tip():
    try:
      tip_state["idx"] = (tip_state["idx"] + 1) % len(LOGIN_TIPS)
      prefix, body = LOGIN_TIPS[tip_state["idx"]]
      tip_holder.clear()
      with tip_holder:
        ui.html(
            f"<p class='duo-tip'><b>{html.escape(prefix)}</b>{html.escape(body)}</p>"
        )
    except Exception:
      pass
  timer = ui.timer(2.2, rotate_tip)
  return overlay, timer
def hide_login_loading_overlay(overlay, timer):
  if timer is not None:
    try:
      timer.cancel()
    except Exception:
      pass
  if overlay is not None:
    try:
      overlay.delete()
    except Exception:
      pass
def toast(kind, text, timeout=None):
  icons = {"loading": "◐", "ok": "✓", "error": "⚠", "warn": "ℹ"}
  types = {
      "loading": "info",
      "ok": "positive",
      "error": "negative",
      "warn": "warning",
  }
  if timeout is None:
    timeout = {"loading": 1500, "ok": 3500, "error": 7000, "warn": 6000}.get(
        kind, 4000
    )
  ui.notify(
      f"{icons.get(kind, '')}  {text}",
      type=types.get(kind, "info"),
      position="top" if request_is_mobile() else "top-right",
      timeout=timeout,
      spinner=(kind == "loading"),
  )
async def confirm(message, title="Confirmation"):
  with ui.dialog() as d, ui.card().style("min-width:300px"):
    lbl(title, style="font-weight:700;font-size:15px")
    lbl(message, style="color:#475569;margin:6px 0 12px")
    with div("", "display:flex;gap:8px;justify-content:flex-end"):
      pill("Cancel", lambda: d.submit(False), "light")
      pill("Yes", lambda: d.submit(True), "primary")
  result = await d
  try:
    d.delete()
  except Exception:
    pass
  return bool(result)
async def save_upload(e, target_input):
  name = getattr(e, "name", None) or getattr(
      getattr(e, "file", None), "name", "upload.png"
  )
  name = os.path.basename(name) or "upload.png"
  os.makedirs(UPLOAD_DIR, exist_ok=True)
  dest = os.path.join(UPLOAD_DIR, f"{int(time.time())}_{name}")
  if hasattr(e, "file") and hasattr(e.file, "save"):
    await e.file.save(dest)
  else:
    with open(dest, "wb") as fh:
      fh.write(e.content.read())
  target_input.value = dest
  toast("ok", "Completed — image uploaded.")
def upload_button(target_input):
  up = ui.upload(
      on_upload=lambda e: save_upload(e, target_input),
      auto_upload=True,
      label="Browse",
  )
  up.props('accept="image/*" flat dense max-files=1').style(
      "width:120px;min-width:120px"
  )
  return up
# ---------------------------------------------------------------------------
# LOGIN PAGE
# ---------------------------------------------------------------------------
BENEFITS = [
    (
        "bolt",
        "Fast billing",
        "Add items, apply the cashier discount and total the bill in seconds.",
        True,
    ),
    (
        "print",
        "Print anywhere",
        "USB, Wi-Fi or Bluetooth thermal printers, or print from your browser.",
        False,
    ),
    (
        "receipt_long",
        "Live invoice preview",
        "Watch the tax invoice build as you type each item.",
        False,
    ),
    (
        "qr_code_2",
        "Mobile banking QR",
        "Show your payment QR on the billing screen with one tap.",
        False,
    ),
    (
        "cloud_done",
        "Cloud synced",
        "Bills and settings are stored safely and open on any device.",
        False,
    ),
    (
        "workspace_premium",
        "Easy setup",
        "Add your store, cashier and printer details and start billing.",
        True,
    ),
]
def build_hero():
  rnd = random.Random(7)
  with div("hero"):
    div("sun")
    div("blob b1")
    div("blob b2")
    div("blob b3")
    for top, dur, delay, scale in [
        (7, 95, 0, 1.0),
        (18, 130, -50, 0.7),
        (33, 80, -20, 1.2),
        (46, 150, -90, 0.8),
    ]:
      div(
          "cloud",
          f"top:{top}%;animation-duration:{dur}s;animation-delay:{delay}s;transform-origin:left;scale:{scale}",
      )
    for _ in range(18):
      div(
          "spark",
          f"left:{rnd.randint(3, 96)}%;top:{rnd.randint(3, 90)}%;"
          f"animation-delay:{rnd.random() * 3.5:.2f}s;animation-duration:{2.5 + rnd.random() * 3:.1f}s",
      )
    with div("hero-body"):
      lbl("Why shops choose SnapBill", "hero-badge")
      with ui.element("h1").classes("hero-h1"):
        ui.label("Bill faster.").style("display:block")
        ui.label("Run your counter with ease.").classes("shine").style(
            "display:block"
        )
      lbl(
          "One simple POS for billing, receipts and store control. Open it on"
          " any screen and keep selling.",
          "hero-sub",
      )
      with div("hero-main"):
        with div("benefits"):
          for i, (icon, title, desc, hot) in enumerate(BENEFITS):
            with div(
                f"glass b-card{' hot' if hot else ''}",
                f"--d:{0.15 * i + 0.2:.2f}s",
            ):
              with div("b-ico"):
                ui.icon(icon).props("size=24px")
              with div():
                lbl(title, "b-title")
                lbl(desc, "b-desc")
        with div("rcpt-wrap"):
          div("ring r1")
          div("ring r2")
          with div("rcpt"):
            lbl("SNAPBILL STORE", "c")
            lbl("ABBREVIATED TAX INVOICE", "c", "font-size:10px")
            ui.element("hr")
            for n, (name, amt) in enumerate(
                [
                    ("RICE 5KG x2", "1,280.00"),
                    ("MILK 1L x3", "360.00"),
                    ("TEA 250G x1", "285.00"),
                    ("SOAP x4", "320.00"),
                ],
                start=1,
            ):
              with div("rl", f"--n:{n}"):
                ui.label(name)
                ui.label(amt)
            ui.element("hr")
            with div("rl tot", "--n:5"):
              ui.label("NET AMOUNT")
              ui.label("2,245.00")
            with div("rcpt-foot"):
              lbl("Printed in seconds", style="font-size:10px;color:#64748b")
              lbl("PRINTED ✓", "stamp")
      with div("hero-stats"):
        for i, (big, small) in enumerate([
            ("Fast", "billing for busy counters"),
            ("3 ways", "to print: USB, Wi-Fi, Bluetooth"),
            ("Live", "invoice preview while billing"),
        ]):
          with div("glass h-stat", f"--d:{1.4 + i * 0.15:.2f}s"):
            lbl(big)
            lbl(small)
@ui.page("/")
async def login_page():
  inject_css()
  ui.page_title("SnapBill — Sign In")
  if app.storage.user.get("user_id"):
    show_login_loading_overlay("SnapBill POS — Opening your workspace")
    await ui.context.client.connected()
    ui.navigate.to("/app")
    return
  st = {"token": 0, "loader": None, "timer": None}
  def start_loader(banner):
    if st["loader"] is None:
      st["loader"], st["timer"] = show_login_loading_overlay(banner)
  def stop_loader():
    hide_login_loading_overlay(st["loader"], st["timer"])
    st["loader"] = None
    st["timer"] = None
  with div("lg-wrap"):
    with div("lg-left"):
      with div("lg-sky"):
        for top, dur, delay in [(46, 38, 0), (96, 52, -20), (150, 44, -10)]:
          div(
              "sk-cloud",
              f"top:{top}px;animation-duration:{dur}s;animation-delay:{delay}s",
          )
        with div("lg-brand"):
          logo_widget(26)
          ui.label("SnapBill")
        with div("lg-herobox"):
          logo_widget(64)
          lbl("SnapBill POS", "lg-hero-title")
          div("accent-line")
          lbl("Fast billing, receipts & store control", "lg-hero-sub")
      with div("lg-inner"):
        with div("lg-card"):
          div("lg-card-bar")
          with div("lg-card-body"):
            lbl(
                "Sign in to continue",
                style="font-size:16px;font-weight:700;margin-bottom:6px",
            )
            field_label("Username")
            user_in = make_input()
            field_label("Password")
            pass_in = make_input(password=True)
            with div("lg-btns"):
              login_btn = pill("Sign In", None, "primary")
              signup_btn = pill("Create Account", None, "accent")
            status_lbl = lbl("", "lg-status")
            retry_btn = pill(
                "Retry Connection",
                None,
                "frost",
                "pill-block",
                "margin-top:8px",
            )
            retry_btn.set_visibility(False)
        with div("lg-tiles"):
          for num, title, sub in [
              ("01", "Quick Billing", "Items, rate & qty"),
              ("02", "POS + Print", "USB / Wi-Fi / BT"),
          ]:
            with card("", "padding:10px 14px"):
              lbl(num, style="font-size:11px;font-weight:700;color:#b45309")
              lbl(title, style="font-size:14px;font-weight:700")
              lbl(sub, style="font-size:11px;color:#64748b")
      with div("lg-foot"):
        with ui.element("span"):
          ui.label("Made by: ").style("display:inline")
          ui.label("Prabhakar Sharma").style(
              "display:inline;font-weight:700;color:#1e293b"
          )
    with div("lg-right"):
      build_hero()
  def set_status(kind, text):
    icon, color = {
        "loading": ("◐", "#075985"),
        "ok": ("✓", "#166534"),
        "error": ("⚠", "#991b1b"),
        "warn": ("ℹ", "#b45309"),
    }.get(kind, ("✓", "#166534"))
    status_lbl.set_text(f"{icon}  {text}")
    status_lbl.style(f"color:{color}")
  async def try_auto_resume():
    """Restore login from browser localStorage if server restarted."""
    try:
      await ui.context.client.connected()
      saved_token = await ui.run_javascript(
          "localStorage.getItem('snapbill_remember_token') || ''", timeout=2.5
      )
      if not saved_token:
        return False
      start_loader("SnapBill POS — Opening your workspace")
      account = await run.io_bound(db_lookup_remember_token, saved_token)
      if account:
        app.storage.user["user_id"] = account[0]
        app.storage.user["username"] = account[1]
        app.storage.user["remember_token"] = saved_token
        ui.navigate.to("/app")
        return True
      stop_loader()
      await ui.run_javascript(
          "localStorage.removeItem('snapbill_remember_token')"
      )
    except Exception:
      stop_loader()
    return False
  async def begin_connect():
    st["token"] += 1
    token = st["token"]
    retry_btn.set_visibility(False)
    if await try_auto_resume():
      return
    set_status("loading", "Connecting to database…")
    try:
      await run.io_bound(ensure_db_ready)
    except Exception as exc:
      if token == st["token"]:
        set_status("error", friendly_db_error(exc))
        retry_btn.set_visibility(True)
      return
    if token == st["token"]:
      set_status("ok", "Completed — database connected.")
  async def login():
    username = (user_in.value or "").strip()
    password = (pass_in.value or "").strip()
    if not username or not password:
      ui.notify("Please enter both username and password.", type="negative")
      return
    st["token"] += 1
    start_loader("SnapBill POS — Readying your workspace")
    try:
      user = await run.io_bound(db_fetch_user, username)
    except Exception as exc:
      stop_loader()
      set_status("error", friendly_db_error(exc))
      retry_btn.set_visibility(True)
      return
    if not user:
      stop_loader()
      set_status("error", f"No user found matching '{username}'.")
      ui.notify(f"No user found matching '{username}'.", type="negative")
      return
    if user[1] != password:
      stop_loader()
      set_status("error", "Password did not match the database record.")
      ui.notify("Password did not match the database record.", type="negative")
      return
    app.storage.user["user_id"] = user[0]
    app.storage.user["username"] = user[2] or username
    try:
      rem_token = await run.io_bound(db_create_remember_token, user[0])
      app.storage.user["remember_token"] = rem_token
      await ui.run_javascript(
          "localStorage.setItem('snapbill_remember_token',"
          f" {json.dumps(rem_token)})"
      )
    except Exception:
      pass
    ui.navigate.to("/app")
  async def signup():
    username = (user_in.value or "").strip()
    password = (pass_in.value or "").strip()
    if not username or not password:
      ui.notify(
          "Please enter both username and password to create an account.",
          type="negative",
      )
      return
    set_status("loading", "Creating your account…")
    try:
      result = await run.io_bound(db_create_account, username, password)
    except Exception as exc:
      set_status("error", friendly_db_error(exc))
      retry_btn.set_visibility(True)
      return
    if result == "exists":
      set_status("error", "Username already exists.")
      ui.notify("Username already exists.", type="negative")
    else:
      set_status("ok", "Completed — account created. Click Sign In to enter.")
  login_btn.on_click(login)
  signup_btn.on_click(signup)
  retry_btn.on_click(begin_connect)
  user_in.on("keydown.enter", login)
  pass_in.on("keydown.enter", login)
  ui.timer(0.05, begin_connect, once=True)
# ---------------------------------------------------------------------------
# MAIN APP
# ---------------------------------------------------------------------------
RAIL_ITEMS = [
    ("Home", "home"),
    ("POS", "billing"),
    ("Overview", "overview"),
    ("Bills", "history"),
    ("Store", "store"),
    ("Cashier", "cashier"),
    ("Print", "printer"),
    ("Account", "accounts"),
]
NAV_ICONS = {
    "home": "home",
    "billing": "point_of_sale",
    "overview": "analytics",
    "history": "receipt_long",
    "store": "storefront",
    "cashier": "badge",
    "printer": "print",
    "accounts": "manage_accounts",
}
DOCK_ITEMS = [
    ("Home", "home"),
    ("POS", "billing"),
    ("Overview", "overview"),
    ("Bills", "history"),
]
TITLES = {
    "home": "Home",
    "billing": "POS Billing",
    "overview": "Sales Overview",
    "history": "Bills History",
    "store": "Store Information",
    "cashier": "Cashier Setup",
    "printer": "Printer Settings",
    "accounts": "Account & Security",
    "offline": "Connection Problem",
}
class POSApp:
  def __init__(self, user_id, username, root, dialog_host):
    self.user_id = user_id
    self.username = username
    self.root = root
    self.dialog_host = dialog_host
    self.active_screen = "home"
    self.plan_status = ""
    self.cart_items = []
    self.bill_to_val = ""
    self.qr_panel_visible = False
    self.config = default_config()
    self.nav = {}
    self.offline_error = None
    self.offline_target = "home"
    self.panel_host = None
    self.accent_holder = None
    self.title_lbl = None
    # billing widgets
    self.bill_to_in = None
    self.pay_select = None
    self.tender_in = None
    self.table = None
    self.preview = None
    self.mb_qr_box = None
    self.lbl_gross = self.lbl_dis = self.lbl_net = self.lbl_change = None
    self.lbl_net_m = None
  # ----- startup -----------------------------------------------------------
  async def start(self):
    try:
      self.config = await run.io_bound(db_load_config, self.user_id)
    except Exception as exc:
      self.offline_error = friendly_db_error(exc)
    await self.refresh_ui_state()
    if self.offline_error and self.active_screen != "offline":
      toast("error", self.offline_error, 9000)
    elif not self.offline_error and not self.config["store_name"]:
      await self.show_panel("store")
      toast(
          "warn",
          "Setup required — Store information is empty. Fill it out in Store"
          " to start billing.",
          8000,
      )
  async def reload_config(self):
    self.config = await run.io_bound(db_load_config, self.user_id)
  async def refresh_ui_state(self):
    if self.offline_error:
      self.offline_target = (
          self.active_screen if self.active_screen != "offline" else "home"
      )
      self.active_screen = "offline"
      self.build_shell("Offline")
      await self.show_panel("offline")
      return
    self.build_shell("")
    await self.show_panel(self.active_screen)
  # ----- shell -------------------------------------------------------------
  def _nav_btn(self, key, label, admin=False):
    handler = lambda k=key: self.show_panel(k)
    icon = NAV_ICONS.get(key, "circle")
    b = ui.button(label, on_click=handler, color=None).props(
        f"unelevated no-caps dense stack icon={icon}"
    )
    b.classes("nav-btn").style(f"--i:{len(self.nav)}")
    self.nav.setdefault(key, []).append(b)
    return b
  def _more_menu(self, props=""):
    menu = ui.menu()
    if props:
      menu.props(props)
    with menu:
      ui.menu_item("Home Hub", lambda: self.show_panel("home"))
      ui.menu_item("POS Billing", lambda: self.show_panel("billing"))
      ui.menu_item("Sales Overview", lambda: self.show_panel("overview"))
      ui.menu_item("Bills History", lambda: self.show_panel("history"))
      ui.menu_item("Store Info", lambda: self.show_panel("store"))
      ui.menu_item("Cashier Info", lambda: self.show_panel("cashier"))
      ui.menu_item("Printer Setup", lambda: self.show_panel("printer"))
      ui.menu_item("Account & Password", lambda: self.show_panel("accounts"))
      ui.separator()
      ui.menu_item("Log Out", self.logout)
  def build_shell(self, plan_status):
    self.plan_status = plan_status
    self.nav = {}
    self.root.clear()
    with self.root:
      with div("sb-app"):
        with div("sb-rail"):
          with div("sb-logo"):
            logo_widget(54)
          div("sb-rail-line")
          for label, key in RAIL_ITEMS:
            self._nav_btn(key, label)
        with div("sb-shell"):
          with div("sb-top"):
            self.title_lbl = lbl("Home", "sb-title")
            div("sb-spacer")
            clock = lbl("", "sb-clock")
            clock.set_text(datetime.now().strftime("%a %d %b  •  %I:%M %p"))
            ui.timer(
                5,
                lambda: clock.set_text(
                    datetime.now().strftime("%a %d %b  •  %I:%M %p")
                ),
            )
            more = pill("More", None, "frost", "top-more")
            with more:
              self._more_menu()
            pill("Home", lambda: self.show_panel("home"), "primary", "top-home")
          self.accent_holder = div("sb-accent-holder")
          self.panel_host = div("sb-panel")
          with div("sb-dock"):
            for label, key in DOCK_ITEMS:
              self._nav_btn(key, label)
            more_dock = ui.button("More", color=None).props(
                "unelevated no-caps dense stack icon=menu"
            )
            more_dock.classes("nav-btn").style(f"--i:{len(DOCK_ITEMS)}")
            with more_dock:
              self._more_menu('anchor="top middle" self="bottom middle"')
  def _panel_renderers(self):
    return {
        "home": self._render_home,
        "billing": self._render_billing,
        "overview": self._render_overview,
        "history": self._render_history,
        "store": self._render_store,
        "cashier": self._render_cashier,
        "printer": self._render_printer,
        "accounts": self._render_accounts,
        "offline": self._render_offline,
    }
  async def show_panel(self, name):
    if self.bill_to_in is not None:
      try:
        self.bill_to_val = self.bill_to_in.value or ""
      except Exception:
        pass
    self.bill_to_in = self.pay_select = self.tender_in = self.table = (
        self.preview
    ) = None
    self.lbl_net_m = None
    self.active_screen = name
    if self.panel_host is None:
      return
    self.panel_host.clear()
    self.panel_host.classes(
        add="is-home" if name == "home" else "",
        remove="" if name == "home" else "is-home",
    )
    if self.title_lbl is not None:
      self.title_lbl.set_text(TITLES.get(name, "SnapBill"))
    for key, btns in self.nav.items():
      for b in btns:
        if key == name:
          b.classes(add="nav-active")
        else:
          b.classes(remove="nav-active")
    self.accent_holder.clear()
    with self.accent_holder:
      div("accent-grow")
    try:
      ui.run_javascript("window.scrollTo(0,0)")
    except Exception:
      pass
    renderers = self._panel_renderers()
    with self.panel_host:
      wrap = div("panel-in")
    try:
      await renderers.get(name, self._render_home)(wrap)
    except DB_ERRORS as exc:
      self.panel_host.clear()
      self.panel_host.classes(remove="is-home")
      self.offline_target = name
      self.offline_error = friendly_db_error(exc)
      self.title_lbl.set_text("Connection Problem")
      with self.panel_host:
        wrap = div("panel-in")
      await self._render_offline(wrap)
  def _back_btn(self):
    pill(
        "← Back to Home",
        lambda: self.show_panel("home"),
        "frost",
        "",
        "margin-bottom:8px",
    )
  def _form_card(self, host, maxw=620, back=True):
    with host:
      if back:
        self._back_btn()
      return card("form-card", f"max-width:{maxw}px;padding:16px 18px")
  # ----- panels ------------------------------------------------------------
  async def _render_home(self, host):
    options = [
        (
            "POS Billing",
            "Create invoices & print",
            "billing",
            True,
            "point_of_sale",
        ),
        (
            "Sales Overview",
            "Today's sales, bills & all-time",
            "overview",
            True,
            "analytics",
        ),
        ("Bills History", "View past receipts", "history", False, "receipt_long"),
        ("Store Info", "Name, VAT, PAN & QR", "store", False, "storefront"),
        ("Cashier Setup", "Cashier & discount %", "cashier", False, "badge"),
        ("Printer Settings", "USB, Wi-Fi or COM", "printer", False, "print"),
        (
            "Account & Security",
            "Password & session",
            "accounts",
            False,
            "manage_accounts",
        ),
    ]
    store_label = self.config.get("store_name") or "Store not configured yet"
    rnd = random.Random(11)
    with host:
      with div("home-wall"):
        with div("home-sky-layer"):
          div("sun")
          div("blob b1")
          div("blob b2")
          div("blob b3")
          for top, dur, delay, scale in [
              (7, 95, 0, 1.0),
              (18, 130, -50, 0.7),
              (33, 80, -20, 1.2),
              (46, 150, -90, 0.8),
              (66, 115, -35, 0.9),
          ]:
            div(
                "cloud",
                f"top:{top}%;animation-duration:{dur}s;animation-delay:{delay}s;transform-origin:left;scale:{scale}",
            )
          for _ in range(14):
            div(
                "spark",
                f"left:{rnd.randint(3, 96)}%;top:{rnd.randint(3, 90)}%;"
                f"animation-delay:{rnd.random() * 3.5:.2f}s;animation-duration:{2.5 + rnd.random() * 3:.1f}s",
            )
        with div("home-inner"):
          with div("glass home-banner"):
            with div():
              lbl(
                  "SNAPBILL POS",
                  style="font-size:11px;font-weight:700;color:#b45309",
              )
              lbl(f"Welcome back, {self.username}", "welcome")
              div("accent-line", "margin:6px 0")
              lbl(
                  store_label,
                  style="font-size:13px;color:#1e293b;font-weight:600",
              )
            with div("logo-orb"):
              logo_widget(56)
          with div("home-grid"):
            for idx, (title, desc, target, primary, icon) in enumerate(options):
              tile = div(
                  f"glass home-tile{' hot' if primary else ''}", f"--i:{idx}"
              )
              tile.on("click", lambda t=target: self.show_panel(t))
              with tile:
                with div(
                    "",
                    "display:flex;justify-content:space-between;align-items:center",
                ):
                  with div("", "display:flex;align-items:center;gap:10px"):
                    with div("t-ico"):
                      ui.icon(icon).props("size=22px")
                    lbl(
                        f"{idx + 1:02d}",
                        style="font-size:13px;font-weight:700;color:#b45309",
                    )
                  lbl(
                      "→",
                      style="font-size:18px;font-weight:700;color:#3b5978",
                  )
                lbl(
                    title,
                    style="font-size:16px;font-weight:700;color:#0b1b2e;margin-top:8px",
                )
                lbl(
                    desc,
                    style="font-size:12px;color:#1e293b;margin-bottom:10px",
                )
                lbl("Open", f"tile-open{' primary' if primary else ''}")
  # --- sales overview (all users) ---
  async def _render_overview(self, host):
    summary, today_bills = await run.io_bound(
        db_user_sales_overview, self.user_id
    )
    bills_today, sales_today, bills_all, sales_all, last_bill_dt = summary
    bills_today = int(bills_today or 0)
    sales_today = float(sales_today or 0.0)
    bills_all = int(bills_all or 0)
    sales_all = float(sales_all or 0.0)
    avg_today = (sales_today / bills_today) if bills_today > 0 else 0.0
    today_date_label = datetime.now().strftime("%a, %d %b %Y")
    rows = [
        {
            "id": n,
            "bill_no": r[0],
            "time": (
                r[1].split(" ")[1] if r[1] and " " in r[1] else (r[1] or "")
            ),
            "cust": r[2] or "CASH CUSTOMER",
            "net": f"{float(r[3] or 0):,.2f}",
            "receipt": r[4] or "",
        }
        for n, r in enumerate(today_bills)
    ]
    cols = [
        {
            "name": "bill_no",
            "label": "Bill No",
            "field": "bill_no",
            "align": "center",
        },
        {"name": "time", "label": "Time", "field": "time", "align": "center"},
        {"name": "cust", "label": "Customer", "field": "cust", "align": "left"},
        {"name": "net", "label": "Net Amount", "field": "net", "align": "right"},
    ]
    with host:
      with div(
          "",
          "display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px",
      ):
        pill("← Back to Home", lambda: self.show_panel("home"), "frost")
        pill("Refresh", lambda: self.show_panel("overview"), "primary")
      with div("ov-grid"):
        with div("ov-card featured"):
          lbl("Today's Sales", "ov-kicker")
          lbl(f"{sales_today:,.2f}", "ov-val")
          lbl(today_date_label, "ov-sub")
        with div("ov-card"):
          lbl("Bills Today", "ov-kicker")
          lbl(f"{bills_today:,}", "ov-val")
          lbl(f"Avg bill: {avg_today:,.2f}", "ov-sub")
        with div("ov-card"):
          lbl("All-Time Sales", "ov-kicker")
          lbl(f"{sales_all:,.2f}", "ov-val")
          lbl(f"Across {bills_all:,} total bills", "ov-sub")
        with div("ov-card"):
          lbl("All-Time Bills", "ov-kicker")
          lbl(f"{bills_all:,}", "ov-val")
          lbl(f"Last bill: {last_bill_dt or 'None yet'}", "ov-sub")
      with card("", "padding:12px"):
        with div(
            "",
            "display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:6px",
        ):
          section_title(f"Today's Bills ({bills_today})", 13)
          pill(
              "+ New Bill",
              lambda: self.show_panel("billing"),
              "accent",
              "",
              "min-height:28px;font-size:11px",
          )
        if not rows:
          lbl(
              "No bills created today yet. Click '+ New Bill' to start"
              " selling.",
              style="color:#64748b;font-size:13px;padding:14px 4px",
          )
        else:
          detail = None
          def on_select(e):
            sel = e.selection
            detail.set_text(sel[0]["receipt"] if sel else "")
          ui.table(
              columns=cols,
              rows=rows,
              row_key="id",
              selection="single",
              pagination=8,
              on_select=on_select,
          ).classes("snap-table").props("flat dense")
          section_title("Receipt Preview (Select a row above)", 12)
          detail = lbl("", "paper", "height:240px")
  # --- billing ---
  def get_totals(self):
    gross = sum(i["amount"] for i in self.cart_items)
    dis = gross * (float(self.config["discount_pct"] or 0) / 100.0)
    net = gross - dis
    mode = self.pay_select.value if self.pay_select is not None else "Cash"
    if mode == "Cash":
      try:
        tender = float(
            (self.tender_in.value if self.tender_in is not None else "0") or 0
        )
      except ValueError:
        tender = 0.0
      change = tender - net if tender >= net else 0.0
    else:
      tender = net
      change = 0.0
    total_qty = sum(i["qty"] for i in self.cart_items)
    return gross, dis, net, tender, change, total_qty
  def build_receipt_string(self, bill_no, time_str, date_str):
    gross, dis, net, tender, change, total_qty = self.get_totals()
    disc_pct = self.config["discount_pct"]
    bill_to = (
        self.bill_to_in.value
        if self.bill_to_in is not None
        else self.bill_to_val
    ) or ""
    bill_to = bill_to.strip()
    pay_mode = self.pay_select.value if self.pay_select is not None else "Cash"
    tender_val = (
        self.tender_in.value if self.tender_in is not None else ""
    ).strip()
    store_header = (self.config["store_name"] or "SNAPBILL STORE").center(43)
    store_addr = (self.config["store_address"] or "ADDRESS").center(43)
    vat_line = f"VAT No: {self.config['vat_no'] or 'N/A'}".center(43)
    receipt = [
        store_header,
        store_addr,
        vat_line,
        "          ABBREVIATED TAX INVOICE          ",
        "",
        f"Bill # : {bill_no}",
        f"Transaction Date : {date_str}",
        f"Invoice Date     : {date_str}",
        f"Bill To: {bill_to}",
        "Address:",
        f"Pan No : {self.config['store_pan'] or 'N/A'}",
        f"Payment Mode : {pay_mode}",
    ]
    if pay_mode != "Cash":
      receipt.append(f"Approval Ref : {tender_val}")
    receipt.append("-------------------------------------------")
    receipt.append(
        f"{'Sn':<3} {'Particulars':<18} {'Qty':<5} {'Rate':<8} {'Amount':<8}"
    )
    receipt.append("-------------------------------------------")
    for item in self.cart_items:
      receipt.append(
          f"{str(item['sn']):<3} {item['name'][:17]:<18} {str(item['qty']):<5}"
          f" {item['rate']:<8.2f} {item['amount']:<8.2f}"
      )
    receipt.append("-------------------------------------------")
    receipt.append(f"{'Gross Amount':<17} : {gross:>12.2f}")
    receipt.append(f"{'Dis (' + str(disc_pct) + '%)':<17} : {dis:>12.2f}")
    receipt.append(f"{'Net Amount':<17} : {net:>12.2f}")
    receipt.append("-------------------------------------------")
    if pay_mode == "Cash":
      receipt.append(f"{'Tender':<17} : {tender:>12.2f}")
      receipt.append(f"{'Change':<17} : {change:>12.2f}")
    else:
      receipt.append(f"{'Paid via Digital':<17} : {net:>12.2f}")
    receipt.append("-------------------------------------------")
    receipt.append(f"{'Total Qty':<17} : {total_qty:>12}")
    receipt.append("-------------------------------------------")
    receipt.append("   WELCOME TO GREAT SHOPPING EXPERIENCE    ")
    receipt.append(" EXCHANGE WITHIN 7 DAYS WITH INVOICE     ")
    receipt.append(" BETWEEN 10-8PM(041-591012)                ")
    receipt.append(" **CONDITIONS APPLIED**                    ")
    receipt.append("-------------------------------------------")
    receipt.append(f"Counter : {self.config['terminal'] or 'GEN'} ({time_str})")
    receipt.append(f"Cashier : {self.config['cashier'] or 'ADMIN'}")
    return "\n".join(receipt)
  def update_live_preview(self, e=None):
    if self.preview is None or self.active_screen != "billing":
      return
    now = datetime.now()
    text = self.build_receipt_string(
        f"INV_{now.strftime('%Y%m%d_%H%M%S')}",
        now.strftime("%I:%M:%S %p"),
        now.strftime("%d/%m/%Y"),
    )
    try:
      self.preview.set_text(text)
    except Exception:
      pass
  def update_calculations(self, e=None):
    if self.lbl_net is None or self.pay_select is None:
      return
    try:
      gross, dis, net, tender, change, _ = self.get_totals()
      self.lbl_gross.set_text(f"Gross: {gross:.2f}")
      self.lbl_dis.set_text(f"Dis: {dis:.2f}")
      self.lbl_net.set_text(f"Net: {net:.2f}")
      if self.lbl_net_m is not None:
        self.lbl_net_m.set_text(f"Net: {net:.2f}")
      self.lbl_change.set_text(
          f"Change: {change:.2f}"
          if self.pay_select.value == "Cash"
          else "Change: 0.00"
      )
      self.update_live_preview()
    except Exception:
      pass
  def _cart_rows(self):
    return [
        {
            "sn": i["sn"],
            "name": i["name"],
            "qty": i["qty"],
            "rate": f"{i['rate']:.2f}",
            "amount": f"{i['amount']:.2f}",
        }
        for i in self.cart_items
    ]
  def refresh_table(self):
    if self.table is None:
      return
    self.table.selected.clear()
    self.table.rows = self._cart_rows()
    self.table.update()
  def on_payment_mode_change(self, e=None):
    if self.pay_select.value == "Cash":
      self.qr_panel_visible = False
      self.tender_in.value = "0.00"
    else:
      self.qr_panel_visible = True
      self.tender_in.value = "MB-TXN-001"
    self._populate_qr_box()
    self.update_calculations()
  def _populate_qr_box(self):
    if self.mb_qr_box is None:
      return
    self.mb_qr_box.clear()
    self.mb_qr_box.set_visibility(self.qr_panel_visible)
    if not self.qr_panel_visible:
      return
    with self.mb_qr_box:
      with div(
          "",
          "display:flex;justify-content:space-between;align-items:center;width:100%",
      ):
        lbl("Mobile Banking QR", style="font-size:13px;font-weight:700")
        pill("Hide QR", self._toggle_qr_off, "frost", "", "min-height:24px")
      url = file_data_url(self.config.get("store_qr_info", ""))
      if url:
        ui.html(
            f'<img src="{html.escape(url)}" '
            'style="width:130px;height:130px;margin:6px auto 0;display:block;object-fit:contain">'
        )
      else:
        lbl(
            "No QR image set in Store Info.",
            style="font-size:12px;color:#b91c1c;margin-top:6px",
        )
  def _toggle_qr_off(self):
    self.qr_panel_visible = False
    self._populate_qr_box()
  def add_item(self):
    name = (self.item_name.value or "").strip()
    price_str = (self.item_price.value or "").strip()
    qty_str = (self.item_qty.value or "").strip()
    if not name or not price_str or not qty_str:
      ui.notify("Please fill in item details.", type="negative")
      return
    try:
      price = float(price_str)
      qty = int(qty_str)
      if price < 0 or qty <= 0:
        raise ValueError
    except ValueError:
      ui.notify("Invalid price or quantity entered.", type="negative")
      return
    self.cart_items.append({
        "sn": len(self.cart_items) + 1,
        "name": name.upper(),
        "qty": qty,
        "rate": price,
        "amount": price * qty,
    })
    self.item_name.value = ""
    self.item_price.value = ""
    self.item_qty.value = "1"
    self.item_name.run_method("focus")
    self.refresh_table()
    self.update_calculations()
  def remove_item(self):
    if self.table is None or not self.table.selected:
      ui.notify("Please select an item to remove.", type="warning")
      return
    drop = {r["sn"] for r in self.table.selected}
    self.cart_items = [i for i in self.cart_items if i["sn"] not in drop]
    for n, item in enumerate(self.cart_items):
      item["sn"] = n + 1
    self.refresh_table()
    self.update_calculations()
  async def clear_cart(self):
    if not self.cart_items:
      return
    if await confirm("Clear current cart items?"):
      self.cart_items.clear()
      self.refresh_table()
      if self.pay_select is not None and self.pay_select.value == "Cash":
        self.tender_in.value = "0.00"
      self.update_calculations()
  async def _render_billing(self, host):
    self.qr_panel_visible = False
    with host:
      self._back_btn()
      with div("bill-grid"):
        with div("col"):
          with card(
              "",
              "display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 12px",
          ):
            lbl(
                "Customer (Bill To)",
                style="font-size:13px;font-weight:700;white-space:nowrap",
            )
            self.bill_to_in = make_input(
                self.bill_to_val,
                style="max-width:260px",
                on_change=self.update_live_preview,
                debounce=150,
            )
          with card():
            section_title("Add Item")
            field_label("Item")
            self.item_name = make_input()
            with div("two-col"):
              with div():
                field_label("Rate")
                self.item_price = make_input()
              with div():
                field_label("Qty")
                self.item_qty = make_input("1")
            pill(
                "+ Add Item",
                self.add_item,
                "primary",
                "pill-block",
                "margin-top:10px;min-height:34px",
            )
          self.item_name.on(
              "keydown.enter", lambda: self.item_price.run_method("focus")
          )
          self.item_price.on(
              "keydown.enter", lambda: self.item_qty.run_method("focus")
          )
          self.item_qty.on("keydown.enter", self.add_item)
          with card("", "padding:6px"):
            cols = [
                {"name": "sn", "label": "#", "field": "sn", "align": "center"},
                {
                    "name": "name",
                    "label": "Particulars",
                    "field": "name",
                    "align": "left",
                },
                {
                    "name": "qty",
                    "label": "Qty",
                    "field": "qty",
                    "align": "center",
                },
                {
                    "name": "rate",
                    "label": "Rate",
                    "field": "rate",
                    "align": "right",
                },
                {
                    "name": "amount",
                    "label": "Amount",
                    "field": "amount",
                    "align": "right",
                },
            ]
            self.table = (
                ui.table(
                    columns=cols,
                    rows=self._cart_rows(),
                    row_key="sn",
                    selection="multiple",
                    pagination={"rowsPerPage": 0},
                )
                .classes("snap-table")
                .props("dense flat hide-pagination")
                .style("max-height:260px;overflow:auto")
            )
          with div("", "display:grid;grid-template-columns:1fr 1fr;gap:8px"):
            pill(
                "Remove Selected",
                self.remove_item,
                "danger",
                "pill-block",
                "min-height:28px;font-size:11px",
            )
            pill(
                "Clear Cart",
                self.clear_cart,
                "frost",
                "pill-block",
                "min-height:28px;font-size:11px",
            )
          with card("", "padding:8px 12px"):
            with div(
                "", "display:flex;align-items:center;gap:10px;flex-wrap:wrap"
            ):
              lbl("Mode:", style="font-size:13px;font-weight:700")
              self.pay_select = ui.select(
                  ["Cash", "Mobile Banking"],
                  value="Cash",
                  on_change=self.on_payment_mode_change,
              )
              self.pay_select.props(
                  "outlined dense options-dense hide-bottom-space"
              ).classes("snap-input").style("width:160px")
              lbl("Tender:", style="font-size:13px;font-weight:700")
              self.tender_in = make_input(
                  "0.00",
                  style="width:150px",
                  on_change=self.update_calculations,
                  debounce=150,
              )
            self.mb_qr_box = div(
                "card card-tint",
                "margin-top:8px;display:flex;flex-direction:column",
            )
            self.mb_qr_box.set_visibility(False)
            with div("sum-row"):
              self.lbl_gross = lbl(
                  "Gross: 0.00", style="font-size:12px;color:#c3d4e6"
              )
              self.lbl_dis = lbl(
                  "Dis: 0.00", style="font-size:12px;color:#c3d4e6"
              )
              self.lbl_net = lbl(
                  "Net: 0.00",
                  style="font-size:16px;font-weight:700;color:#f5a524",
              )
              div("sb-spacer")
              self.lbl_change = lbl(
                  "Change: 0.00",
                  style="font-size:13px;font-weight:700;color:#6ee7c1",
              )
          with div("save-bar"):
            self.lbl_net_m = lbl("Net: 0.00", "net-m")
            pill(
                "Save & Print Tax Invoice",
                self.generate_save_and_print_bill,
                "accent",
                "pill-block",
                "min-height:40px;font-size:14px",
            )
        with div("bill-preview"):
          with card("card-tint", "padding:12px;position:sticky;top:8px"):
            with div(
                "",
                "display:flex;justify-content:space-between;align-items:center",
            ):
              section_title("Live Invoice Preview")
              with div("", "display:flex;align-items:center;gap:6px"):
                div("live-dot")
                lbl(
                    "LIVE",
                    style="font-size:10px;font-weight:700;color:#047857",
                )
            self.preview = lbl("", "paper")
    self.update_calculations()
  async def generate_save_and_print_bill(self):
    if not self.config["store_name"]:
      ui.notify(
          "Store Information is not filled. Configure it in Store first.",
          type="negative",
      )
      await self.show_panel("store")
      return
    if not self.cart_items:
      ui.notify("Cart is empty. Add items first.", type="negative")
      return
    toast("loading", "Saving bill…")
    now = datetime.now()
    bill_no = f"INV_{now.strftime('%Y%m%d_%H%M%S')}"
    date_time_str = now.strftime("%Y-%m-%d %H:%M:%S")
    receipt_text = self.build_receipt_string(
        bill_no, now.strftime("%I:%M:%S %p"), now.strftime("%d/%m/%Y")
    )
    net_amount = self.get_totals()[2]
    bill_to_name = (
        (
            self.bill_to_in.value
            if self.bill_to_in is not None
            else self.bill_to_val
        )
        or ""
    ).strip() or "CASH CUSTOMER"
    try:
      await run.io_bound(
          db_insert_bill,
          self.user_id,
          bill_no,
          date_time_str,
          bill_to_name,
          net_amount,
          receipt_text,
      )
    except Exception as exc:
      toast("error", friendly_db_error(exc))
      return
    toast("loading", "Printing receipt…")
    printed, warnings = await run.io_bound(
        print_receipt_server, dict(self.config), receipt_text, bill_no
    )
    for w in warnings:
      toast("warn", w)
    if not printed:
      browser_print(receipt_text, f"Tax Invoice {bill_no}")
    self.cart_items.clear()
    self.bill_to_val = ""
    self.qr_panel_visible = False
    self._show_billing_success(bill_no, receipt_text)
    toast("ok", "Completed — bill saved and sent to print.")
  def _show_billing_success(self, bill_no, receipt_text):
    self.panel_host.clear()
    self.bill_to_in = self.pay_select = self.tender_in = self.table = (
        self.preview
    ) = None
    self.lbl_net_m = None
    with self.panel_host:
      with div("panel-in"):
        with card("", "padding:16px 18px"):
          div("", "height:4px;background:#0f766e;margin-bottom:10px")
          lbl(
              "✓  Completed",
              style="font-size:17px;font-weight:700;color:#0f766e;text-align:center",
          )
          lbl(
              "Bill Generated & Printed!",
              style="font-size:14px;font-weight:700;color:#0f766e;text-align:center",
          )
          lbl(
              f"Bill No: {bill_no}",
              style="font-size:12px;font-weight:700;color:#64748b;text-align:center;margin:2px 0 8px",
          )
          lbl(receipt_text, "paper", "max-height:55vh")
          with div(
              "",
              "display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px",
          ):
            pill(
                "Print Again",
                lambda: browser_print(receipt_text, f"Tax Invoice {bill_no}"),
                "frost",
                "pill-block",
                "min-height:38px",
            )
            pill(
                "Done / New Sale",
                lambda: self.show_panel("billing"),
                "accent",
                "pill-block",
                "min-height:38px;font-size:13px",
            )
  # --- history ---
  async def _render_history(self, host):
    records = await run.io_bound(db_history, self.user_id)
    rows = [
        {
            "id": n,
            "bill_no": r[0],
            "dt": r[1],
            "cust": r[2] or "N/A",
            "net": f"{r[3]:.2f}",
            "receipt": r[4],
        }
        for n, r in enumerate(records)
    ]
    cols = [
        {
            "name": "bill_no",
            "label": "Bill No",
            "field": "bill_no",
            "align": "center",
        },
        {
            "name": "dt",
            "label": "Date & Time",
            "field": "dt",
            "align": "center",
        },
        {"name": "cust", "label": "Customer", "field": "cust", "align": "left"},
        {"name": "net", "label": "Net Amount", "field": "net", "align": "right"},
    ]
    with host:
      self._back_btn()
      with card("", "padding:12px"):
        detail = None
        def on_select(e):
          sel = e.selection
          detail.set_text(sel[0]["receipt"] if sel else "")
        ui.table(
            columns=cols,
            rows=rows,
            row_key="id",
            selection="single",
            pagination=8,
            on_select=on_select,
        ).classes("snap-table").props("flat dense")
        section_title("Receipt Details", 12)
        detail = lbl("", "paper", "height:300px")
  # --- store ---
  async def _render_store(self, host):
    form = self._form_card(host, 640)
    entries = {}
    with form:
      for label, key in [
          ("Store Name (Required)", "store_name"),
          ("Store Address", "store_address"),
          ("VAT No", "vat_no"),
          ("Store PAN No", "store_pan"),
          ("Terminal ID", "terminal"),
      ]:
        field_label(label)
        entries[key] = make_input(self.config[key])
      field_label("Mobile Banking QR Image")
      with div("", "display:flex;gap:8px;align-items:center;flex-wrap:wrap"):
        qr_in = make_input(self.config["store_qr_info"])
        upload_button(qr_in)
      async def save():
        name = (entries["store_name"].value or "").strip().upper()
        if not name:
          ui.notify("Store Name is required.", type="negative")
          return
        toast("loading", "Saving store information…")
        try:
          await run.io_bound(
              db_exec,
              "UPDATE store_info SET store_name=%s, store_address=%s,"
              " vat_no=%s, store_pan=%s, store_qr_info=%s, terminal_id=%s"
              " WHERE user_id=%s",
              (
                  name,
                  (entries["store_address"].value or "").strip().upper(),
                  (entries["vat_no"].value or "").strip().upper(),
                  (entries["store_pan"].value or "").strip(),
                  (qr_in.value or "").strip(),
                  (entries["terminal"].value or "").strip().upper(),
                  self.user_id,
              ),
          )
          await self.reload_config()
        except Exception as exc:
          toast("error", friendly_db_error(exc))
          return
        await self.show_panel("home")
        toast("ok", "Completed — store information updated.")
      pill(
          "Save Store Info",
          save,
          "accent",
          "pill-block",
          "margin-top:16px;min-height:38px;font-size:13px",
      )
  # --- cashier ---
  async def _render_cashier(self, host):
    form = self._form_card(host, 520)
    with form:
      field_label("Cashier Name")
      name_in = make_input(self.config["cashier"])
      field_label("Discount (%)")
      disc_in = make_input(str(self.config["discount_pct"]))
      async def save():
        name = (name_in.value or "").strip().upper()
        try:
          disc = float((disc_in.value or "").strip() or 0.0)
        except ValueError:
          ui.notify("Invalid discount percentage.", type="negative")
          return
        if not name:
          ui.notify("Cashier Name is required.", type="negative")
          return
        toast("loading", "Saving cashier information…")
        try:
          await run.io_bound(
              db_exec,
              "UPDATE cashier_info SET cashier_name=%s, discount_pct=%s WHERE"
              " user_id=%s",
              (name, disc, self.user_id),
          )
          await self.reload_config()
        except Exception as exc:
          toast("error", friendly_db_error(exc))
          return
        await self.show_panel("home")
        toast("ok", "Completed — cashier information updated.")
      pill(
          "Save Cashier Info",
          save,
          "accent",
          "pill-block",
          "margin-top:16px;min-height:38px;font-size:13px",
      )
  # --- printer ---
  async def _render_printer(self, host):
    form = self._form_card(host, 560)
    with form:
      field_label("Connection Type")
      mode_sel = (
          ui.select(
              [
                  "Windows / USB",
                  "Network / Wi-Fi (IP:Port)",
                  "Bluetooth (COM Port)",
              ],
              value=self.config["print_mode"],
          )
          .props("outlined dense hide-bottom-space")
          .classes("snap-input")
      )
      field_label("Printer Target")
      target_in = make_input(self.config["printer_target"])
      lbl(
          "Examples: POS-58 | 192.168.1.100:9100 | COM3",
          style="font-size:11px;color:#64748b;margin-top:6px",
      )
      lbl(
          "Printers connect to the computer running SnapBill. If none is"
          " reachable, the browser print dialog opens instead.",
          style="font-size:11px;color:#64748b;margin-top:4px",
      )
      async def save():
        toast("loading", "Saving printer settings…")
        try:
          await run.io_bound(
              db_exec,
              "UPDATE printer_settings SET print_mode=%s, printer_target=%s"
              " WHERE user_id=%s",
              (
                  mode_sel.value,
                  (target_in.value or "").strip(),
                  self.user_id,
              ),
          )
          await self.reload_config()
        except Exception as exc:
          toast("error", friendly_db_error(exc))
          return
        await self.show_panel("home")
        toast("ok", "Completed — printer settings updated.")
      pill(
          "Save Printer Settings",
          save,
          "accent",
          "pill-block",
          "margin-top:16px;min-height:38px;font-size:13px",
      )
  # --- accounts ---
  async def _render_accounts(self, host):
    form = self._form_card(host, 520)
    with form:
      lbl(f"Signed in as: {self.username}", style="font-size:14px;font-weight:700")
      div("accent-line", "margin-bottom:10px")
      field_label("Current Password")
      cur = make_input(password=True)
      field_label("New Password")
      new = make_input(password=True)
      field_label("Confirm New Password")
      conf = make_input(password=True)
      async def update_pw():
        cp, np_, cf = (
            (cur.value or "").strip(),
            (new.value or "").strip(),
            (conf.value or "").strip(),
        )
        if not cp or not np_ or not cf:
          ui.notify("Fill all password fields.", type="negative")
          return
        if np_ != cf:
          ui.notify("Passwords do not match.", type="negative")
          return
        toast("loading", "Updating password…")
        try:
          changed = await run.io_bound(
              db_change_password, self.user_id, cp, np_
          )
        except Exception as exc:
          toast("error", friendly_db_error(exc))
          return
        if changed:
          await self.show_panel("home")
          toast("ok", "Completed — password changed.")
        else:
          toast("error", "Current password is wrong.")
      pill(
          "Update Password",
          update_pw,
          "primary",
          "pill-block",
          "margin-top:14px;min-height:36px",
      )
      pill(
          "Log Out",
          self.logout,
          "danger",
          "pill-block",
          "margin-top:8px;min-height:36px",
      )
  # --- offline ---
  async def _retry_offline(self):
    target = self.offline_target or "home"
    toast("loading", "Reconnecting to database…")
    try:
      await self.reload_config()
      await run.io_bound(ensure_db_ready, True)
    except Exception as exc:
      self.offline_error = friendly_db_error(exc)
      toast("error", self.offline_error)
      return
    self.offline_error = None
    self.active_screen = target if target != "offline" else "home"
    await self.refresh_ui_state()
    toast("ok", "Completed — reconnected to the database.")
  async def _render_offline(self, host):
    form = self._form_card(host, 640, back=False)
    with form:
      div("", "height:4px;background:#991b1b;margin-bottom:12px")
      lbl(
          "⚠  Can't reach the database",
          style="font-size:18px;font-weight:700;color:#991b1b",
      )
      lbl(
          self.offline_error or "The database could not be reached.",
          style="font-size:14px;margin:8px 0 10px",
      )
      for hint in (
          "•  Check that this computer is online",
          "•  Make sure the Supabase project is active (not paused)",
          (
              "•  Set the DATABASE_URL environment variable to your Supabase"
              " pooler connection string"
          ),
      ):
        lbl(hint, style="font-size:12px;color:#64748b;margin:2px 0")
      pill(
          "Retry Connection",
          self._retry_offline,
          "accent",
          "pill-block",
          "margin-top:16px;min-height:38px;font-size:13px",
      )
  # --- logout ---
  async def logout(self):
    if await confirm("Log out of your current session?", "Logout"):
      rem_token = app.storage.user.get("remember_token")
      try:
        if rem_token:
          await run.io_bound(db_delete_remember_token, rem_token)
        await ui.run_javascript(
            "localStorage.removeItem('snapbill_remember_token')"
        )
      except Exception:
        pass
      app.storage.user.clear()
      ui.navigate.to("/")
@ui.page("/app")
async def app_page():
  inject_css()
  user_id = app.storage.user.get("user_id")
  username = app.storage.user.get("username")
  if not user_id:
    ui.navigate.to("/")
    return
  ui.page_title(f"SnapBill — {username}")
  loader, loader_timer = show_login_loading_overlay(
      "SnapBill POS — Opening your workspace"
  )
  root = div("sb-root")
  dialogs = div()
  pos = POSApp(user_id, username, root, dialogs)
  try:
    await ui.context.client.connected()
    await pos.start()
  finally:
    hide_login_loading_overlay(loader, loader_timer)
def _get_storage_secret():
  env = os.environ.get("SNAPBILL_SECRET")
  if env:
    return env
  path = os.path.join(BASE_DIR, ".snapbill_secret")
  try:
    if os.path.isfile(path):
      with open(path, "r", encoding="utf-8") as fh:
        value = fh.read().strip()
        if value:
          return value
    value = secrets.token_hex(32)
    with open(path, "w", encoding="utf-8") as fh:
      fh.write(value)
    return value
  except Exception:
    return secrets.token_hex(32)
# --- admin web status ---
ADMIN = "admin"  # exact, case-sensitive username
ONLINE = {}  # browser tab id -> details (kept in memory)
STARTED = time.time()
def online_now():
  limit = time.time() - 30
  for key in [k for k, v in ONLINE.items() if v["seen"] < limit]:
    ONLINE.pop(key, None)
  return list(ONLINE.values())
def ago(seconds):
  m = int(seconds // 60)
  return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"
def install(m):
  """m is the running app module."""
  base_app = m.POSApp
  base_load = m.db_load_config
  base_create = m.db_create_account
  def load_config(user_id):
    config = base_load(user_id)
    config["is_admin"] = config.get("_username") == ADMIN
    return config
  def create_account(username, password):
    if username.lower() == ADMIN:  # block look-alikes such as "Admin"
      return "exists"
    return base_create(username, password)
  def stats(user_id):
    conn = m.get_db_connection()
    try:
      cur = conn.cursor()
      cur.execute("SELECT username FROM users WHERE id = %s", (user_id,))
      row = cur.fetchone()
      if not row or row[0] != ADMIN:
        return None
      today = datetime.now().strftime("%Y-%m-%d") + "%"
      start = time.time()
      cur.execute(
          "SELECT (SELECT COUNT(*) FROM users),"
          " (SELECT COUNT(*) FROM users WHERE created_at LIKE %s),"
          " COUNT(*), COALESCE(SUM(net_amount), 0),"
          " COUNT(CASE WHEN date_time LIKE %s THEN 1 END),"
          " COALESCE(SUM(CASE WHEN date_time LIKE %s THEN net_amount END), 0)"
          " FROM bills",
          (today, today, today),
      )
      totals = cur.fetchone()
      cur.execute(
          "SELECT u.username, u.created_at, COUNT(b.id), MAX(b.date_time)"
          " FROM users u LEFT JOIN bills b ON b.user_id = u.id"
          " GROUP BY u.id, u.username, u.created_at ORDER BY u.id"
      )
      users = cur.fetchall()
    finally:
      conn.close()
    return totals, users, int((time.time() - start) * 1000)
  def table(columns, rows):
    cols = [
        {"name": c, "label": c, "field": c, "align": "left"} for c in columns
    ]
    return (
        ui.table(columns=cols, rows=rows, pagination=10)
        .classes("snap-table")
        .props("flat dense")
    )
  def tile(title):
    with m.card("card-tint"):
      m.lbl(title, style="font-size:12px;color:#64748b;font-weight:700")
      return m.lbl("…", style="font-size:22px;font-weight:800")
  class StatusApp(base_app):
    async def start(self):
      client = ui.context.client
      agent = client.request.headers.get("user-agent", "")
      device = "Phone" if m._MOBILE_UA.search(agent) else "Computer"
      since = time.time()
      def beat():
        if getattr(client, "has_socket_connection", True):
          ONLINE[client.id] = {
              "user": self.username,
              "device": device,
              "since": since,
              "screen": m.TITLES.get(self.active_screen, "Home"),
              "seen": time.time(),
          }
      beat()
      ui.timer(5, beat)
      await super().start()
      beat()
    def build_shell(self, plan_status):
      rail, dock = m.RAIL_ITEMS, m.DOCK_ITEMS
      if self.config.get("is_admin"):
        m.RAIL_ITEMS = rail + [("Web Status", "status")]
        m.DOCK_ITEMS = dock + [("Status", "status")]
      try:
        super().build_shell(plan_status)
      finally:
        m.RAIL_ITEMS, m.DOCK_ITEMS = rail, dock
    def _panel_renderers(self):
      renderers = super()._panel_renderers()
      renderers["status"] = self._render_status
      return renderers
    async def _render_home(self, host):
      if self.active_screen == "status":
        await self._render_status(host)
      else:
        await super()._render_home(host)
    async def _render_status(self, host):
      data = await run.io_bound(stats, self.user_id)
      with host:
        self._back_btn()
        if data is None:
          m.lbl("Only the admin can view this page.")
          return
        with m.div(
            "",
            "display:grid;gap:8px;margin-bottom:12px;"
            "grid-template-columns:repeat(auto-fit,minmax(150px,1fr))",
        ):
          people = tile("People online")
          tabs = tile("Open screens")
          accounts = tile("Accounts (new today)")
          today = tile("Bills today")
          sales = tile("Sales today, all stores")
          total = tile("All-time bills / sales")
          database = tile("Database")
          uptime = tile("Server running")
        with m.card():
          m.section_title("Online now")
          online = table(["User", "Device", "Screen", "Connected"], [])
        with m.card("", "margin-top:12px"):
          m.section_title("All accounts")
          everyone = table(["User", "Joined", "Bills", "Last bill"], [])
        def live():
          now = online_now()
          people.set_text(str(len({v["user"] for v in now})))
          tabs.set_text(str(len(now)))
          uptime.set_text(ago(time.time() - STARTED))
          online.rows = [
              {
                  "id": n,
                  "User": v["user"],
                  "Device": v["device"],
                  "Screen": v["screen"],
                  "Connected": ago(time.time() - v["since"]),
              }
              for n, v in enumerate(now)
          ]
          online.update()
        def show(result):
          (
              (users_n, new_n, bills_n, sum_all, bills_today, sum_today),
              users,
              ms,
          ) = result
          accounts.set_text(f"{users_n} (+{new_n})")
          today.set_text(str(bills_today))
          sales.set_text(f"{float(sum_today):,.2f}")
          total.set_text(f"{bills_n} / {float(sum_all):,.2f}")
          database.set_text(f"Online, {ms} ms")
          everyone.rows = [
              {
                  "id": n,
                  "User": u[0],
                  "Joined": u[1] or "-",
                  "Bills": u[2],
                  "Last bill": u[3] or "Never",
              }
              for n, u in enumerate(users)
          ]
          everyone.update()
        async def refresh():
          try:
            result = await run.io_bound(stats, self.user_id)
          except Exception as exc:
            database.set_text("Not reachable")
            m.toast("error", m.friendly_db_error(exc))
            return
          if result:
            show(result)
        show(data)
        live()
        ui.timer(5, live)
        ui.timer(30, refresh)
  m.TITLES["status"] = "Web Status"
  m.NAV_ICONS["status"] = "monitoring"
  m.db_load_config = load_config
  m.db_create_account = create_account
  m.POSApp = StatusApp
install(sys.modules[__name__])
# --- end of web status ---
if __name__ in {"__main__", "__mp_main__"}:
  _is_render = bool(os.environ.get("RENDER"))
  ui.run(
      title="SnapBill POS",
      favicon=LOGO_PATH or "🧾",
      port=int(os.environ.get("PORT", "8080")),
      storage_secret=_get_storage_secret(),
      reload=False,
      show=not _is_render,
      reconnect_timeout=30,
  )