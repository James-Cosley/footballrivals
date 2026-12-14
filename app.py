import base64
import hashlib
import hmac
import io
import json
import math
import os
import pathlib
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import libsql_experimental as libsql
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

SITE_URL = os.environ.get("CANONICAL_URL", "https://www.footballrivals.com").strip().rstrip("/")
SITE_DISPLAY = SITE_URL.replace("https://", "").replace("http://", "")

from maxpreps_matcher import (
    POSITIONS,
    POSITION_PRIMARY_STAT,
    fetch_full_maxpreps_stats,
    search_maxpreps_local_rivals,
)

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def _build_pwa_icon_b64(size: int = 192) -> str:
    if not HAS_PIL:
        return ""
    img = Image.new("RGB", (size, size), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)
    pad = int(size * 0.08)
    draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=int(size * 0.22), fill=(217, 119, 6))
    try:
        fnt = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", int(size * 0.42))
    except Exception:
        fnt = ImageFont.load_default()
    draw.text((int(size * 0.19), int(size * 0.27)), "GR", fill=(255, 255, 255), font=fnt)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _patch_streamlit_index_html():
    try:
        idx = pathlib.Path(st.__file__).parent / "static" / "index.html"
        html = idx.read_text(encoding="utf-8")
        if "<title>Streamlit</title>" in html:
            html = html.replace(
                "<title>Streamlit</title>",
                "<title>football Rivals | Match Your MaxPreps Stats &amp; Race Weekly Grind</title>",
            )
            icon_b64 = _build_pwa_icon_b64(192)
            icon_tag = f'<link rel="apple-touch-icon" href="data:image/png;base64,{icon_b64}" />\n' if icon_b64 else ""
            seo_head = (
                '<meta name="description" content="football Rivals: Match with football players near your MaxPreps stats, log lifts, sprints, and film, and race weekly training grind." />\n'
                '<meta name="apple-mobile-web-app-capable" content="yes" />\n'
                '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />\n'
                '<meta name="apple-mobile-web-app-title" content="football Rivals" />\n'
                '<meta name="theme-color" content="#0f172a" />\n'
                f"{icon_tag}"
                f'<link rel="canonical" href="{SITE_URL}/" />\n'
                "</head>"
            )
            html = html.replace("</head>", seo_head)
        idx.write_text(html, encoding="utf-8")
    except Exception:
        pass


_patch_streamlit_index_html()

st.set_page_config(
    page_title="football Rivals",
    page_icon="🏈",
    layout="wide",
    initial_sidebar_state="collapsed",
    menu_items={
        "About": "football Rivals — Match your MaxPreps stats, log lifts & turf reps, and race weekly grind."
    },
)

# ---------------------------------------------------------
# Football Catalog, Workout Presets & XP Multipliers
# ---------------------------------------------------------
DEFAULT_STAT_TARGETS = {
    "QB": 1800,
    "RB": 950,
    "WR": 750,
    "TE": 450,
    "OL": 25,
    "DL": 7,
    "LB": 75,
    "DB": 4,
    "K/P": 8,
    "ATH": 14,
}

CONTEST_MODES = ["Weekly Grind XP", "Active Days", "Weight Room Volume (lbs)", "Turf & Conditioning Yards"]

WORKOUT_TYPE_MULTIPLIERS = {
    "Weight Room (Lift)": 1.15,
    "Turf / Speed & Agility": 1.20,
    "Team Practice / Pads": 1.10,
    "Film Study & Chalk Talk": 0.90,
    "Friday Night Game": 1.35,
}

REACTION_OPTIONS = ["Hit Stick", "D1 Bound", "Grind", "Friday Ready"]

