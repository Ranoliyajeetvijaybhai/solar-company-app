cat << 'EOF' > app.py
import csv
import io
import sqlite3
import time
import requests
from datetime import datetime, date
from flask import Flask, render_template, jsonify, request, session

app = Flask(__name__)
app.secret_key = "voltmind_solar_secret_key_change_me"

DB_FILE = "solar_company.db"

WEATHER_CACHE = {}
CACHE_TTL_SECONDS = 600  # 10 minutes cache so 5s refresh stays fast


def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL -- 'admin' or 'customer'
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS plants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plant_name TEXT NOT NULL,
            plant_type TEXT NOT NULL, -- 'Residential' or 'Industrial'
            capacity_kw REAL NOT NULL,
            tariff_per_kwh REAL DEFAULT 7.5,
            lat REAL DEFAULT 21.27,
            lon REAL DEFAULT 72.95,
            inverter_sn TEXT UNIQUE,
            last_cleaned TEXT,
            last_maintenance TEXT,
            fault_code TEXT DEFAULT 'OK',
            live_power_kw REAL DEFAULT 0,
            actual_today_kwh REAL DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
    """)

    # Safely add new columns if upgrading an existing DB
    existing_cols = [r["name"] for r in cur.execute("PRAGMA table_info(plants)").fetchall()]
    if "last_maintenance" not in existing_cols:
        cur.execute("ALTER TABLE plants ADD COLUMN last_maintenance TEXT")
    if "fault_code" not in existing_cols:
        cur.execute("ALTER TABLE plants ADD COLUMN fault_code TEXT DEFAULT 'OK'")

    cur.execute("SELECT COUNT(*) as c FROM users")
    if cur.fetchone()["c"] == 0:
        today = date.today().isoformat()
        cur.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, ?)",
            ("Company Admin", "admin", "admin123", "admin")
        )
        cur.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, ?)",
            ("Jeet Patel (Home)", "9876543210", "1234", "customer")
        )
        home_uid = cur.lastrowid
        cur.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, tariff_per_kwh, lat, lon, inverter_sn, last_cleaned, last_maintenance, fault_code, live_power_kw, actual_today_kwh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (home_uid, "Kamrej Rooftop", "Residential", 5.0, 7.5, 21.27, 72.95, "INV-RES-101", today, today, "OK", 0.0, 0.0))

        cur.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, ?)",
            ("Shreeji Textile Factory", "9999988888", "1234", "customer")
        )
        ind_uid = cur.lastrowid
        cur.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, tariff_per_kwh, lat, lon, inverter_sn, last_cleaned, last_maintenance, fault_code, live_power_kw, actual_today_kwh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ind_uid, "Surat GIDC Shed-A", "Industrial", 50.0, 9.2, 21.22, 72.88, "INV-IND-501", "2026-12-15", "2026-06-01", "OK", 0.0, 0.0))

    conn.commit()
    conn.close()


def get_weather(lat, lon):
    key = f"{round(lat, 2)}_{round(lon, 2)}"
    now = time.time()
    if key in WEATHER_CACHE and (now - WEATHER_CACHE[key]["ts"]) < CACHE_TTL_SECONDS:
        return WEATHER_CACHE[key]["data"]

    weather_url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}"
        f"&daily=shortwave_radiation_sum,temperature_2m_max"
        f"&timezone=Asia%2FKolkata&forecast_days=1"
    )
    aq_url = (
        f"https://air-quality-api.open-meteo.com/v1/air-quality?"
        f"latitude={lat}&longitude={lon}"
        f"&current=pm10&timezone=Asia%2FKolkata"
    )

    try:
        w = requests.get(weather_url, timeout=8).json()
        rad_mj = w["daily"]["shortwave_radiation_sum"][0] or 18.0
        peak_sun_hours = rad_mj / 3.6
        max_temp = w["daily"]["temperature_2m_max"][0] or 31.0
    except Exception:
        peak_sun_hours = 4.5
        max_temp = 31.0

    try:
        aq = requests.get(aq_url, timeout=8).json()
        pm10 = aq.get("current", {}).get("pm10", 55.0) or 55.0
    except Exception:
        pm10 = 55.0

    data = {"peak_sun_hours": peak_sun_hours, "max_temp": max_temp, "pm10": pm10}
    WEATHER_CACHE[key] = {"ts": now, "data": data}
    return data


def build_plant_metrics(plant_row):
    w = get_weather(plant_row["lat"], plant_row["lon"])
    cap = float(plant_row["capacity_kw"])
    tariff = float(plant_row["tariff_per_kwh"])

    # --- Days Since Cleaning ---
    try:
        last_clean_dt = date.fromisoformat(plant_row["last_cleaned"] or date.today().isoformat())
    except ValueError:
        last_clean_dt = date.today()
    days_since_cleaned = max(0, (date.today() - last_clean_dt).days)

    # --- Days Since Maintenance ---
    last_maint_val = plant_row["last_maintenance"] if "last_maintenance" in plant_row.keys() else None
    try:
        last_maint_dt = date.fromisoformat(last_maint_val or date.today().isoformat())
    except ValueError:
        last_maint_dt = date.today()
    days_since_maint = max(0, (date.today() - last_maint_dt).days)

    # --- Energy Calculations ---
    ideal_kwh = cap * w["peak_sun_hours"]
    temp_loss_factor = min(0.20, max(0.0, w["max_temp"] - 25.0) * 0.004)
    dust_mult = 1.4 if w["pm10"] > 80 else (1.15 if w["pm10"] > 50 else 1.0)
    soiling_loss_factor = min(0.28, (days_since_cleaned * 0.008) * dust_mult)

    expected_kwh = ideal_kwh * (1.0 - min(0.55, 0.14 + temp_loss_factor + soiling_loss_factor))
    temp_loss_kwh = ideal_kwh * temp_loss_factor
    dust_loss_kwh = ideal_kwh * soiling_loss_factor

    actual_kwh = float(plant_row["actual_today_kwh"] or 0)
    live_kw = float(plant_row["live_power_kw"] or 0)
    is_live_data = actual_kwh > 0
    gen_kwh = actual_kwh if is_live_data else expected_kwh
    wasted_kwh = temp_loss_kwh + dust_loss_kwh

    # --- 1. Fault Detection ---
    fault_code = str(plant_row["fault_code"] if "fault_code" in plant_row.keys() else "OK").strip()
    now_hour = datetime.now().hour
    fault_alert = False
    fault_reason = "No fault detected. System operating normally."

    if fault_code and fault_code.upper() not in ("OK", "NONE", "0", ""):
        fault_alert = True
        fault_reason = f"Inverter Fault Code: {fault_code}. Check inverter display or call engineer."
    elif is_live_data and 10 <= now_hour <= 16 and live_kw <= 0:
        fault_alert = True
        fault_reason = "Zero live generation during daytime — check Grid, MCB, or Inverter."
    elif is_live_data and expected_kwh > 0 and actual_kwh < expected_kwh * 0.60:
        fault_alert = True
        fault_reason = "Severe drop (>40% below expected) — possible string/wiring fault or heavy shading."

    # --- 2. Auto Clean Alert ---
    clean_alert = (
        days_since_cleaned >= 12
        or soiling_loss_factor >= 0.10
        or (w["pm10"] > 100 and days_since_cleaned >= 7)
        or (is_live_data and expected_kwh > 0 and actual_kwh < expected_kwh * 0.85)
    )
    reasons = []
    if days_since_cleaned >= 12:
        reasons.append(f"{days_since_cleaned} days since last wash")
    if soiling_loss_factor >= 0.10:
        reasons.append(f"~{round(soiling_loss_factor * 100)}% dust loss")
    if w["pm10"] > 100:
        reasons.append(f"High PM10 ({round(w['pm10'])})")
    if is_live_data and actual_kwh < expected_kwh * 0.85:
        reasons.append("Actual output below expected")
    alert_reason = (
        "Clean panels recommended: " + ", ".join(reasons) + "."
        if clean_alert
        else "Panels are clean and performing near expected efficiency."
    )

    # --- 3. Maintenance Alert (every 180 days) ---
    maint_interval = 180
    maint_alert = days_since_maint >= maint_interval
    maint_reason = (
        f"Service due ({days_since_maint} days since last maintenance). Check earthing, wiring & inverter."
        if maint_alert
        else f"Next scheduled service in {max(0, maint_interval - days_since_maint)} days."
    )

    return {
        "id": plant_row["id"],
        "plant_name": plant_row["plant_name"],
        "plant_type": plant_row["plant_type"],
        "inverter_sn": plant_row["inverter_sn"] or "N/A",
        "capacity_kw": cap,
        "generated_kwh": round(gen_kwh, 2),
        "expected_kwh": round(expected_kwh, 2),
        "wasted_kwh": round(wasted_kwh, 2),
        "temp_loss_kwh": round(temp_loss_kwh, 2),
        "dust_loss_kwh": round(dust_loss_kwh, 2),
        "savings_inr": round(gen_kwh * tariff, 2),
        "loss_inr": round(wasted_kwh * tariff, 2),
        "live_power_kw": round(live_kw, 2),
        "is_live_data": is_live_data,
        "max_temp": round(w["max_temp"], 1),
        "pm10": round(w["pm10"], 1),
        "sun_hours": round(w["peak_sun_hours"], 2),
        "days_since_cleaned": days_since_cleaned,
        "last_cleaned": plant_row["last_cleaned"] or date.today().isoformat(),
        "clean_alert": clean_alert,
        "alert_reason": alert_reason,
        "fault_code": fault_code or "OK",
        "fault_alert": fault_alert,
        "fault_reason": fault_reason,
        "days_since_maint": days_since_maint,
        "last_maintenance": last_maint_val or date.today().isoformat(),
        "maint_alert": maint_alert,
        "maint_reason": maint_reason,
    }


@app.route("/ping")
def ping():
    return "OK", 200


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/login", methods=["POST"])
def login():
    body = request.get_json() or {}
    phone = str(body.get("phone", "")).strip()
    password = str(body.get("password", "")).strip()

    conn = get_db()
    user = conn.execute(
        "SELECT id, name, phone, role FROM users WHERE phone = ? AND password = ?",
        (phone, password)
    ).fetchone()
    conn.close()

    if not user:
        return jsonify({"error": "Invalid mobile/username or password"}), 401

    session["user_id"] = user["id"]
    session["name"] = user["name"]
    session["role"] = user["role"]
    return jsonify({"status": "ok", "user": dict(user)})


@app.route("/api/register", methods=["POST"])
def register():
    body = request.get_json() or {}
    name = str(body.get("name", "")).strip()
    phone = str(body.get("phone", "")).strip()
    password = str(body.get("password", "")).strip()
    plant_name = str(body.get("plant_name", "My Solar Plant")).strip()
    plant_type = str(body.get("plant_type", "Residential")).strip()
    capacity_kw = float(body.get("capacity_kw", 5.0) or 5.0)
    inverter_sn = str(body.get("inverter_sn", "")).strip() or f"INV-{phone[-4:]}"

    if not name or not phone or not password:
        return jsonify({"error": "Name, Mobile, and Password are required"}), 400

    today = date.today().isoformat()
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, 'customer')",
            (name, phone, password)
        )
        uid = cur.lastrowid
        conn.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, inverter_sn, last_cleaned, last_maintenance, fault_code)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'OK')
        """, (uid, plant_name, plant_type, capacity_kw, inverter_sn, today, today))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Mobile number or Inverter SN already registered"}), 400

    conn.close()
    session["user_id"] = uid
    session["name"] = name
    session["role"] = "customer"
    return jsonify({"status": "ok"})


