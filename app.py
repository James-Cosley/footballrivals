import base64
import hashlib
import hmac
import io
import json
import math
import os
import pathlib
import re
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import libsql_experimental as libsql
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

SITE_URL = os.environ.get("CANONICAL_URL", "https://www.footballrivals.com").strip().rstrip("/")
SITE_DISPLAY = SITE_URL.replace("https://", "").replace("http://", "")

# ---------------------------------------------------------
# MaxPreps Matcher Functions (Inline — No external file needed)
# ---------------------------------------------------------
POSITIONS = ["QB", "RB", "WR", "TE", "OL", "DL", "LB", "DB", "K/P", "ATH"]

POSITION_PRIMARY_STAT = {
    "QB": "Passing Yards",
    "RB": "Rushing Yards",
    "WR": "Receiving Yards",
    "TE": "Receiving Yards",
    "OL": "Pancake Blocks",
    "DL": "Sacks",
    "LB": "Total Tackles",
    "DB": "Interceptions",
    "K/P": "Field Goals / Punt Avg",
    "ATH": "Total Touchdowns",
}


def _call_gemini_grounded_json(prompt: str, temperature: float = 0.2):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": temperature},
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        text_out = raw["candidates"][0]["content"]["parts"][0]["text"].strip()
        text_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_out, flags=re.DOTALL).strip()
        return json.loads(text_out)
    except Exception:
        return None


def search_maxpreps_local_rivals(
    user_city: str,
    position: str,
    target_stat_val: float,
    stat_label: str = "",
    exclude_usernames: list[str] | None = None,
    limit: int = 8,
) -> list[dict]:
    stat_name = stat_label.strip() or POSITION_PRIMARY_STAT.get(position, "Total Yards")
    city_label = user_city.strip() or "San Diego Section, CA"
    exclude_list = [x.strip() for x in (exclude_usernames or []) if x and x.strip()]
    exclude_clause = f"Exclude these already-shown players: {', '.join(exclude_list)}." if exclude_list else ""

    prompt = f"""Search site:maxpreps.com for {limit} REAL high school varsity football players near {city_label} at position {position} whose {stat_name} is close to {target_stat_val}.

Rules:
1. Every athlete MUST be a real high school football player found on maxpreps.com near {city_label}.
2. Match players whose {stat_name} is within ~20% above or below {target_stat_val}.
3. {exclude_clause}
4. Return ONLY a valid JSON array (no markdown) with this schema:
[
  {{
    "username": "Player Full Name",
    "school": "High School Name",
    "position": "{position}",
    "stat_label": "{stat_name}",
    "stat_value": 1450,
    "all_stats": {{"Passing Yards": 1450, "Passing TDs": 16, "Rushing Yards": 210}},
    "profile_url": "https://www.maxpreps.com/...",
    "reason": "1-sentence scouting comparison citing school, league, and MaxPreps season stats"
  }}
]"""

    raw_list = _call_gemini_grounded_json(prompt, temperature=0.25 if exclude_list else 0.15)
    if not isinstance(raw_list, list):
        return []

    seen = {x.lower() for x in exclude_list}
    results = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("username") or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        val = float(item.get("stat_value") or 0)
        results.append({
            "username": name,
            "school": str(item.get("school") or "Local High School").strip(),
            "position": position,
            "stat_label": stat_name,
            "stat_value": val,
            "diff": round(val - float(target_stat_val), 1),
            "all_stats": item.get("all_stats") if isinstance(item.get("all_stats"), dict) else {},
            "profile_url": str(item.get("profile_url") or "https://www.maxpreps.com").strip(),
            "reason": str(item.get("reason") or f"{name} ({position}) on MaxPreps.").strip(),
        })

    results.sort(key=lambda r: abs(r["diff"]))
    return results[:limit]