FOOTBALL_PRESETS = {
    "Upper Body Power": {
        "w_type": "Weight Room (Lift)",
        "duration_min": 60,
        "tonnage_lbs": 12500,
        "turf_yards": 200,
        "rpe": 8,
        "notes": "Bench Press 4x5, Incline DB 3x8, Weighted Pull-Ups, Core",
    },
    "Lower Body Explosive": {
        "w_type": "Weight Room (Lift)",
        "duration_min": 65,
        "tonnage_lbs": 16500,
        "turf_yards": 300,
        "rpe": 9,
        "notes": "Back Squat 4x5, Power Clean 5x3, RDL 3x8, Box Jumps",
    },
    "Speed & 40-Yard": {
        "w_type": "Turf / Speed & Agility",
        "duration_min": 50,
        "tonnage_lbs": 0,
        "turf_yards": 1600,
        "rpe": 8,
        "notes": "10-yd starts x6, flying 20s x4, 5-10-5 pro agility, W-drills",
    },
    "Film Session": {
        "w_type": "Film Study & Chalk Talk",
        "duration_min": 45,
        "tonnage_lbs": 0,
        "turf_yards": 0,
        "rpe": 3,
        "notes": "Opponent coverage tendencies & 3rd-down blitz pickups",
    },
    "Game Night": {
        "w_type": "Friday Night Game",
        "duration_min": 120,
        "tonnage_lbs": 0,
        "turf_yards": 3500,
        "rpe": 10,
        "notes": "Varsity game snaps — key stats:",
    },
}

COLLEGE_COMBINE_STANDARDS = {
    "QB": {"40-Yard Dash": "4.65s", "Bench Press": "245 lbs", "Squat": "365 lbs", "Vertical": "31 in"},
    "RB": {"40-Yard Dash": "4.50s", "Bench Press": "275 lbs", "Squat": "425 lbs", "Vertical": "34 in"},
    "WR": {"40-Yard Dash": "4.48s", "Bench Press": "235 lbs", "Squat": "355 lbs", "Vertical": "35 in"},
    "TE": {"40-Yard Dash": "4.68s", "Bench Press": "295 lbs", "Squat": "435 lbs", "Vertical": "32 in"},
    "OL": {"40-Yard Dash": "5.15s", "Bench Press": "345 lbs", "Squat": "485 lbs", "Vertical": "27 in"},
    "DL": {"40-Yard Dash": "4.85s", "Bench Press": "335 lbs", "Squat": "475 lbs", "Vertical": "30 in"},
    "LB": {"40-Yard Dash": "4.62s", "Bench Press": "305 lbs", "Squat": "445 lbs", "Vertical": "33 in"},
    "DB": {"40-Yard Dash": "4.48s", "Bench Press": "245 lbs", "Squat": "365 lbs", "Vertical": "35 in"},
    "K/P": {"40-Yard Dash": "4.85s", "Bench Press": "215 lbs", "Squat": "315 lbs", "Vertical": "29 in"},
    "ATH": {"40-Yard Dash": "4.52s", "Bench Press": "265 lbs", "Squat": "405 lbs", "Vertical": "34 in"},
}


# ---------------------------------------------------------
# SEO & PWA Manifest
# ---------------------------------------------------------
def inject_seo_and_pwa():
    icon_192 = _build_pwa_icon_b64(192)
    manifest_obj = {
        "name": "football Rivals",
        "short_name": "GridRivals",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "description": "Match your MaxPreps football stats and race weekly training grind head-to-head.",
        "icons": [{"src": f"data:image/png;base64,{icon_192}", "sizes": "192x192", "type": "image/png"}] if icon_192 else [],
    }
    manifest_b64 = base64.b64encode(json.dumps(manifest_obj).encode("utf-8")).decode("utf-8")
    seo_html = f"""
    <script>
      (function() {{
        try {{
          const doc = window.parent.document;
          const head = doc.head;
          let man = head.querySelector('link[rel="manifest"]');
          if (!man) {{
            man = doc.createElement('link');
            man.setAttribute('rel', 'manifest');
            head.appendChild(man);
          }}
          man.setAttribute('href', 'data:application/manifest+json;base64,{manifest_b64}');
        }} catch(e) {{}}
      }})();
    </script>
    """
    components.html(seo_html, height=0)