@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"status": "ok"})


@app.route("/api/dashboard")
def dashboard():
    if "user_id" not in session:
        return jsonify({"logged_in": False}), 401

    conn = get_db()
    role = session["role"]
    user_id = session["user_id"]

    if role == "admin":
        rows = conn.execute("""
            SELECT p.*, u.name as owner_name, u.phone as owner_phone
            FROM plants p JOIN users u ON p.user_id = u.id
            ORDER BY p.id DESC
        """).fetchall()
    else:
        rows = conn.execute("""
            SELECT p.*, u.name as owner_name, u.phone as owner_phone
            FROM plants p JOIN users u ON p.user_id = u.id
            WHERE p.user_id = ?
        """, (user_id,)).fetchall()
    conn.close()

    plants = []
    for r in rows:
        m = build_plant_metrics(r)
        m["owner_name"] = r["owner_name"]
        m["owner_phone"] = r["owner_phone"]
        plants.append(m)

    return jsonify({
        "logged_in": True,
        "updated_at": datetime.now().strftime("%I:%M:%S %p"),
        "user": {"name": session["name"], "role": role},
        "plants": plants
    })


@app.route("/api/mark_cleaned/<int:plant_id>", methods=["POST"])
def mark_cleaned(plant_id):
    if "user_id" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db()
    conn.execute("UPDATE plants SET last_cleaned = ? WHERE id = ?", (date.today().isoformat(), plant_id))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/api/mark_serviced/<int:plant_id>", methods=["POST"])