def fetch_full_maxpreps_stats(athlete_name: str, school_or_team: str = "") -> dict:
    prompt = f"""Search site:maxpreps.com for "{athlete_name}" ({school_or_team}) high school football stats.
Return ONLY a valid JSON object (no markdown):
{{
  "school": "High School Name",
  "position": "Primary Position",
  "stats": {{
    "Passing Yards": 0,
    "Rushing Yards": 0,
    "Receiving Yards": 0,
    "Total TDs": 0,
    "Total Tackles": 0,
    "Sacks": 0,
    "Interceptions": 0
  }}
}}"""
    parsed = _call_gemini_grounded_json(prompt, temperature=0.1)
    if not isinstance(parsed, dict):
        return {"found": False, "school": "", "position": "", "stats": {}}
    stats = parsed.get("stats") if isinstance(parsed.get("stats"), dict) else {}
    return {
        "found": bool(stats),
        "school": str(parsed.get("school") or "").strip(),
        "position": str(parsed.get("position") or "").strip(),
        "stats": stats,
    }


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
    draw.text((int(size * 0.19), int(size * 0.27)), "FR", fill=(255, 255, 255), font=fnt)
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
                "<title>Football Rivals | Match Your MaxPreps Stats &amp; Race Weekly Grind</title>",
            )
            icon_b64 = _build_pwa_icon_b64(192)
            icon_tag = f'<link rel="apple-touch-icon" href="data:image/png;base64,{icon_b64}" />\n' if icon_b64 else ""
            seo_head = (
                '<meta name="description" content="Football Rivals: Match with football players near your MaxPreps stats, log lifts, sprints, and film, and race weekly training grind." />\n'
                '<meta name="apple-mobile-web-app-capable" content="yes" />\n'
                '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />\n'
                '<meta name="apple-mobile-web-app-title" content="Football Rivals" />\n'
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
    page_title="Football Rivals",
    page_icon="🏈",
    layout="wide",
    initial_sidebar_state="collapsed",
    menu_items={
        "About": "Football Rivals — Match your MaxPreps stats, log lifts & turf reps, and race weekly grind."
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
        "name": "Football Rivals",
        "short_name": "FootballRivals",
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

st.title("Football Rivals")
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
# =========================================================
# LOGGED-IN APPLICATION (GRIDIRON RIVALS)
# =========================================================
user = st.session_state["user"]
conn = get_db(sync_first=True)
cur = conn.cursor()

cur.execute("""
    SELECT team, position, grad_year, forty_yd, bench_max, squat_max, clean_max,
           vertical_in, maxpreps_stats_json, rival, rivals_list, contest_mode, weekly_xp_goal
    FROM users WHERE username = ?
""", (user,))
profile_row = cur.fetchone()
if not profile_row:
    st.session_state["user"] = None
    st.rerun()

(
    my_team, my_pos, my_grad, my_40, my_bench, my_squat, my_clean,
    my_vert, my_stats_json, legacy_rival, rivals_list_json, my_contest_mode, my_weekly_xp_goal,
) = profile_row

try:
    my_mp_stats = json.loads(my_stats_json or "{}")
    if not isinstance(my_mp_stats, dict):
        my_mp_stats = {}
except Exception:
    my_mp_stats = {}

try:
    saved_rivals = json.loads(rivals_list_json or "[]")
    if not isinstance(saved_rivals, list):
        saved_rivals = []
except Exception:
    saved_rivals = []
if legacy_rival and legacy_rival not in saved_rivals and legacy_rival != user:
    saved_rivals.insert(0, legacy_rival)
saved_rivals = [r for r in dict.fromkeys(saved_rivals) if r and r != user]

# Top Header Bar
top_u1, top_u2, top_u3 = st.columns([3.2, 1.3, 0.8])
with top_u1:
    st.markdown(f"**@{user}** • `{my_pos}` {f'• `{my_team}`' if my_team else ''}")
with top_u2:
    if saved_rivals:
        default_riv_idx = 0
        if "active_rival_select" in st.session_state and st.session_state["active_rival_select"] in saved_rivals:
            default_riv_idx = saved_rivals.index(st.session_state["active_rival_select"])
        active_rival = st.selectbox("Active Rival", saved_rivals, index=default_riv_idx, key="active_rival_select", label_visibility="collapsed")
    else:
        active_rival = ""
        st.caption("No active rival yet")
with top_u3:
    if st.button("Sign Out", use_container_width=True):
        st.session_state["user"] = None
        st.rerun()

# Fetch User Workouts
cur.execute("""
    SELECT id, workout_date, workout_type, duration_min, tonnage_lbs, turf_yards,
           rpe, xp_earned, notes, COALESCE(photo_b64, ''), COALESCE(is_public, 1)
    FROM workouts
    WHERE username = ?
    ORDER BY workout_date DESC, id DESC
""", (user,))
my_workouts = cur.fetchall()

today = get_local_today()
week_start = get_week_start(today)

my_total_xp = sum(int(w[7] or 0) for w in my_workouts)
my_rank_title, my_next_xp = compute_player_tier(my_total_xp)
my_streak = calculate_streak([w[1] for w in my_workouts])

my_week_workouts = [w for w in my_workouts if parse_date_safe(w[1]) >= week_start]
my_week_xp = sum(int(w[7] or 0) for w in my_week_workouts)
my_week_tonnage = int(round(sum(float(w[4] or 0.0) for w in my_week_workouts)))
my_week_yards = int(round(sum(float(w[5] or 0.0) for w in my_week_workouts)))
my_week_days = len({parse_date_safe(w[1]) for w in my_week_workouts})

# Rival Data
riv_workouts_all = []
riv_profile_row = None
if active_rival:
    cur.execute(
        "SELECT team, position, forty_yd, bench_max, squat_max, vertical_in, maxpreps_stats_json FROM users WHERE username = ?",
        (active_rival,),
    )
    riv_profile_row = cur.fetchone()
    cur.execute(
        "SELECT workout_date, workout_type, duration_min, tonnage_lbs, turf_yards, xp_earned FROM workouts WHERE username = ? ORDER BY workout_date DESC",
        (active_rival,),
    )
    riv_workouts_all = cur.fetchall()

riv_week_workouts = [w for w in riv_workouts_all if parse_date_safe(w[0]) >= week_start]
riv_week_xp = sum(int(w[5] or 0) for w in riv_week_workouts)
riv_week_tonnage = int(round(sum(float(w[3] or 0.0) for w in riv_week_workouts)))
riv_week_yards = int(round(sum(float(w[4] or 0.0) for w in riv_week_workouts)))
riv_week_days = len({parse_date_safe(w[0]) for w in riv_week_workouts})

# Incoming Nudges
cur.execute("SELECT id, sender, message, created_at FROM nudges WHERE receiver = ? ORDER BY id DESC LIMIT 2", (user,))
incoming_nudges = cur.fetchall()
if incoming_nudges:
    st.info(f"Locker Room Nudge from **{incoming_nudges[0][1]}** ({incoming_nudges[0][3]}): \"{incoming_nudges[0][2]}\"")

# Navigation Tabs
tab_dash, tab_rivals, tab_log, tab_team, tab_profile = st.tabs([
    "Dashboard & Feed",
    "Rivals & 40-Yd Showdown",
    "Log Workout",
    "Team Hub",
    "Profile & Combine Tools",
])


# =========================================================
# TAB 1: DASHBOARD & ACTIVITY FEED
# =========================================================
with tab_dash:
    xp_goal = float(my_weekly_xp_goal or 2500.0)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Weekly Grind XP", f"{my_week_xp:,} XP", delta=f"{int(my_week_xp - xp_goal):+,} vs {int(xp_goal):,} goal")
    m2.metric("Weight Room Vol", f"{my_week_tonnage:,} lbs", delta=f"{my_week_yards:,} turf yds")
    m3.metric("Grind Streak", f"{my_streak}d", delta=f"{my_week_days} active days this wk")
    m4.metric("Recruit Tier", my_rank_title, delta=f"{my_total_xp:,} / {my_next_xp:,} XP")

    st.progress(
        min(my_week_xp / max(xp_goal, 1.0), 1.0),
        text=f"Weekly Grind Progress: {my_week_xp:,} / {int(xp_goal):,} XP ({int(min(my_week_xp / max(xp_goal, 1.0), 1.0) * 100)}%)",
    )

    if active_rival:
        xp_diff = my_week_xp - riv_week_xp
        status_line = (
            f"You lead **{active_rival}** by **+{xp_diff:,} XP** this week."
            if xp_diff > 0
            else (f"You trail **{active_rival}** by **{abs(xp_diff):,} XP**—hit a lift or turf session to take the lead." if xp_diff < 0 else f"Tied with **{active_rival}** at **{my_week_xp:,} XP**.")
        )
    else:
        status_line = "Lock in a MaxPreps rival in **Rivals & 40-Yd Showdown** to start racing weekly grind XP."

    st.markdown(
        f"""
        <div class="white-card" style="background:#FFFFFF; border:1px solid #000000; border-radius:8px; padding:0.75rem 1rem; margin:0.5rem 0 0.9rem 0;">
            <strong>Coach Report:</strong> {status_line}
        </div>
        """,
        unsafe_allow_html=True,
    )

    st.divider()
    st.subheader("Locker Room Feed")
    cur.execute("""
        SELECT w.id, w.username, u.team, u.position, w.workout_date, w.workout_type,
               w.duration_min, w.tonnage_lbs, w.turf_yards, w.rpe, w.xp_earned, w.notes, COALESCE(w.photo_b64, '')
        FROM workouts w
        JOIN users u ON w.username = u.username
        WHERE COALESCE(w.is_public, 1) = 1 OR w.username = ?
        ORDER BY w.workout_date DESC, w.id DESC
        LIMIT 20
    """, (user,))
    feed_rows = cur.fetchall()

    if not feed_rows:
        st.caption("No workouts logged yet. Head to **Log Workout** to post your first lift, sprint session, or film study!")
    else:
        for f_id, f_user, f_team, f_pos, f_dt, f_type, f_dur, f_tons, f_yds, f_rpe, f_xp, f_notes, f_photo in feed_rows:
            with st.container(border=True):
                ha, hb = st.columns([3.2, 1.3])
                with ha:
                    st.markdown(f"**{f_user}** • `{f_pos}` {f'({f_team})' if f_team else ''}  •  `{f_dt}`")
                    stat_bits = [f"**{f_type}**", f"`{int(f_dur)} min`", f"`+{f_xp} XP`", f"RPE `{f_rpe}/10`"]
                    if float(f_tons or 0) > 0:
                        stat_bits.append(f"`{int(f_tons):,} lbs lifted`")
                    if float(f_yds or 0) > 0:
                        stat_bits.append(f"`{int(f_yds):,} turf yds`")
                    st.markdown(" • ".join(stat_bits))
                with hb:
                    cur.execute("SELECT COUNT(*) FROM kudos WHERE workout_id = ?", (f_id,))
                    k_cnt = int(cur.fetchone()[0] or 0)
                    cur.execute("SELECT 1 FROM kudos WHERE workout_id = ? AND giver = ?", (f_id, user))
                    already_k = cur.fetchone() is not None
                    if st.button(f"{'Props Given' if already_k else 'Give Props'} ({k_cnt})", key=f"kudos_{f_id}", use_container_width=True):
                        if already_k:
                            cur.execute("DELETE FROM kudos WHERE workout_id = ? AND giver = ?", (f_id, user))
                        else:
                            cur.execute("INSERT OR IGNORE INTO kudos (workout_id, giver) VALUES (?, ?)", (f_id, user))
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.rerun()

                if f_notes:
                    st.write(f_notes)
                if f_photo:
                    st.image(base64.b64decode(f_photo), use_container_width=True)

                cur.execute("SELECT reaction, COUNT(*) FROM workout_reactions WHERE workout_id = ? GROUP BY reaction", (f_id,))
                rx_counts = dict(cur.fetchall())
                rx_cols = st.columns(len(REACTION_OPTIONS))
                for idx_rx, rx_lbl in enumerate(REACTION_OPTIONS):
                    cnt_r = rx_counts.get(rx_lbl, 0)
                    if rx_cols[idx_rx].button(f"{rx_lbl} ({cnt_r})", key=f"rx_{f_id}_{rx_lbl}", use_container_width=True):
                        cur.execute("SELECT 1 FROM workout_reactions WHERE workout_id = ? AND giver = ? AND reaction = ?", (f_id, user, rx_lbl))
                        if cur.fetchone():
                            cur.execute("DELETE FROM workout_reactions WHERE workout_id = ? AND giver = ? AND reaction = ?", (f_id, user, rx_lbl))
                        else:
                            cur.execute("INSERT OR IGNORE INTO workout_reactions (workout_id, giver, reaction) VALUES (?, ?, ?)", (f_id, user, rx_lbl))
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.rerun()

                cur.execute("SELECT author, body, created_at FROM comments WHERE workout_id = ? ORDER BY id ASC", (f_id,))
                for c_auth, c_body, c_dt in cur.fetchall():
                    st.caption(f"**{c_auth}** ({c_dt}): {c_body}")
                cc1, cc2 = st.columns([4, 1])
                with cc1:
                    new_c = st.text_input("Comment", key=f"c_in_{f_id}", label_visibility="collapsed", placeholder="Drop locker room hype...")
                with cc2:
                    if st.button("Post", key=f"c_btn_{f_id}", use_container_width=True) and new_c.strip():
                        cur.execute(
                            "INSERT INTO comments (workout_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                            (f_id, user, new_c.strip(), get_local_now().strftime("%Y-%m-%d %H:%M")),
                        )
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.rerun()


# =========================================================
# TAB 2: RIVALS, 40-YARD DASH SHOWDOWN & MAXPREPS SEARCH
# =========================================================
with tab_rivals:
    if active_rival:
        st.subheader(f"Head-to-Head: {user} vs. {active_rival}")
        sc1, sc2, sc3, sc4 = st.columns(4)
        sc1.metric(f"{user} Week XP", f"{my_week_xp:,}", delta=f"{my_week_xp - riv_week_xp:+,} XP")
        sc2.metric(f"{active_rival} Week XP", f"{riv_week_xp:,}")
        sc3.metric("Weight Room Vol", f"{my_week_tonnage:,} lbs", delta=f"{my_week_tonnage - riv_week_tonnage:+,} lbs")
        sc4.metric("Turf Yards", f"{my_week_yards:,} yds", delta=f"{my_week_yards - riv_week_yards:+,} yds")

        # Mon-Sun Cumulative XP Race Chart
        day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        race_rows = []
        cum_u, cum_r = 0, 0
        for idx, d_lbl in enumerate(day_names):
            day_dt = week_start + timedelta(days=idx)
            cum_u += sum(int(w[7] or 0) for w in my_workouts if parse_date_safe(w[1]) == day_dt)
            cum_r += sum(int(w[5] or 0) for w in riv_workouts_all if parse_date_safe(w[0]) == day_dt)
            race_rows.append({"Day": f"{idx + 1}. {d_lbl}", user: cum_u, active_rival: cum_r})
        st.line_chart(pd.DataFrame(race_rows).set_index("Day"), height=220)

        # 40-Yard Dash Turf Showdown + Combine Comparison
        if riv_profile_row:
            r_team, r_pos, r_40, r_bench, r_squat, r_vert, r_stats_json = riv_profile_row
            st.divider()
            render_40_yard_dash_simulator(user, active_rival, float(my_40 or 4.75), float(r_40 or 4.75))

            try:
                r_mp_stats = json.loads(r_stats_json or "{}")
            except Exception:
                r_mp_stats = {}

            comp_rows = [
                {"Metric": "Position / Team", user: f"{my_pos} ({my_team or 'Independent'})", active_rival: f"{r_pos} ({r_team or 'MaxPreps'})"},
                {"Metric": "40-Yard Dash", user: f"{float(my_40 or 4.75):.2f}s", active_rival: f"{float(r_40 or 4.75):.2f}s"},
                {"Metric": "Bench Press Max", user: f"{int(my_bench or 225)} lbs", active_rival: f"{int(r_bench or 225)} lbs"},
                {"Metric": "Back Squat Max", user: f"{int(my_squat or 315)} lbs", active_rival: f"{int(r_squat or 315)} lbs"},
                {"Metric": "Vertical Jump", user: f"{float(my_vert or 29.0):.1f} in", active_rival: f"{float(r_vert or 29.0):.1f} in"},
            ]
            all_stat_keys = sorted(set(list(my_mp_stats.keys()) + list(r_mp_stats.keys())))
            for sk in all_stat_keys:
                comp_rows.append({
                    "Metric": f"MaxPreps: {sk}",
                    user: str(my_mp_stats.get(sk, "—")),
                    active_rival: str(r_mp_stats.get(sk, "—")),
                })
            st.dataframe(pd.DataFrame(comp_rows), use_container_width=True, hide_index=True)

            with st.expander(f"Edit {active_rival}'s Combine Marks", expanded=False):
                with st.form("edit_mp_rival_form"):
                    ec1, ec2, ec3 = st.columns(3)
                    new_r40 = ec1.number_input("Rival 40-Yd Dash (s)", 4.15, 6.50, float(r_40 or 4.75), 0.01)
                    new_rb = ec2.number_input("Rival Bench Max (lbs)", 95.0, 600.0, float(r_bench or 225.0), 5.0)
                    new_rs = ec3.number_input("Rival Squat Max (lbs)", 135.0, 800.0, float(r_squat or 315.0), 5.0)
                    if st.form_submit_button("Save Rival Marks"):
                        cur.execute(
                            "UPDATE users SET forty_yd = ?, bench_max = ?, squat_max = ? WHERE username = ?",
                            (float(new_r40), float(new_rb), float(new_rs), active_rival),
                        )
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.rerun()

        # Quick Nudge
        with st.container(border=True):
            nc1, nc2 = st.columns([3.5, 1.2])
            with nc1:
                n_msg = st.text_input("Send Locker Room Nudge", value="Just finished heavy squats + sprints—your turn!", label_visibility="collapsed")
            with nc2:
                if st.button("Send Nudge", type="primary", use_container_width=True) and n_msg.strip():
                    cur.execute(
                        "INSERT INTO nudges (sender, receiver, message, created_at) VALUES (?, ?, ?, ?)",
                        (user, active_rival, n_msg.strip(), get_local_now().strftime("%Y-%m-%d %H:%M")),
                    )
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.success(f"Nudge sent to {active_rival}!")

    st.divider()
    st.subheader("Discover Local MaxPreps Rivals")
    rc1, rc2, rc3 = st.columns([1.2, 0.9, 1.1])
    with rc1:
        in_city = st.text_input("City / Section", value="Ramona", key="in_mp_city")
    with rc2:
        pos_idx = POSITIONS.index(my_pos) if my_pos in POSITIONS else 0
        in_pos = st.selectbox("Position", POSITIONS, index=pos_idx, key="in_mp_pos")
    with rc3:
        st_lbl = POSITION_PRIMARY_STAT.get(in_pos, "Total Yards")
        in_stat = st.number_input(f"Target {st_lbl}", min_value=0, max_value=10000, value=DEFAULT_STAT_TARGETS.get(in_pos, 1000), step=25, key="in_mp_stat")

    rb1, rb2 = st.columns([1.4, 1.0])
    with rb1:
        srch_btn = st.button("Search Local MaxPreps Players", type="primary", use_container_width=True)
    with rb2:
        more_btn = st.button("Find More Near Me", disabled=not bool(st.session_state.get("in_mp_cands")), use_container_width=True)

    if srch_btn:
        with st.spinner(f"Searching MaxPreps near {in_city}..."):
            found = search_maxpreps_local_rivals(in_city, in_pos, in_stat, st_lbl, exclude_usernames=[], limit=8)
        if found:
            for item in found:
                persist_maxpreps_rival(conn, cur, item)
            st.session_state["in_mp_cands"] = found
        else:
            st.warning("No close MaxPreps matches found. Try adjusting your city or stat target.")

    if more_btn:
        prev = st.session_state.get("in_mp_cands", [])
        seen = [c["username"] for c in prev] + saved_rivals + [user]
        with st.spinner("Searching MaxPreps for more local players..."):
            more_found = search_maxpreps_local_rivals(in_city, in_pos, in_stat, st_lbl, exclude_usernames=seen, limit=8)
        if more_found:
            for item in more_found:
                persist_maxpreps_rival(conn, cur, item)
            st.session_state["in_mp_cands"] = prev + more_found
            st.toast(f"Added {len(more_found)} more MaxPreps players!")

    for idx, cand in enumerate(st.session_state.get("in_mp_cands", [])):
        with st.container(border=True):
            ca, cb = st.columns([3.5, 1.2])
            with ca:
                p_url = cand.get("profile_url", "https://www.maxpreps.com")
                st.markdown(f"**[{cand['username']}]({p_url})** — {cand['school']} (`{cand['position']}`)")
                st.caption(f"{cand['stat_label']}: `{cand['stat_value']}` • Gap: `{cand['diff']:+.0f}` • {cand.get('reason', '')}")
            with cb:
                already_added = cand["username"] in saved_rivals
                if st.button("Added" if already_added else "Add Rival", key=f"add_mp_{idx}_{cand['username']}", type="primary", disabled=already_added, use_container_width=True):
                    if cand["username"] not in saved_rivals and cand["username"] != user:
                        saved_rivals.insert(0, cand["username"])
                    cur.execute(
                        "UPDATE users SET rival = ?, rivals_list = ? WHERE username = ?",
                        (cand["username"], json.dumps(saved_rivals), user),
                    )
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.session_state["active_rival_select"] = cand["username"]
                    st.rerun()


# =========================================================
# TAB 3: LOG WORKOUT (LIFTS, TURF, FILM & EDIT DRAWER)
# =========================================================
with tab_log:
    log_tabs = st.tabs(["Log Training Session", "Edit / Delete Workouts"])

    with log_tabs[0]:
        preset_choice = st.segmented_control(
            "1-Tap Football Preset",
            list(FOOTBALL_PRESETS.keys()),
            selection_mode="single",
            key="fb_preset_sel",
        )
        p_def = FOOTBALL_PRESETS.get(
            preset_choice,
            {"w_type": "Weight Room (Lift)", "duration_min": 60, "tonnage_lbs": 10000, "turf_yards": 200, "rpe": 7, "notes": ""},
        )

        with st.form("log_fb_workout_form", clear_on_submit=True):
            c1, c2, c3 = st.columns(3)
            with c1:
                w_dt_in = st.date_input("Date", value=today)
            with c2:
                type_list = list(WORKOUT_TYPE_MULTIPLIERS.keys())
                t_idx = type_list.index(p_def["w_type"]) if p_def["w_type"] in type_list else 0
                w_type_in = st.selectbox("Session Type", type_list, index=t_idx)
            with c3:
                dur_in = st.number_input("Duration (min)", min_value=5.0, max_value=360.0, value=float(p_def["duration_min"]), step=5.0)

            c4, c5, c6 = st.columns(3)
            with c4:
                tons_in = st.number_input("Weight Room Tonnage (lbs)", min_value=0.0, max_value=100000.0, value=float(p_def["tonnage_lbs"]), step=500.0)
            with c5:
                yds_in = st.number_input("Turf / Sprint Yards", min_value=0.0, max_value=20000.0, value=float(p_def["turf_yards"]), step=100.0)
            with c6:
                rpe_in = st.slider("Effort (RPE 1–10)", 1, 10, int(p_def["rpe"]))

            notes_in = st.text_input("Workout / Film Notes", value=p_def["notes"], placeholder="Sets, reps, 40-yd times, film takeaways...")
            photo_up = st.file_uploader("Attach Weight Room / Turf Photo", type=["jpg", "jpeg", "png", "webp"])
            is_pub_in = st.checkbox("Share to Locker Room & Team Feed", value=True)

            if st.form_submit_button("Log Workout", type="primary", use_container_width=True):
                xp_val = calculate_workout_xp(w_type_in, dur_in, tons_in, yds_in, rpe_in)
                photo_b64 = compress_uploaded_photo_to_b64(photo_up) if photo_up else ""
                cur.execute("""
                    INSERT INTO workouts (
                        username, workout_date, workout_type, duration_min, tonnage_lbs,
                        turf_yards, rpe, xp_earned, notes, photo_b64, is_public
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    user,
                    str(w_dt_in),
                    w_type_in,
                    float(dur_in),
                    float(tons_in),
                    float(yds_in),
                    int(rpe_in),
                    int(xp_val),
                    notes_in.strip(),
                    photo_b64,
                    1 if is_pub_in else 0,
                ))
                try:
                    conn.commit()
                except Exception:
                    pass
                safe_sync(conn)
                st.success(f"Logged {w_type_in} (+{xp_val:,} Grind XP)!")
                st.rerun()

    with log_tabs[1]:
        if not my_workouts:
            st.caption("No workouts logged yet.")
        else:
            w_choices = {
                f"#{w[0]} • {w[1]} — {w[2]} ({int(w[3])} min • +{w[7]} XP)": w
                for w in my_workouts[:30]
            }
            picked_lbl = st.selectbox("Select Workout", list(w_choices.keys()))
            sel_w = w_choices[picked_lbl]
            with st.form("edit_fb_workout_form"):
                e1, e2, e3 = st.columns(3)
                ed_dt = e1.text_input("Date (YYYY-MM-DD)", value=str(sel_w[1]))
                ed_dur = e2.number_input("Duration (min)", 5.0, 360.0, float(sel_w[3]), 5.0)
                ed_tons = e3.number_input("Tonnage (lbs)", 0.0, 100000.0, float(sel_w[4]), 500.0)
                ed_notes = st.text_input("Notes", value=sel_w[8] or "")
                b_upd, b_del = st.columns(2)
                if b_upd.form_submit_button("Update Workout", type="primary", use_container_width=True):
                    new_xp = calculate_workout_xp(sel_w[2], ed_dur, ed_tons, float(sel_w[5]), int(sel_w[6]))
                    cur.execute(
                        "UPDATE workouts SET workout_date = ?, duration_min = ?, tonnage_lbs = ?, xp_earned = ?, notes = ? WHERE id = ? AND username = ?",
                        (ed_dt.strip(), float(ed_dur), float(ed_tons), int(new_xp), ed_notes.strip(), sel_w[0], user),
                    )
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.success("Workout updated!")
                    st.rerun()
                if b_del.form_submit_button("Delete Workout", use_container_width=True):
                    cur.execute("DELETE FROM workouts WHERE id = ? AND username = ?", (sel_w[0], user))
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.warning("Workout deleted.")
                    st.rerun()


# =========================================================
# TAB 4: TEAM HUB (LIFT/PRACTICE OF THE DAY & ROSTER)
# =========================================================
with tab_team:
    if not my_team:
        st.info("Add your High School or Club Team name in **Profile & Combine Tools** to unlock the Team Hub, WOD, and Roster Leaderboard.")
    else:
        st.subheader(f"{my_team} Team Hub")

        cur.execute("""
            SELECT title, workout_type, duration_min, tonnage_lbs, turf_yards, rpe, notes, posted_by, updated_at
            FROM team_wod WHERE team = ?
        """, (my_team,))
        wod_row = cur.fetchone()

        if wod_row:
            w_t, w_tp, w_dur, w_ton, w_yd, w_rpe, w_nt, w_by, w_dt = wod_row
            with st.container(border=True):
                wc1, wc2 = st.columns([3.2, 1.3])
                with wc1:
                    st.markdown(f"**Team Lift / Practice of the Day: {w_t}** *(by {w_by} • `{w_dt}`)*")
                    st.write(f"**{w_tp}** • `{int(w_dur)} min` • `{int(w_ton):,} lbs` • `{int(w_yd):,} turf yds` • RPE `{w_rpe}/10`")
                    if w_nt:
                        st.caption(w_nt)
                with wc2:
                    st.write("")
                    if st.button("1-Tap Log Team WOD", type="primary", use_container_width=True):
                        xp_v = calculate_workout_xp(w_tp, w_dur, w_ton, w_yd, w_rpe)
                        cur.execute("""
                            INSERT INTO workouts (
                                username, workout_date, workout_type, duration_min, tonnage_lbs,
                                turf_yards, rpe, xp_earned, notes, is_public
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """, (
                            user, str(today), w_tp, float(w_dur), float(w_ton),
                            float(w_yd), int(w_rpe), int(xp_v), f"[Team WOD] {w_t}: {w_nt}".strip(": "),
                        ))
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.success(f"Logged Team WOD (+{xp_v:,} XP)!")
                        st.rerun()

        with st.expander("Post / Update Team Lift or Practice of the Day", expanded=False):
            with st.form("fb_team_wod_form"):
                wt1, wt2 = st.columns([2, 1.2])
                wod_title = wt1.text_input("Workout Title", value=wod_row[0] if wod_row else "Monday Heavy Lower + 10-Yd Starts")
                wod_type = wt2.selectbox("Type", list(WORKOUT_TYPE_MULTIPLIERS.keys()), index=0)
                wt3, wt4, wt5, wt6 = st.columns(4)
                wod_dur = wt3.number_input("Minutes", 10.0, 240.0, float(wod_row[2]) if wod_row else 75.0, 5.0)
                wod_ton = wt4.number_input("Tonnage (lbs)", 0.0, 100000.0, float(wod_row[3]) if wod_row else 14000.0, 500.0)
                wod_yd = wt5.number_input("Turf Yards", 0.0, 10000.0, float(wod_row[4]) if wod_row else 600.0, 50.0)
                wod_rpe = wt6.slider("RPE", 1, 10, int(wod_row[5]) if wod_row else 8)
                wod_notes = st.text_input("Details", value=wod_row[6] if wod_row else "Squat 4x5, Hang Clean 4x3, 6x10yd sled pushes")
                if st.form_submit_button("Publish Team WOD", type="primary"):
                    cur.execute("""
                        INSERT INTO team_wod (team, title, workout_type, duration_min, tonnage_lbs, turf_yards, rpe, notes, posted_by, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(team) DO UPDATE SET
                            title=excluded.title, workout_type=excluded.workout_type, duration_min=excluded.duration_min,
                            tonnage_lbs=excluded.tonnage_lbs, turf_yards=excluded.turf_yards, rpe=excluded.rpe,
                            notes=excluded.notes, posted_by=excluded.posted_by, updated_at=excluded.updated_at
                    """, (
                        my_team, wod_title.strip(), wod_type, float(wod_dur), float(wod_ton),
                        float(wod_yd), int(wod_rpe), wod_notes.strip(), user, get_local_now().strftime("%Y-%m-%d %H:%M"),
                    ))
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.rerun()

        cur.execute("""
            SELECT u.username, u.position, COALESCE(SUM(w.xp_earned), 0) as wk_xp, COALESCE(SUM(w.tonnage_lbs), 0) as wk_lbs
            FROM users u
            LEFT JOIN workouts w ON u.username = w.username AND w.workout_date >= ?
            WHERE u.team = ? AND COALESCE(u.is_ai_rival, 0) = 0
            GROUP BY u.username, u.position
            ORDER BY wk_xp DESC
        """, (str(week_start), my_team))
        roster = cur.fetchall()
        if roster:
            df_ros = pd.DataFrame(roster, columns=["Player", "Pos", "Weekly XP", "Lifted (lbs)"])
            df_ros["Lifted (lbs)"] = df_ros["Lifted (lbs)"].astype(int)
            st.dataframe(df_ros, use_container_width=True, hide_index=True)

        st.divider()
        st.markdown("**Team Locker Room Chat**")
        cur.execute("SELECT author, body, created_at FROM team_chat WHERE team = ? ORDER BY id DESC LIMIT 15", (my_team,))
        for ch_a, ch_b, ch_d in reversed(cur.fetchall()):
            st.markdown(f"**{ch_a}** `{ch_d}`: {ch_b}")

        tc1, tc2 = st.columns([4, 1])
        with tc1:
            t_msg = st.text_input("Message team", key="fb_team_chat_in", label_visibility="collapsed", placeholder="Lift times, 7-on-7 schedule, film room notes...")
        with tc2:
            if st.button("Send", key="fb_team_chat_btn", use_container_width=True) and t_msg.strip():
                cur.execute(
                    "INSERT INTO team_chat (team, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (my_team, user, t_msg.strip(), get_local_now().strftime("%Y-%m-%d %H:%M")),
                )
                try:
                    conn.commit()
                except Exception:
                    pass
                safe_sync(conn)
                st.rerun()


# =========================================================
# TAB 5: PROFILE, MAXPREPS AUTO-FILL & COMBINE TOOLS
# =========================================================
with tab_profile:
    p_tab1, p_tab2 = st.tabs(["Player Card & MaxPreps Stats", "Combine & Strength Calculators"])

    with p_tab1:
        st.subheader("Player Profile, Combine Metrics & MaxPreps Stats")
        if st.button("AI Auto-Fill My Stats from MaxPreps.com", type="secondary"):
            with st.spinner(f"Searching MaxPreps.com for {user}..."):
                mp_res = fetch_full_maxpreps_stats(user, school_or_team=my_team)
            if mp_res.get("found"):
                merged_stats = {**my_mp_stats, **mp_res["stats"]}
                new_school = mp_res.get("school") or my_team
                new_pos = mp_res.get("position") if mp_res.get("position") in POSITIONS else my_pos
                cur.execute(
                    "UPDATE users SET team = ?, position = ?, maxpreps_stats_json = ?, last_stat_sync = ? WHERE username = ?",
                    (new_school, new_pos, json.dumps(merged_stats), get_local_now().strftime("%Y-%m-%d %H:%M"), user),
                )
                try:
                    conn.commit()
                except Exception:
                    pass
                safe_sync(conn)
                st.success(f"Imported {len(mp_res['stats'])} MaxPreps season stats!")
                st.rerun()
            else:
                st.info("No public MaxPreps stats found automatically—enter your stats below.")

        with st.form("fb_profile_form"):
            pf1, pf2, pf3, pf4 = st.columns(4)
            in_team = pf1.text_input("High School / Club", value=my_team or "")
            in_pos = pf2.selectbox("Position", POSITIONS, index=POSITIONS.index(my_pos) if my_pos in POSITIONS else 0)
            in_grad = pf3.text_input("Grad Year", value=my_grad or "2027")
            in_goal = pf4.number_input("Weekly XP Goal", 500.0, 25000.0, float(my_weekly_xp_goal or 2500.0), 250.0)

            st.markdown("**Combine & Weight-Room PRs**")
            cb1, cb2, cb3, cb4, cb5 = st.columns(5)
            in_40 = cb1.number_input("40-Yard Dash (s)", 4.15, 6.50, float(my_40 or 4.75), 0.01)
            in_bench = cb2.number_input("Bench Max (lbs)", 95.0, 600.0, float(my_bench or 225.0), 5.0)
            in_squat = cb3.number_input("Squat Max (lbs)", 135.0, 800.0, float(my_squat or 315.0), 5.0)
            in_clean = cb4.number_input("Power Clean (lbs)", 95.0, 450.0, float(my_clean or 205.0), 5.0)
            in_vert = cb5.number_input("Vertical (in)", 15.0, 46.0, float(my_vert or 29.0), 0.5)

            st.markdown("**Season Stats (MaxPreps)**")
            st1, st2, st3, st4 = st.columns(4)
            s_pass = st1.number_input("Passing Yards", 0, 10000, int(my_mp_stats.get("Passing Yards", 0)), 10)
            s_rush = st2.number_input("Rushing Yards", 0, 10000, int(my_mp_stats.get("Rushing Yards", 0)), 10)
            s_rec = st3.number_input("Receiving Yards", 0, 10000, int(my_mp_stats.get("Receiving Yards", 0)), 10)
            s_tds = st4.number_input("Total TDs", 0, 150, int(my_mp_stats.get("Total TDs", 0)), 1)

            st5, st6, st7 = st.columns(3)
            s_tkl = st5.number_input("Total Tackles", 0, 300, int(my_mp_stats.get("Total Tackles", 0)), 1)
            s_sck = st6.number_input("Sacks", 0, 60, int(my_mp_stats.get("Sacks", 0)), 1)
            s_int = st7.number_input("Interceptions", 0, 30, int(my_mp_stats.get("Interceptions", 0)), 1)

            if st.form_submit_button("Save Player Profile & Stats", type="primary", use_container_width=True):
                updated_mp = {
                    "Passing Yards": int(s_pass),
                    "Rushing Yards": int(s_rush),
                    "Receiving Yards": int(s_rec),
                    "Total TDs": int(s_tds),
                    "Total Tackles": int(s_tkl),
                    "Sacks": int(s_sck),
                    "Interceptions": int(s_int),
                }
                cur.execute("""
                    UPDATE users SET
                        team = ?, position = ?, grad_year = ?, weekly_xp_goal = ?,
                        forty_yd = ?, bench_max = ?, squat_max = ?, clean_max = ?, vertical_in = ?,
                        maxpreps_stats_json = ?
                    WHERE username = ?
                """, (
                    in_team.strip(),
                    in_pos,
                    in_grad.strip(),
                    float(in_goal),
                    float(in_40),
                    float(in_bench),
                    float(in_squat),
                    float(in_clean),
                    float(in_vert),
                    json.dumps(updated_mp),
                    user,
                ))
                try:
                    conn.commit()
                except Exception:
                    pass
                safe_sync(conn)
                st.success("Player profile & stats saved!")
                st.rerun()

    with p_tab2:
        render_football_calculators(
            default_40=float(my_40 or 4.75),
            default_bench=float(my_bench or 225.0),
            default_squat=float(my_squat or 315.0),
        )