# ---------------------------------------------------------
# Photo Compressor
# ---------------------------------------------------------
def compress_uploaded_photo_to_b64(uploaded_file, max_width: int = 1080, quality: int = 78) -> str:
    if uploaded_file is None:
        return ""
    uploaded_file.seek(0)
    raw_bytes = uploaded_file.read()
    if not HAS_PIL:
        return base64.b64encode(raw_bytes).decode("utf-8")
    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        if w > max_width:
            img = img.resize((max_width, int(round(h * (max_width / float(w))))), Image.Resampling.LANCZOS)
        out_buf = io.BytesIO()
        img.save(out_buf, format="JPEG", quality=quality, optimize=True)
        return base64.b64encode(out_buf.getvalue()).decode("utf-8")
    except Exception:
        return base64.b64encode(raw_bytes).decode("utf-8")


# ---------------------------------------------------------
# Interactive 40-Yard Dash Turf Showdown (HTML5 Canvas)
# ---------------------------------------------------------
def render_40_yard_dash_simulator(
    user_name: str,
    rival_name: str,
    user_40: float,
    rival_40: float,
):
    winner = user_name if user_40 < rival_40 else (rival_name if rival_40 < user_40 else "Tie")
    gap_sec = abs(round(user_40 - rival_40, 2))
    avg_yds_per_sec = 40.0 / max(min(user_40, rival_40), 1.0)
    gap_yards = round(gap_sec * avg_yds_per_sec, 1)

    sim_html = f"""
    <div style="background:#1e293b; color:#f8fafc; padding:14px; border-radius:10px; border:1px solid #334155; font-family:Inter, sans-serif;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
        <div style="font-weight:700; font-size:15px;">40-Yard Dash Turf Showdown</div>
        <div id="dashClock" style="font-variant-numeric:tabular-nums; font-weight:700; color:#fbbf24;">0.00s</div>
      </div>
      <canvas id="turfCanvas" width="760" height="190" style="width:100%; height:190px; background:#064e3b; border-radius:8px; border:2px solid #f8fafc;"></canvas>
      <div style="display:flex; gap:10px; align-items:center; margin-top:10px;">
        <button onclick="startDash()" style="background:#d97706; color:#fff; border:none; padding:7px 14px; border-radius:6px; font-weight:600; cursor:pointer;">Run 40-Yard Dash</button>
        <span style="font-size:13px; color:#cbd5e1;">
          Projected Winner: <b>{winner}</b> ({f'by {gap_sec}s / ~{gap_yards} yds' if gap_sec > 0 else 'Dead Heat'})
        </span>
      </div>
    </div>
    <script>
      const canvas = document.getElementById('turfCanvas');
      const ctx = canvas.getContext('2d');
      const uName = {json.dumps(user_name)};
      const rName = {json.dumps(rival_name)};
      const uSec = {float(user_40)};
      const rSec = {float(rival_40)};
      const maxSec = Math.max(uSec, rSec);
      let animId = null;
      let startTs = null;

      function drawField(uProg, rProg) {{
        const W = canvas.width;
        const H = canvas.height;
        ctx.clearRect(0, 0, W, H);
        ctx.fillStyle = '#065f46';
        ctx.fillRect(0, 0, W, H);

        const startX = 60;
        const finishX = W - 70;
        const span = finishX - startX;

        // 10-yard lines
        ctx.strokeStyle = 'rgba(248,250,252,0.45)';
        ctx.lineWidth = 2;
        for (let y = 0; y <= 40; y += 10) {{
          const lx = startX + (y / 40) * span;
          ctx.beginPath();
          ctx.moveTo(lx, 12);
          ctx.lineTo(lx, H - 12);
          ctx.stroke();
          ctx.fillStyle = 'rgba(248,250,252,0.75)';
          ctx.font = '11px Inter, sans-serif';
          ctx.fillText(y + ' YD', lx - 14, 24);
        }}

        // Finish line
        ctx.strokeStyle = '#fbbf24';
        ctx.lineWidth = 4;
        ctx.beginPath();
        ctx.moveTo(finishX, 12);
        ctx.lineTo(finishX, H - 12);
        ctx.stroke();

        const ux = startX + Math.min(uProg, 1.0) * span;
        const rx = startX + Math.min(rProg, 1.0) * span;

        ctx.beginPath();
        ctx.arc(ux, 68, 13, 0, Math.PI * 2);
        ctx.fillStyle = '#38bdf8';
        ctx.fill();
        ctx.fillStyle = '#ffffff';
        ctx.font = 'bold 13px Inter, sans-serif';
        ctx.fillText(uName + ' (' + uSec.toFixed(2) + 's)', Math.min(ux + 18, W - 210), 72);

        ctx.beginPath();
        ctx.arc(rx, 132, 13, 0, Math.PI * 2);
        ctx.fillStyle = '#f59e0b';
        ctx.fill();
        ctx.fillStyle = '#ffffff';
        ctx.fillText(rName + ' (' + rSec.toFixed(2) + 's)', Math.min(rx + 18, W - 210), 136);
      }}

      function step(ts) {{
        if (!startTs) startTs = ts;
        const elapsed = (ts - startTs) / 1000;
        document.getElementById('dashClock').innerText = Math.min(elapsed, maxSec).toFixed(2) + 's';
        drawField(elapsed / uSec, elapsed / rSec);
        if (elapsed < maxSec) {{
          animId = requestAnimationFrame(step);
        }}
      }}

      function startDash() {{
        if (animId) cancelAnimationFrame(animId);
        startTs = null;
        animId = requestAnimationFrame(step);
      }}

      drawField(1.0, 1.0);
    </script>
    """
    components.html(sim_html, height=255)