def mark_serviced(plant_id):
    if "user_id" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db()
    conn.execute(
        "UPDATE plants SET last_maintenance = ?, fault_code = 'OK' WHERE id = ?",
        (date.today().isoformat(), plant_id)
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/api/push_reading", methods=["POST"])
def push_reading():
    """
    Real Inverter / IoT endpoint.
    Optional fault_code: e.g. "E01 Grid Fault" or "OK"
    """
    body = request.get_json() or {}
    sn = str(body.get("inverter_sn", "")).strip()
    if not sn:
        return jsonify({"error": "inverter_sn is required"}), 400

    live_kw = float(body.get("live_power_kw", 0) or 0)
    today_kwh = float(body.get("actual_today_kwh", 0) or 0)
    fault_code = str(body.get("fault_code", "OK")).strip()

    conn = get_db()
    existing = conn.execute("SELECT id FROM plants WHERE inverter_sn = ?", (sn,)).fetchone()

    if existing:
        conn.execute(
            "UPDATE plants SET live_power_kw = ?, actual_today_kwh = ?, fault_code = ? WHERE inverter_sn = ?",
            (live_kw, today_kwh, fault_code, sn)
        )
        status = "updated"
    else:
        today = date.today().isoformat()
        cust_name = str(body.get("customer_name", f"Customer {sn}")).strip()
        phone = str(body.get("phone", sn)).strip()
        cap_kw = float(body.get("capacity_kw", 5.0) or 5.0)
        p_type = str(body.get("plant_type", "Residential")).strip()

        conn.execute(
            "INSERT OR IGNORE INTO users (name, phone, password, role) VALUES (?, ?, '1234', 'customer')",
            (cust_name, phone)
        )
        user = conn.execute("SELECT id FROM users WHERE phone = ?", (phone,)).fetchone()
        conn.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, inverter_sn, last_cleaned, last_maintenance, fault_code, live_power_kw, actual_today_kwh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user["id"], f"{cust_name} Plant", p_type, cap_kw, sn, today, today, fault_code, live_kw, today_kwh))
        status = "auto_created"

    conn.commit()
    conn.close()
    return jsonify({"status": status, "inverter_sn": sn})


@app.route("/api/upload_csv", methods=["POST"])
def upload_csv():
    if session.get("role") != "admin":
        return jsonify({"error": "Admin only"}), 403

    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No CSV file uploaded"}), 400

    stream = io.StringIO(file.stream.read().decode("utf-8"), newline=None)
    reader = csv.DictReader(stream)

    today = date.today().isoformat()
    conn = get_db()
    added = 0
    for row in reader:
        phone = str(row.get("phone", "")).strip()
        if not phone:
            continue
        try:
            cur = conn.execute(
                "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, 'customer')",
                (str(row.get("name", "Customer")).strip(), phone, str(row.get("password", "1234")).strip())
            )
            uid = cur.lastrowid
            conn.execute("""
                INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, inverter_sn, last_cleaned, last_maintenance, fault_code)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'OK')
            """, (
                uid,
                str(row.get("plant_name", "Rooftop Plant")).strip(),
                str(row.get("plant_type", "Residential")).strip(),
                float(row.get("capacity_kw", 5.0) or 5.0),
                str(row.get("inverter_sn", f"INV-{uid}")).strip(),
                today,
                today
            ))
            added += 1
        except sqlite3.IntegrityError:
            continue

    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "added": added})


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=5000, debug=False)
EOF
cat << 'EOF' > app.py
import csv
import io
import sqlite3
import time
import requests
from datetime import datetime, date
from flask import Flask, render_template, jsonify, request, session