# ---------------------------------------------------------
# Timezone & Database Helpers
# ---------------------------------------------------------
def get_local_now() -> datetime:
    tz_name = os.environ.get("APP_TIMEZONE", "America/Los_Angeles").strip() or "America/Los_Angeles"
    try:
        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.now()


def get_local_today():
    return get_local_now().date()


def get_week_start(ref_date=None):
    d = ref_date or get_local_today()
    return d - timedelta(days=d.weekday())


def parse_date_safe(date_val):
    try:
        return datetime.strptime(str(date_val)[:10], "%Y-%m-%d").date()
    except Exception:
        return get_local_today()


def safe_sync(conn):
    if hasattr(conn, "sync"):
        try:
            conn.sync()
        except ValueError:
            pass


def get_db(sync_first: bool = False):
    url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if url and token:
        conn = libsql.connect("footballrivals.db", sync_url=url, auth_token=token)
        if sync_first:
            safe_sync(conn)
        return conn
    return libsql.connect("footballrivals.db")


@st.cache_resource
def init_db():
    conn = get_db(sync_first=True)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            recovery_pin_hash TEXT DEFAULT '',
            team TEXT DEFAULT '',
            position TEXT DEFAULT 'ATH',
            grad_year TEXT DEFAULT '2027',
            forty_yd REAL DEFAULT 4.75,
            bench_max REAL DEFAULT 225.0,
            squat_max REAL DEFAULT 315.0,
            clean_max REAL DEFAULT 205.0,
            vertical_in REAL DEFAULT 29.0,
            maxpreps_stats_json TEXT DEFAULT '{}',
            rival TEXT DEFAULT '',
            rivals_list TEXT DEFAULT '[]',
            contest_mode TEXT DEFAULT 'Weekly Grind XP',
            weekly_xp_goal REAL DEFAULT 2500.0,
            is_ai_rival INTEGER DEFAULT 0,
            last_stat_sync TEXT DEFAULT ''
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS workouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            workout_date TEXT NOT NULL,
            workout_type TEXT NOT NULL,
            duration_min REAL NOT NULL,
            tonnage_lbs REAL DEFAULT 0.0,
            turf_yards REAL DEFAULT 0.0,
            rpe INTEGER DEFAULT 7,
            xp_earned INTEGER DEFAULT 100,
            notes TEXT DEFAULT '',
            photo_b64 TEXT DEFAULT '',
            is_public INTEGER DEFAULT 1
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS nudges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender TEXT NOT NULL,
            receiver TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS kudos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workout_id INTEGER NOT NULL,
            giver TEXT NOT NULL,
            UNIQUE(workout_id, giver)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS workout_reactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workout_id INTEGER NOT NULL,
            giver TEXT NOT NULL,
            reaction TEXT NOT NULL,
            UNIQUE(workout_id, giver, reaction)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workout_id INTEGER NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS team_wod (
            team TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            workout_type TEXT NOT NULL,
            duration_min REAL NOT NULL,
            tonnage_lbs REAL NOT NULL,
            turf_yards REAL NOT NULL,
            rpe INTEGER NOT NULL,
            notes TEXT NOT NULL,
            posted_by TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS team_chat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team TEXT NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    try:
        conn.commit()
    except Exception:
        pass
    safe_sync(conn)
    return True


def hash_password(pw: str) -> str:
    salt = os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
    return f"pbkdf2${salt}${dk}"


def verify_password(pw: str, stored_hash: str) -> bool:
    if not stored_hash:
        return False
    if stored_hash.startswith("pbkdf2$"):
        parts = stored_hash.split("$", 2)
        if len(parts) != 3:
            return False
        _, salt, expected_dk = parts
        actual_dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
        return hmac.compare_digest(actual_dk, expected_dk)
    return False


def calculate_workout_xp(w_type: str, duration_min: float, tonnage_lbs: float, turf_yards: float, rpe: int) -> int:
    mult = WORKOUT_TYPE_MULTIPLIERS.get(w_type, 1.0)
    base_xp = (float(duration_min) * 6.0) + (float(tonnage_lbs) / 50.0) + (float(turf_yards) / 10.0) + (int(rpe) * 15.0)
    return max(int(round(base_xp * mult)), 25)


def compute_player_tier(total_xp: int) -> tuple[str, int]:
    tiers = [
        (0, "Freshman Scout"),
        (2500, "JV Starter"),
        (7500, "Varsity Letter"),
        (16000, "All-League"),
        (30000, "All-CIF / All-State"),
        (55000, "4-Star Recruit"),
        (90000, "5-Star All-American"),
    ]
    rank = tiers[0][1]
    next_cap = tiers[1][0]
    for i, (thresh, title) in enumerate(tiers):
        if total_xp >= thresh:
            rank = title
            next_cap = tiers[i + 1][0] if i + 1 < len(tiers) else thresh + 35000
    return rank, next_cap


def calculate_streak(dates_list) -> int:
    if not dates_list:
        return 0
    unique_days = sorted({parse_date_safe(d) for d in dates_list}, reverse=True)
    today = get_local_today()
    if unique_days[0] < today - timedelta(days=1):
        return 0
    streak = 1
    for i in range(1, len(unique_days)):
        if unique_days[i - 1] - unique_days[i] == timedelta(days=1):
            streak += 1
        else:
            break
    return streak


def persist_maxpreps_rival(conn, cur, rival_dict: dict):
    uname = str(rival_dict.get("username") or "").strip()
    if not uname:
        return
    school = str(rival_dict.get("school") or "High School").strip()
    pos = str(rival_dict.get("position") or "ATH").strip()
    stats_json = json.dumps(rival_dict.get("all_stats") or {})
    cur.execute("SELECT username FROM users WHERE username = ?", (uname,))
    if not cur.fetchone():
        cur.execute(
            """
            INSERT INTO users (username, password_hash, team, position, maxpreps_stats_json, is_ai_rival, last_stat_sync)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (uname, hash_password(f"mp-rival-{uname}"), school, pos, stats_json, datetime.utcnow().strftime("%Y-%m-%d %H:%M")),
        )
    else:
        cur.execute(
            "UPDATE users SET team = COALESCE(NULLIF(team, ''), ?), position = ?, maxpreps_stats_json = ?, last_stat_sync = ? WHERE username = ?",
            (school, pos, stats_json, datetime.utcnow().strftime("%Y-%m-%d %H:%M"), uname),
        )
    try:
        conn.commit()
    except Exception:
        pass
    safe_sync(conn)


def render_football_calculators(default_40: float = 4.75, default_bench: float = 225.0, default_squat: float = 315.0):
    c_tab1, c_tab2, c_tab3 = st.tabs(["1-Rep Max & Power-to-Weight", "40-Yard Dash & MPH Speed", "College Recruiting Benchmarks"])

    with c_tab1:
        c1, c2, c3 = st.columns(3)
        with c1:
            lift_wt = st.number_input("Weight Lifted (lbs)", min_value=45.0, max_value=900.0, value=float(default_bench), step=5.0)
        with c2:
            lift_reps = st.slider("Reps Completed", 1, 15, 5)
        with c3:
            body_wt = st.number_input("Bodyweight (lbs)", min_value=110.0, max_value=360.0, value=185.0, step=5.0)
        est_1rm = round(lift_wt * (1.0 + lift_reps / 30.0), 1)
        rel_strength = round(est_1rm / max(body_wt, 1.0), 2)
        m1, m2 = st.columns(2)
        m1.metric("Estimated 1-Rep Max (Epley)", f"{est_1rm} lbs")
        m2.metric("Relative Strength Ratio", f"{rel_strength}x BW")

    with c_tab2:
        d1, d2 = st.columns(2)
        with d1:
            dash_40 = st.number_input("40-Yard Dash Time (sec)", min_value=4.15, max_value=6.50, value=float(default_40), step=0.01)
        with d2:
            split_10 = round(dash_40 * 0.345, 2)
            top_mph = round((40.0 / dash_40) * 2.04545 * 1.14, 1)
            st.metric("Est. Top Game Speed", f"{top_mph} MPH", delta=f"Est. 10-yd split: {split_10}s")

    with c_tab3:
        rec_rows = []
        for pos_k, stds in COLLEGE_COMBINE_STANDARDS.items():
            rec_rows.append({
                "Position": pos_k,
                "40-Yard Dash": stds["40-Yard Dash"],
                "Bench Press": stds["Bench Press"],
                "Back Squat": stds["Squat"],
                "Vertical Jump": stds["Vertical"],
            })
        st.dataframe(pd.DataFrame(rec_rows), use_container_width=True, hide_index=True)


# ---------------------------------------------------------
# App Initialization & Theme CSS
# ---------------------------------------------------------
init_db()
inject_seo_and_pwa()

if "user" not in st.session_state:
    st.session_state["user"] = None
if "pending_rival" not in st.session_state:
    st.session_state["pending_rival"] = ""
if "pending_pos" not in st.session_state:
    st.session_state["pending_pos"] = "QB"

st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
    html, body, [class*="css"] { font-family: 'Inter', sans-serif; }
    .stApp, [data-testid="stAppViewContainer"], [data-testid="stHeader"] {
        background-color: #0f172a !important;
        color: #f8fafc !important;
    }
    .stApp p, .stApp span, .stApp label, .stApp h1, .stApp h2, .stApp h3, .stApp strong,
    .stApp div[data-testid="stCaptionContainer"], .stApp div[data-testid="stMetricValue"], .stApp div[data-testid="stMetricLabel"] {
        color: #f8fafc !important;
    }
    [data-testid="stAlert"] p, [data-testid="stAlert"] span, [data-testid="stAlert"] strong { color: #000000 !important; }
    .white-card, .white-card div, .white-card span, .white-card strong, .white-card a { color: #000000 !important; }
    input, textarea, [data-baseweb="select"] > div, [data-baseweb="input"] > div {
        background-color: #1e293b !important; color: #f8fafc !important; border: 1px solid #334155 !important; border-radius: 6px !important;
    }
    button[kind="primary"], [data-testid="stFormSubmitButton"] button[kind="primary"] {
        background-color: #d97706 !important; border-color: #d97706 !important; color: #ffffff !important; font-weight: 700 !important;
    }
    button[kind="secondary"] {
        background-color: #1e293b !important; color: #f8fafc !important; border: 1px solid #475569 !important;
    }
    [data-testid="stExpander"], [data-testid="stForm"], [data-testid="stVerticalBlockBorderWrapper"] {
        background-color: #131c31 !important; border-color: #334155 !important; border-radius: 8px !important;
    }
    button[data-baseweb="tab"][aria-selected="true"] p { color: #fbbf24 !important; font-weight: 700 !important; }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("football Rivals")
st.caption("Match your MaxPreps stats. Race weekly weight-room & turf grind.")

# ---------------------------------------------------------
# Logged-Out Landing View (MaxPreps Rival Matcher)
# ---------------------------------------------------------
if not st.session_state["user"]:
    match_col, auth_col = st.columns([1.15, 1.0])

    with match_col:
        with st.container(border=True):
            st.subheader("1. Find Your MaxPreps Rival")
            g1, g2, g3 = st.columns([1.2, 0.9, 1.1])
            with g1:
                guest_city = st.text_input("City / Section", value="Ramona", key="mp_guest_city")
            with g2:
                guest_pos = st.selectbox("Position", POSITIONS, index=0, key="mp_guest_pos")
            with g3:
                stat_lbl = POSITION_PRIMARY_STAT.get(guest_pos, "Total Yards")
                guest_stat = st.number_input(f"Target {stat_lbl}", min_value=0, max_value=10000, value=DEFAULT_STAT_TARGETS.get(guest_pos, 1000), step=25)

            b1, b2 = st.columns([1.3, 1.0])
            with b1:
                find_btn = st.button("Match Local MaxPreps Rivals", type="primary", use_container_width=True)
            with b2:
                more_btn = st.button("Find More Near Me", disabled=not bool(st.session_state.get("mp_guest_cands")), use_container_width=True)

            if find_btn:
                with st.spinner(f"Searching MaxPreps near {guest_city}..."):
                    hits = search_maxpreps_local_rivals(guest_city, guest_pos, guest_stat, stat_lbl, exclude_usernames=[], limit=8)
                if hits:
                    conn_g = get_db(sync_first=True)
                    cur_g = conn_g.cursor()
                    for h in hits:
                        persist_maxpreps_rival(conn_g, cur_g, h)
                    st.session_state["mp_guest_cands"] = hits
                    st.session_state["mp_guest_picked"] = hits[0]
                    st.session_state["pending_pos"] = guest_pos
                else:
                    st.warning("No close MaxPreps match found. Try broadening your city or stat target.")

            if more_btn:
                existing = st.session_state.get("mp_guest_cands", [])
                seen = [x["username"] for x in existing]
                with st.spinner("Searching MaxPreps for more local players..."):
                    more_hits = search_maxpreps_local_rivals(guest_city, guest_pos, guest_stat, stat_lbl, exclude_usernames=seen, limit=8)
                if more_hits:
                    conn_g = get_db(sync_first=True)
                    cur_g = conn_g.cursor()
                    for h in more_hits:
                        persist_maxpreps_rival(conn_g, cur_g, h)
                    st.session_state["mp_guest_cands"] = existing + more_hits
                    st.session_state["mp_guest_picked"] = more_hits[0]

            if st.session_state.get("mp_guest_cands"):
                cands = st.session_state["mp_guest_cands"]
                opts = [f"{c['username']} ({c['school']}) — {c['stat_value']} {c['stat_label']} ({c['diff']:+.0f})" for c in cands]
                sel_i = st.selectbox(f"MaxPreps Matches ({len(cands)} found)", range(len(opts)), format_func=lambda i: opts[i])
                st.session_state["mp_guest_picked"] = cands[sel_i]

            picked = st.session_state.get("mp_guest_picked")
            if picked:
                st.session_state["pending_rival"] = picked["username"]
                st.markdown(
                    f"""
                    <div class="white-card" style="background:#FFFFFF; border:1px solid #000000; border-radius:8px; padding:0.85rem 1rem; margin-top:0.6rem;">
                        <div style="font-size:1.05rem; font-weight:700;">
                            Rival: <a href="{picked.get('profile_url', 'https://www.maxpreps.com')}" target="_blank" style="text-decoration:underline;">{picked['username']}</a> ({picked['school']} • {picked['position']})
                        </div>
                        <div style="font-size:0.9rem; margin-top:0.2rem;">
                            {picked['stat_label']}: <strong>{picked['stat_value']}</strong> (Gap: <strong>{picked['diff']:+.0f}</strong>)
                        </div>
                        <div style="font-size:0.82rem; margin-top:0.25rem;">{picked.get('reason', '')}</div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

    with auth_col:
        with st.container(border=True):
            st.subheader("2. Enter the Arena")
            t_up, t_in = st.tabs(["Create Player Account", "Sign In"])
            with t_up:
                with st.form("fb_signup"):
                    u_new = st.text_input("Player Name / Username")
                    p_new = st.text_input("Password", type="password")
                    pin_new = st.text_input("4-Digit Recovery PIN", max_chars=6, placeholder="e.g., 2027")
                    team_new = st.text_input("High School / Club Team", placeholder="e.g., Ramona Bulldogs")
                    pos_new = st.selectbox("Primary Position", POSITIONS, index=POSITIONS.index(st.session_state["pending_pos"]))
                    if st.form_submit_button("Start Training", type="primary", use_container_width=True):
                        if not u_new.strip() or not p_new or len(pin_new.strip()) < 4:
                            st.error("Enter username, password, and 4-digit PIN.")
                        else:
                            conn = get_db(sync_first=True)
                            cur = conn.cursor()
                            cur.execute("SELECT username FROM users WHERE username = ?", (u_new.strip(),))
                            if cur.fetchone():
                                st.error("Username already taken.")
                            else:
                                riv = st.session_state["pending_rival"] if st.session_state["pending_rival"] != u_new.strip() else ""
                                cur.execute(
                                    "INSERT INTO users (username, password_hash, recovery_pin_hash, team, position, rival, rivals_list) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                    (u_new.strip(), hash_password(p_new), hash_password(pin_new.strip()), team_new.strip(), pos_new, riv, json.dumps([riv]) if riv else "[]"),
                                )
                                try:
                                    conn.commit()
                                except Exception:
                                    pass
                                safe_sync(conn)
                                st.session_state["user"] = u_new.strip()
                                st.rerun()

            with t_in:
                with st.form("fb_signin"):
                    u_in = st.text_input("Username")
                    p_in = st.text_input("Password", type="password")
                    if st.form_submit_button("Sign In", type="primary", use_container_width=True):
                        conn = get_db(sync_first=True)
                        cur = conn.cursor()
                        cur.execute("SELECT username, password_hash FROM users WHERE username = ?", (u_in.strip(),))
                        row = cur.fetchone()
                        if row and verify_password(p_in, row[1]):
                            st.session_state["user"] = row[0]
                            st.rerun()
                        else:
                            st.error("Invalid username or password.")

    with st.expander("Football Combine, 1-Rep Max & Recruiting Benchmarks", expanded=False):
        render_football_calculators()
    st.stop()