app = Flask(__name__)
app.secret_key = "voltmind_solar_secret_key_change_me"

DB_FILE = "solar_company.db"

WEATHER_CACHE = {}
CACHE_TTL_SECONDS = 600  # 10 minutes cache so 5s refresh stays fast


def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL -- 'admin' or 'customer'
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS plants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            plant_name TEXT NOT NULL,
            plant_type TEXT NOT NULL, -- 'Residential' or 'Industrial'
            capacity_kw REAL NOT NULL,
            tariff_per_kwh REAL DEFAULT 7.5,
            lat REAL DEFAULT 21.27,
            lon REAL DEFAULT 72.95,
            inverter_sn TEXT UNIQUE,
            last_cleaned TEXT,
            last_maintenance TEXT,
            fault_code TEXT DEFAULT 'OK',
            live_power_kw REAL DEFAULT 0,
            actual_today_kwh REAL DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
    """)

    # Safely add new columns if upgrading an existing DB
    existing_cols = [r["name"] for r in cur.execute("PRAGMA table_info(plants)").fetchall()]
    if "last_maintenance" not in existing_cols:
        cur.execute("ALTER TABLE plants ADD COLUMN last_maintenance TEXT")
    if "fault_code" not in existing_cols:
        cur.execute("ALTER TABLE plants ADD COLUMN fault_code TEXT DEFAULT 'OK'")

    cur.execute("SELECT COUNT(*) as c FROM users")
    if cur.fetchone()["c"] == 0:
        today = date.today().isoformat()
        cur.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, ?)",
            ("Company Admin", "admin", "admin123", "admin")
        )
        cur.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, ?)",
            ("Jeet Patel (Home)", "9876543210", "1234", "customer")
        )
        home_uid = cur.lastrowid
        cur.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, tariff_per_kwh, lat, lon, inverter_sn, last_cleaned, last_maintenance, fault_code, live_power_kw, actual_today_kwh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (home_uid, "Kamrej Rooftop", "Residential", 5.0, 7.5, 21.27, 72.95, "INV-RES-101", today, today, "OK", 0.0, 0.0))

        cur.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, ?)",
            ("Shreeji Textile Factory", "9999988888", "1234", "customer")
        )
        ind_uid = cur.lastrowid
        cur.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, tariff_per_kwh, lat, lon, inverter_sn, last_cleaned, last_maintenance, fault_code, live_power_kw, actual_today_kwh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ind_uid, "Surat GIDC Shed-A", "Industrial", 50.0, 9.2, 21.22, 72.88, "INV-IND-501", "2026-12-15", "2026-06-01", "OK", 0.0, 0.0))

    conn.commit()
    conn.close()


def get_weather(lat, lon):
    key = f"{round(lat, 2)}_{round(lon, 2)}"
    now = time.time()
    if key in WEATHER_CACHE and (now - WEATHER_CACHE[key]["ts"]) < CACHE_TTL_SECONDS:
        return WEATHER_CACHE[key]["data"]

    weather_url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}"
        f"&daily=shortwave_radiation_sum,temperature_2m_max"
        f"&timezone=Asia%2FKolkata&forecast_days=1"
    )
    aq_url = (
        f"https://air-quality-api.open-meteo.com/v1/air-quality?"
        f"latitude={lat}&longitude={lon}"
        f"&current=pm10&timezone=Asia%2FKolkata"
    )

    try:
        w = requests.get(weather_url, timeout=8).json()
        rad_mj = w["daily"]["shortwave_radiation_sum"][0] or 18.0
        peak_sun_hours = rad_mj / 3.6
        max_temp = w["daily"]["temperature_2m_max"][0] or 31.0
    except Exception:
        peak_sun_hours = 4.5
        max_temp = 31.0

    try:
        aq = requests.get(aq_url, timeout=8).json()
        pm10 = aq.get("current", {}).get("pm10", 55.0) or 55.0
    except Exception:
        pm10 = 55.0

    data = {"peak_sun_hours": peak_sun_hours, "max_temp": max_temp, "pm10": pm10}
    WEATHER_CACHE[key] = {"ts": now, "data": data}
    return data


def build_plant_metrics(plant_row):
    w = get_weather(plant_row["lat"], plant_row["lon"])
    cap = float(plant_row["capacity_kw"])
    tariff = float(plant_row["tariff_per_kwh"])

    # --- Days Since Cleaning ---
    try:
        last_clean_dt = date.fromisoformat(plant_row["last_cleaned"] or date.today().isoformat())
    except ValueError:
        last_clean_dt = date.today()
    days_since_cleaned = max(0, (date.today() - last_clean_dt).days)

    # --- Days Since Maintenance ---
    last_maint_val = plant_row["last_maintenance"] if "last_maintenance" in plant_row.keys() else None
    try:
        last_maint_dt = date.fromisoformat(last_maint_val or date.today().isoformat())
    except ValueError:
        last_maint_dt = date.today()
    days_since_maint = max(0, (date.today() - last_maint_dt).days)

    # --- Energy Calculations ---
    ideal_kwh = cap * w["peak_sun_hours"]
    temp_loss_factor = min(0.20, max(0.0, w["max_temp"] - 25.0) * 0.004)
    dust_mult = 1.4 if w["pm10"] > 80 else (1.15 if w["pm10"] > 50 else 1.0)
    soiling_loss_factor = min(0.28, (days_since_cleaned * 0.008) * dust_mult)

    expected_kwh = ideal_kwh * (1.0 - min(0.55, 0.14 + temp_loss_factor + soiling_loss_factor))
    temp_loss_kwh = ideal_kwh * temp_loss_factor
    dust_loss_kwh = ideal_kwh * soiling_loss_factor

    actual_kwh = float(plant_row["actual_today_kwh"] or 0)
    live_kw = float(plant_row["live_power_kw"] or 0)
    is_live_data = actual_kwh > 0
    gen_kwh = actual_kwh if is_live_data else expected_kwh
    wasted_kwh = temp_loss_kwh + dust_loss_kwh

    # --- 1. Fault Detection ---
    fault_code = str(plant_row["fault_code"] if "fault_code" in plant_row.keys() else "OK").strip()
    now_hour = datetime.now().hour
    fault_alert = False
    fault_reason = "No fault detected. System operating normally."

    if fault_code and fault_code.upper() not in ("OK", "NONE", "0", ""):
        fault_alert = True
        fault_reason = f"Inverter Fault Code: {fault_code}. Check inverter display or call engineer."
    elif is_live_data and 10 <= now_hour <= 16 and live_kw <= 0:
        fault_alert = True
        fault_reason = "Zero live generation during daytime — check Grid, MCB, or Inverter."
    elif is_live_data and expected_kwh > 0 and actual_kwh < expected_kwh * 0.60:
        fault_alert = True
        fault_reason = "Severe drop (>40% below expected) — possible string/wiring fault or heavy shading."

    # --- 2. Auto Clean Alert ---
    clean_alert = (
        days_since_cleaned >= 12
        or soiling_loss_factor >= 0.10
        or (w["pm10"] > 100 and days_since_cleaned >= 7)
        or (is_live_data and expected_kwh > 0 and actual_kwh < expected_kwh * 0.85)
    )
    reasons = []
    if days_since_cleaned >= 12:
        reasons.append(f"{days_since_cleaned} days since last wash")
    if soiling_loss_factor >= 0.10:
        reasons.append(f"~{round(soiling_loss_factor * 100)}% dust loss")
    if w["pm10"] > 100:
        reasons.append(f"High PM10 ({round(w['pm10'])})")
    if is_live_data and actual_kwh < expected_kwh * 0.85:
        reasons.append("Actual output below expected")
    alert_reason = (
        "Clean panels recommended: " + ", ".join(reasons) + "."
        if clean_alert
        else "Panels are clean and performing near expected efficiency."
    )

    # --- 3. Maintenance Alert (every 180 days) ---
    maint_interval = 180
    maint_alert = days_since_maint >= maint_interval
    maint_reason = (
        f"Service due ({days_since_maint} days since last maintenance). Check earthing, wiring & inverter."
        if maint_alert
        else f"Next scheduled service in {max(0, maint_interval - days_since_maint)} days."
    )

    return {
        "id": plant_row["id"],
        "plant_name": plant_row["plant_name"],
        "plant_type": plant_row["plant_type"],
        "inverter_sn": plant_row["inverter_sn"] or "N/A",
        "capacity_kw": cap,
        "generated_kwh": round(gen_kwh, 2),
        "expected_kwh": round(expected_kwh, 2),
        "wasted_kwh": round(wasted_kwh, 2),
        "temp_loss_kwh": round(temp_loss_kwh, 2),
        "dust_loss_kwh": round(dust_loss_kwh, 2),
        "savings_inr": round(gen_kwh * tariff, 2),
        "loss_inr": round(wasted_kwh * tariff, 2),
        "live_power_kw": round(live_kw, 2),
        "is_live_data": is_live_data,
        "max_temp": round(w["max_temp"], 1),
        "pm10": round(w["pm10"], 1),
        "sun_hours": round(w["peak_sun_hours"], 2),
        "days_since_cleaned": days_since_cleaned,
        "last_cleaned": plant_row["last_cleaned"] or date.today().isoformat(),
        "clean_alert": clean_alert,
        "alert_reason": alert_reason,
        "fault_code": fault_code or "OK",
        "fault_alert": fault_alert,
        "fault_reason": fault_reason,
        "days_since_maint": days_since_maint,
        "last_maintenance": last_maint_val or date.today().isoformat(),
        "maint_alert": maint_alert,
        "maint_reason": maint_reason,
    }


@app.route("/ping")
def ping():
    return "OK", 200


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/login", methods=["POST"])
def login():
    body = request.get_json() or {}
    phone = str(body.get("phone", "")).strip()
    password = str(body.get("password", "")).strip()

    conn = get_db()
    user = conn.execute(
        "SELECT id, name, phone, role FROM users WHERE phone = ? AND password = ?",
        (phone, password)
    ).fetchone()
    conn.close()

    if not user:
        return jsonify({"error": "Invalid mobile/username or password"}), 401

    session["user_id"] = user["id"]
    session["name"] = user["name"]
    session["role"] = user["role"]
    return jsonify({"status": "ok", "user": dict(user)})


@app.route("/api/register", methods=["POST"])
def register():
    body = request.get_json() or {}
    name = str(body.get("name", "")).strip()
    phone = str(body.get("phone", "")).strip()
    password = str(body.get("password", "")).strip()
    plant_name = str(body.get("plant_name", "My Solar Plant")).strip()
    plant_type = str(body.get("plant_type", "Residential")).strip()
    capacity_kw = float(body.get("capacity_kw", 5.0) or 5.0)
    inverter_sn = str(body.get("inverter_sn", "")).strip() or f"INV-{phone[-4:]}"

    if not name or not phone or not password:
        return jsonify({"error": "Name, Mobile, and Password are required"}), 400

    today = date.today().isoformat()
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, 'customer')",
            (name, phone, password)
        )
        uid = cur.lastrowid
        conn.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, inverter_sn, last_cleaned, last_maintenance, fault_code)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'OK')
        """, (uid, plant_name, plant_type, capacity_kw, inverter_sn, today, today))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Mobile number or Inverter SN already registered"}), 400

    conn.close()
    session["user_id"] = uid
    session["name"] = name
    session["role"] = "customer"
    return jsonify({"status": "ok"})


@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"status": "ok"})


@app.route("/api/dashboard")
def dashboard():
    if "user_id" not in session:
        return jsonify({"logged_in": False}), 401

    conn = get_db()
    role = session["role"]
    user_id = session["user_id"]

    if role == "admin":
        rows = conn.execute("""
            SELECT p.*, u.name as owner_name, u.phone as owner_phone
            FROM plants p JOIN users u ON p.user_id = u.id
            ORDER BY p.id DESC
        """).fetchall()
    else:
        rows = conn.execute("""
            SELECT p.*, u.name as owner_name, u.phone as owner_phone
            FROM plants p JOIN users u ON p.user_id = u.id
            WHERE p.user_id = ?
        """, (user_id,)).fetchall()
    conn.close()

    plants = []
    for r in rows:
        m = build_plant_metrics(r)
        m["owner_name"] = r["owner_name"]
        m["owner_phone"] = r["owner_phone"]
        plants.append(m)

    return jsonify({
        "logged_in": True,
        "updated_at": datetime.now().strftime("%I:%M:%S %p"),
        "user": {"name": session["name"], "role": role},
        "plants": plants
    })


@app.route("/api/mark_cleaned/<int:plant_id>", methods=["POST"])
def mark_cleaned(plant_id):
    if "user_id" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db()
    conn.execute("UPDATE plants SET last_cleaned = ? WHERE id = ?", (date.today().isoformat(), plant_id))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/api/mark_serviced/<int:plant_id>", methods=["POST"])
def mark_serviced(plant_id):
    if "user_id" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    conn = get_db()
    conn.execute(
        "UPDATE plants SET last_maintenance = ?, fault_code = 'OK' WHERE id = ?",
        (date.today().isoformat(), plant_id)
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok"})


@app.route("/api/push_reading", methods=["POST"])
def push_reading():
    """
    Real Inverter / IoT endpoint.
    Optional fault_code: e.g. "E01 Grid Fault" or "OK"
    """
    body = request.get_json() or {}
    sn = str(body.get("inverter_sn", "")).strip()
    if not sn:
        return jsonify({"error": "inverter_sn is required"}), 400

    live_kw = float(body.get("live_power_kw", 0) or 0)
    today_kwh = float(body.get("actual_today_kwh", 0) or 0)
    fault_code = str(body.get("fault_code", "OK")).strip()

    conn = get_db()
    existing = conn.execute("SELECT id FROM plants WHERE inverter_sn = ?", (sn,)).fetchone()

    if existing:
        conn.execute(
            "UPDATE plants SET live_power_kw = ?, actual_today_kwh = ?, fault_code = ? WHERE inverter_sn = ?",
            (live_kw, today_kwh, fault_code, sn)
        )
        status = "updated"
    else:
        today = date.today().isoformat()
        cust_name = str(body.get("customer_name", f"Customer {sn}")).strip()
        phone = str(body.get("phone", sn)).strip()
        cap_kw = float(body.get("capacity_kw", 5.0) or 5.0)
        p_type = str(body.get("plant_type", "Residential")).strip()

        conn.execute(
            "INSERT OR IGNORE INTO users (name, phone, password, role) VALUES (?, ?, '1234', 'customer')",
            (cust_name, phone)
        )
        user = conn.execute("SELECT id FROM users WHERE phone = ?", (phone,)).fetchone()
        conn.execute("""
            INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, inverter_sn, last_cleaned, last_maintenance, fault_code, live_power_kw, actual_today_kwh)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user["id"], f"{cust_name} Plant", p_type, cap_kw, sn, today, today, fault_code, live_kw, today_kwh))
        status = "auto_created"

    conn.commit()
    conn.close()
    return jsonify({"status": status, "inverter_sn": sn})


@app.route("/api/upload_csv", methods=["POST"])
def upload_csv():
    if session.get("role") != "admin":
        return jsonify({"error": "Admin only"}), 403

    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No CSV file uploaded"}), 400

    stream = io.StringIO(file.stream.read().decode("utf-8"), newline=None)
    reader = csv.DictReader(stream)

    today = date.today().isoformat()
    conn = get_db()
    added = 0
    for row in reader:
        phone = str(row.get("phone", "")).strip()
        if not phone:
            continue
        try:
            cur = conn.execute(
                "INSERT INTO users (name, phone, password, role) VALUES (?, ?, ?, 'customer')",
                (str(row.get("name", "Customer")).strip(), phone, str(row.get("password", "1234")).strip())
            )
            uid = cur.lastrowid
            conn.execute("""
                INSERT INTO plants (user_id, plant_name, plant_type, capacity_kw, inverter_sn, last_cleaned, last_maintenance, fault_code)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'OK')
            """, (
                uid,
                str(row.get("plant_name", "Rooftop Plant")).strip(),
                str(row.get("plant_type", "Residential")).strip(),
                float(row.get("capacity_kw", 5.0) or 5.0),
                str(row.get("inverter_sn", f"INV-{uid}")).strip(),
                today,
                today
            ))
            added += 1
        except sqlite3.IntegrityError:
            continue

    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "added": added})


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=5000, debug=False)
EOF

