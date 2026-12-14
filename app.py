import base64
import csv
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
# Inline MaxPreps.com Rival Matcher & Auto-Sync Engine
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


def search_maxpreps_by_name_or_school(query: str, position: str = "ATH", limit: int = 8) -> list[dict]:
    q = query.strip()
    if not q:
        return []
    prompt = f"""Search site:maxpreps.com for up to {limit} REAL high school varsity football players matching "{q}" (position preference: {position}).
Return ONLY a valid JSON array (no markdown):
[
  {{
    "username": "Player Full Name",
    "school": "High School Name",
    "position": "QB",
    "stat_label": "Passing Yards",
    "stat_value": 1650,
    "all_stats": {{"Passing Yards": 1650, "Total TDs": 18}},
    "profile_url": "https://www.maxpreps.com/...",
    "reason": "1-sentence MaxPreps varsity stat summary"
  }}
]"""
    raw_list = _call_gemini_grounded_json(prompt, temperature=0.15)
    if not isinstance(raw_list, list):
        return []
    results = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("username") or "").strip()
        if not name:
            continue
        results.append({
            "username": name,
            "school": str(item.get("school") or "High School").strip(),
            "position": str(item.get("position") or position).strip(),
            "stat_label": str(item.get("stat_label") or "Season Yards").strip(),
            "stat_value": float(item.get("stat_value") or 0),
            "diff": 0.0,
            "all_stats": item.get("all_stats") if isinstance(item.get("all_stats"), dict) else {},
            "profile_url": str(item.get("profile_url") or "https://www.maxpreps.com").strip(),
            "reason": str(item.get("reason") or f"{name} on MaxPreps.").strip(),
        })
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
                '<meta name="description" content="Football Rivals: Match with players near your MaxPreps stats, log lifts, turf sprints, and film, and race weekly grind." />\n'
                '<meta name="apple-mobile-web-app-capable" content="yes" />\n'
                '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />\n'
                '<meta name="apple-mobile-web-app-title" content="Football Rivals" />\n'
                '<meta name="theme-color" content="#0f172a" />\n'
                f"{icon_tag}"
                f'<link rel="canonical" href="{SITE_URL}/" />\n'
                "</head>"
            )
            html = html.replace("</head>", seo_head)
        html = re.sub(
            r"<noscript>.*?</noscript>",
            "<noscript>Football Rivals — Match your MaxPreps stats, log weight-room lifts & turf sprints, and race weekly grind head-to-head.</noscript>",
            html,
            flags=re.DOTALL,
        )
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

CONTEST_MODES = ["Weekly Grind XP", "Active Days", "Weight Room Volume (lbs)", "Equalizer Points"]

WORKOUT_TYPE_MULTIPLIERS = {
    "Weight Room (Lift)": 1.15,
    "Turf / Speed & Agility": 1.20,
    "Team Practice / Pads": 1.10,
    "Film Study & Chalk Talk": 0.90,
    "Friday Night Game": 1.35,
}

SURFACE_MULTIPLIERS = {
    "FieldTurf / Stadium": 1.05,
    "Natural Grass": 1.10,
    "Weight Room": 1.00,
    "Track / Hill Sprints": 1.15,
    "Film Room": 0.95,
}

REACTION_OPTIONS = ["Hit Stick", "D1 Bound", "Grind", "Friday Ready"]

FOOTBALL_PRESETS = {
    "Upper Body Power": {
        "w_type": "Weight Room (Lift)",
        "surface": "Weight Room",
        "duration_min": 60,
        "tonnage_lbs": 12500,
        "turf_yards": 200,
        "rpe": 8,
        "notes": "Bench Press 4x5, Incline DB 3x8, Weighted Pull-Ups, Core",
    },
    "Lower Body Explosive": {
        "w_type": "Weight Room (Lift)",
        "surface": "Weight Room",
        "duration_min": 65,
        "tonnage_lbs": 16500,
        "turf_yards": 300,
        "rpe": 9,
        "notes": "Back Squat 4x5, Power Clean 5x3, RDL 3x8, Box Jumps",
    },
    "Speed & 40-Yard": {
        "w_type": "Turf / Speed & Agility",
        "surface": "FieldTurf / Stadium",
        "duration_min": 50,
        "tonnage_lbs": 0,
        "turf_yards": 1600,
        "rpe": 8,
        "notes": "10-yd starts x6, flying 20s x4, 5-10-5 pro agility, W-drills",
    },
    "Film Session": {
        "w_type": "Film Study & Chalk Talk",
        "surface": "Film Room",
        "duration_min": 45,
        "tonnage_lbs": 0,
        "turf_yards": 0,
        "rpe": 3,
        "notes": "Opponent coverage tendencies & 3rd-down blitz pickups",
    },
    "Game Night": {
        "w_type": "Friday Night Game",
        "surface": "Natural Grass",
        "duration_min": 120,
        "tonnage_lbs": 0,
        "turf_yards": 3500,
        "rpe": 10,
        "notes": "Varsity game snaps — official MaxPreps stats:",
    },
}

COLLEGE_COMBINE_STANDARDS = {
    "QB": {"D1 FBS": "4.62s 40 | 255 Bench | 375 Squat", "D1 FCS / D2": "4.72s 40 | 235 Bench | 345 Squat", "D3 / NAIA": "4.85s 40 | 215 Bench | 315 Squat"},
    "RB": {"D1 FBS": "4.48s 40 | 285 Bench | 435 Squat", "D1 FCS / D2": "4.56s 40 | 265 Bench | 405 Squat", "D3 / NAIA": "4.68s 40 | 240 Bench | 365 Squat"},
    "WR": {"D1 FBS": "4.45s 40 | 245 Bench | 365 Squat", "D1 FCS / D2": "4.54s 40 | 225 Bench | 340 Squat", "D3 / NAIA": "4.65s 40 | 205 Bench | 310 Squat"},
    "TE": {"D1 FBS": "4.66s 40 | 305 Bench | 445 Squat", "D1 FCS / D2": "4.76s 40 | 280 Bench | 415 Squat", "D3 / NAIA": "4.90s 40 | 255 Bench | 375 Squat"},
    "OL": {"D1 FBS": "5.10s 40 | 355 Bench | 495 Squat", "D1 FCS / D2": "5.22s 40 | 325 Bench | 460 Squat", "D3 / NAIA": "5.40s 40 | 295 Bench | 415 Squat"},
    "DL": {"D1 FBS": "4.82s 40 | 345 Bench | 485 Squat", "D1 FCS / D2": "4.94s 40 | 315 Bench | 450 Squat", "D3 / NAIA": "5.12s 40 | 285 Bench | 405 Squat"},
    "LB": {"D1 FBS": "4.60s 40 | 315 Bench | 455 Squat", "D1 FCS / D2": "4.69s 40 | 290 Bench | 425 Squat", "D3 / NAIA": "4.82s 40 | 265 Bench | 385 Squat"},
    "DB": {"D1 FBS": "4.46s 40 | 255 Bench | 375 Squat", "D1 FCS / D2": "4.55s 40 | 235 Bench | 350 Squat", "D3 / NAIA": "4.66s 40 | 215 Bench | 320 Squat"},
    "K/P": {"D1 FBS": "4.82s 40 | 225 Bench | 325 Squat", "D1 FCS / D2": "4.92s 40 | 205 Bench | 300 Squat", "D3 / NAIA": "5.05s 40 | 185 Bench | 275 Squat"},
    "ATH": {"D1 FBS": "4.50s 40 | 275 Bench | 415 Squat", "D1 FCS / D2": "4.59s 40 | 255 Bench | 385 Squat", "D3 / NAIA": "4.70s 40 | 230 Bench | 350 Squat"},
}


# ---------------------------------------------------------
# SEO Metadata & PWA Manifest Injector
# ---------------------------------------------------------
def inject_seo_and_pwa():
    icon_192 = _build_pwa_icon_b64(192)
    icon_512 = _build_pwa_icon_b64(512)
    manifest_obj = {
        "name": "Football Rivals",
        "short_name": "FootballRivals",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "description": "Match your MaxPreps stats and race weekly football training grind head-to-head.",
        "icons": [],
    }
    if icon_192:
        manifest_obj["icons"].append({"src": f"data:image/png;base64,{icon_192}", "sizes": "192x192", "type": "image/png"})
    if icon_512:
        manifest_obj["icons"].append({"src": f"data:image/png;base64,{icon_512}", "sizes": "512x512", "type": "image/png"})
    manifest_b64 = base64.b64encode(json.dumps(manifest_obj).encode("utf-8")).decode("utf-8")

    schema_json = {
        "@context": "https://schema.org",
        "@type": "WebApplication",
        "name": "Football Rivals",
        "url": SITE_URL,
        "applicationCategory": "SportsApplication",
        "operatingSystem": "Web, iOS, Android",
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        "description": "Competitive high school football training log, MaxPreps rival matcher, 40-yard dash showdown, and team hub.",
    }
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
          let ld = head.querySelector('script[type="application/ld+json"]');
          if (!ld) {{
            ld = doc.createElement('script');
            ld.setAttribute('type', 'application/ld+json');
            head.appendChild(ld);
          }}
          ld.textContent = {json.dumps(json.dumps(schema_json))};
        }} catch(e) {{}}
      }})();
    </script>
    """
    components.html(seo_html, height=0)


# ---------------------------------------------------------
# Photo Compressor (Auto-Rotate + 1080px JPEG)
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
        <button onclick="startDash()" style="background:#d97706; color:#fff; border:none; padding:7px 14px; border-radius:6px; font-weight:600; cursor:pointer;">Replay 40-Yard Dash</button>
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
# 12-Week Football Grind Heatmap
# ---------------------------------------------------------
def render_training_heatmap(workouts_rows, today_dt):
    day_xp = {}
    for w in workouts_rows:
        d = parse_date_safe(w[1])
        day_xp[d] = day_xp.get(d, 0) + int(w[7] or 0)

    curr_wk = get_week_start(today_dt)
    start_grid = curr_wk - timedelta(days=7 * 11)

    cells_html = []
    for w in range(12):
        col_html = ['<div style="display:flex; flex-direction:column; gap:4px;">']
        for dow in range(7):
            cell_dt = start_grid + timedelta(days=(w * 7 + dow))
            xp = day_xp.get(cell_dt, 0)
            if xp <= 0:
                bg = "#1e293b"
            elif xp < 450:
                bg = "#92400e"
            elif xp < 900:
                bg = "#d97706"
            else:
                bg = "#38bdf8"
            title_str = f"{cell_dt}: {xp:,} XP"
            col_html.append(
                f'<div title="{title_str}" style="width:16px; height:16px; border-radius:3px; background:{bg}; border:1px solid #334155;"></div>'
            )
        col_html.append("</div>")
        cells_html.append("".join(col_html))

    grid_html = f"""
    <div style="background:#131c31; border:1px solid #334155; border-radius:8px; padding:12px;">
      <div style="font-size:13px; font-weight:600; color:#f8fafc; margin-bottom:8px;">
        12-Week Grind Heatmap <span style="color:#94a3b8; font-weight:400;">(Amber = Lift/Film • Sky = 900+ XP Heavy Session / Game Night)</span>
      </div>
      <div style="display:flex; gap:5px; overflow-x:auto;">
        {"".join(cells_html)}
      </div>
    </div>
    """
    st.markdown(grid_html, unsafe_allow_html=True)


# ---------------------------------------------------------
# 1080x1920 PNG Story Card Generator (Instagram / Snapchat)
# ---------------------------------------------------------
def generate_story_card_png(title: str, subtitle: str, rows: list[tuple[str, str]]):
    if not HAS_PIL:
        return None
    img = Image.new("RGB", (1080, 1920), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)

    try:
        font_lg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 58)
        font_md = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 40)
        font_sm = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 32)
    except Exception:
        font_lg = ImageFont.load_default()
        font_md = ImageFont.load_default()
        font_sm = ImageFont.load_default()

    draw.rectangle([60, 120, 1020, 320], fill=(30, 41, 59), outline=(217, 119, 6), width=5)
    draw.text((100, 155), title, fill=(248, 250, 252), font=font_lg)
    draw.text((100, 240), subtitle, fill=(251, 191, 36), font=font_sm)

    y = 400
    for label, val in rows:
        draw.rounded_rectangle([60, y, 1020, y + 185], radius=16, fill=(30, 41, 59))
        draw.text((100, y + 32), label, fill=(148, 163, 184), font=font_sm)
        draw.text((100, y + 92), val, fill=(248, 250, 252), font=font_md)
        y += 225

    draw.text((270, 1780), SITE_DISPLAY, fill=(251, 191, 36), font=font_md)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------
# Timezone, Auth Tokens & Database Setup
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
            goal_game_name TEXT DEFAULT '',
            goal_game_date TEXT DEFAULT '',
            is_ai_rival INTEGER DEFAULT 0,
            last_stat_sync TEXT DEFAULT '',
            stats_locked INTEGER DEFAULT 0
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
            cleat_gear TEXT DEFAULT '',
            surface TEXT DEFAULT 'FieldTurf / Stadium',
            photo_b64 TEXT DEFAULT '',
            is_public INTEGER DEFAULT 1,
            tagged_players TEXT DEFAULT ''
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS combine_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            metric_name TEXT NOT NULL,
            metric_val REAL NOT NULL,
            recorded_date TEXT NOT NULL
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
        CREATE TABLE IF NOT EXISTS rival_challenges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            creator TEXT NOT NULL,
            rival TEXT NOT NULL,
            title TEXT NOT NULL,
            target_val REAL NOT NULL,
            week_start TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS gear_cleats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            gear_name TEXT NOT NULL,
            initial_sessions INTEGER DEFAULT 0,
            price REAL DEFAULT 0.0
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
        CREATE TABLE IF NOT EXISTS crew_goals (
            team TEXT PRIMARY KEY,
            goal_title TEXT NOT NULL,
            target_xp REAL NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS team_polls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team TEXT NOT NULL,
            question TEXT NOT NULL,
            opt_a TEXT NOT NULL,
            opt_b TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS team_poll_votes (
            poll_id INTEGER NOT NULL,
            voter TEXT NOT NULL,
            choice TEXT NOT NULL,
            PRIMARY KEY (poll_id, voter)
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

    for alter_sql in [
        "ALTER TABLE users ADD COLUMN goal_game_name TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN goal_game_date TEXT DEFAULT ''",
        "ALTER TABLE users ADD COLUMN stats_locked INTEGER DEFAULT 0",
        "ALTER TABLE workouts ADD COLUMN cleat_gear TEXT DEFAULT ''",
        "ALTER TABLE workouts ADD COLUMN surface TEXT DEFAULT 'FieldTurf / Stadium'",
        "ALTER TABLE workouts ADD COLUMN tagged_players TEXT DEFAULT ''",
    ]:
        try:
            cur.execute(alter_sql)
        except Exception:
            pass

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


def make_watch_token(username: str) -> str:
    secret = os.environ.get("TURSO_AUTH_TOKEN", "footballrivals-secret-salt")
    raw = f"{username.strip().lower()}:{secret}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def make_remember_token(username: str, days: int = 30) -> str:
    secret = os.environ.get("TURSO_AUTH_TOKEN", "footballrivals-secret-salt").encode("utf-8")
    exp = int((datetime.utcnow() + timedelta(days=days)).timestamp())
    payload = f"{username.strip()}:{exp}"
    sig = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return base64.urlsafe_b64encode(f"{payload}:{sig}".encode("utf-8")).decode("utf-8")


def verify_remember_token(token: str) -> str | None:
    if not token:
        return None
    try:
        decoded = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        username, exp_str, sig = decoded.rsplit(":", 2)
        if int(exp_str) < int(datetime.utcnow().timestamp()):
            return None
        secret = os.environ.get("TURSO_AUTH_TOKEN", "footballrivals-secret-salt").encode("utf-8")
        expected_sig = hmac.new(secret, f"{username}:{exp_str}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        if hmac.compare_digest(sig, expected_sig):
            return username
    except Exception:
        return None
    return None


def calculate_workout_xp(w_type: str, duration_min: float, tonnage_lbs: float, turf_yards: float, rpe: int, surface: str = "FieldTurf / Stadium") -> int:
    mult = WORKOUT_TYPE_MULTIPLIERS.get(w_type, 1.0) * SURFACE_MULTIPLIERS.get(surface, 1.0)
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


def compute_acwr_load(workouts_rows, today_dt) -> tuple[int, int, float]:
    last_7_load = sum(
        int(w[3] or 0) * int(w[6] or 5)
        for w in workouts_rows
        if 0 <= (today_dt - parse_date_safe(w[1])).days <= 6
    )
    last_28_load = sum(
        int(w[3] or 0) * int(w[6] or 5)
        for w in workouts_rows
        if 0 <= (today_dt - parse_date_safe(w[1])).days <= 27
    )
    chronic_avg = last_28_load / 4.0
    ratio = round(last_7_load / max(chronic_avg, 100.0), 2) if chronic_avg > 0 else 1.0
    return last_7_load, int(round(chronic_avg)), ratio


def compute_rivalry_series_record(my_workouts, riv_workouts, today_dt, weeks_back: int = 8) -> tuple[int, int, int, int]:
    wins, losses, ties = 0, 0, 0
    consecutive_wins = 0
    streak_broken = False
    curr_wk = get_week_start(today_dt)
    for w in range(weeks_back):
        w_start = curr_wk - timedelta(days=7 * w)
        w_end = w_start + timedelta(days=6)
        m_xp = sum(int(x[7] or 0) for x in my_workouts if w_start <= parse_date_safe(x[1]) <= w_end)
        r_xp = sum(int(x[5] or 0) for x in riv_workouts if w_start <= parse_date_safe(x[0]) <= w_end)
        if m_xp == 0 and r_xp == 0:
            continue
        if m_xp > r_xp:
            wins += 1
            if not streak_broken:
                consecutive_wins += 1
        elif r_xp > m_xp:
            losses += 1
            streak_broken = True
        else:
            ties += 1
            streak_broken = True
    return wins, losses, ties, consecutive_wins


def compute_last_week_recap(my_workouts, riv_workouts, today_dt) -> tuple[int, int]:
    curr_wk = get_week_start(today_dt)
    last_start = curr_wk - timedelta(days=7)
    last_end = curr_wk - timedelta(days=1)
    my_last = sum(int(x[7] or 0) for x in my_workouts if last_start <= parse_date_safe(x[1]) <= last_end)
    riv_last = sum(int(x[5] or 0) for x in riv_workouts if last_start <= parse_date_safe(x[0]) <= last_end)
    return my_last, riv_last


def compute_earned_badges(total_xp: int, streak_days: int, session_count: int, total_tonnage: float) -> list[str]:
    badges = []
    if session_count >= 1:
        badges.append("First Practice")
    if streak_days >= 7:
        badges.append("7-Day Iron Streak")
    if streak_days >= 30:
        badges.append("30-Day Camp Grinder")
    if total_tonnage >= 50000:
        badges.append("50K Lb Club")
    if total_tonnage >= 250000:
        badges.append("Quarter-Million Tonnage")
    if total_xp >= 10000:
        badges.append("10,000 XP Varsity")
    if total_xp >= 50000:
        badges.append("50,000 XP All-American")
    return badges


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
            "UPDATE users SET team = COALESCE(NULLIF(team, ''), ?), position = ?, maxpreps_stats_json = ?, last_stat_sync = ? WHERE username = ? AND COALESCE(stats_locked, 0) = 0",
            (school, pos, stats_json, datetime.utcnow().strftime("%Y-%m-%d %H:%M"), uname),
        )
    try:
        conn.commit()
    except Exception:
        pass
    safe_sync(conn)


def render_help_center(webhook_url: str = ""):
    with st.popover("Help & Sync", use_container_width=False):
        turso_url = os.getenv("TURSO_DATABASE_URL", "").strip()
        turso_token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
        status_label = "Turso Cloud Active" if (turso_url and turso_token) else "Local SQLite Mode"
        st.markdown(
            f"""
            <div class="white-card" style="background-color:#FFFFFF; border:1px solid #000000; border-radius:6px; padding:0.5rem 0.75rem; font-size:0.85rem; margin-bottom:0.6rem;">
                <strong>Database:</strong> {status_label}
            </div>
            """,
            unsafe_allow_html=True,
        )
        h1, h2 = st.tabs(["iOS Shortcut", "Install App"])
        with h1:
            st.markdown("Trigger this URL from **Apple Shortcuts** (`Get Contents of URL`) after practice or lifting:")
            if webhook_url:
                st.code(webhook_url, language="text")
        with h2:
            st.markdown("**iPhone (Safari):** Tap Share (`↑`) → **Add to Home Screen**.\n\n**Android (Chrome):** Tap `⋮` → **Install App**.")


def render_football_calculators(default_40: float = 4.75, default_bench: float = 225.0, default_squat: float = 315.0):
    c_tab1, c_tab2, c_tab3, c_tab4 = st.tabs([
        "1-Rep Max & Power-to-Weight",
        "40-Yard Dash & MPH Speed",
        "College Recruiting Benchmarks",
        "Combine Warm-Up Checklist",
    ])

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
        m1, m2, m3 = st.columns(3)
        m1.metric("Estimated 1-Rep Max (Epley)", f"{est_1rm} lbs")
        m2.metric("Relative Strength Ratio", f"{rel_strength}x BW")
        m3.metric("85% Working Set (4x4)", f"{round(est_1rm * 0.85)} lbs")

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
                "D1 FBS Target": stds["D1 FBS"],
                "D1 FCS / D2": stds["D1 FCS / D2"],
                "D3 / NAIA": stds["D3 / NAIA"],
            })
        st.dataframe(pd.DataFrame(rec_rows), use_container_width=True, hide_index=True)

    with c_tab4:
        steps = [
            "T-60 min: Hydrate (16 oz electrolytes) & tape ankles/wrists",
            "T-45 min: 8-min dynamic turf warm-up (high knees, carioca, hip openers)",
            "T-30 min: Explosive CNS primer (3x broad jumps + 3x pogo hops)",
            "T-15 min: Put on cleats + 3x 15-yard progressive build-up sprints",
            "T-5 min: Two-point stance check at start line",
        ]
        for idx, s in enumerate(steps):
            st.checkbox(s, key=f"fb_wu_{idx}")


# ---------------------------------------------------------
# App Initialization, Watch Webhook & Remember-Me Session
# ---------------------------------------------------------
init_db()
inject_seo_and_pwa()

if st.query_params.get("watch_log") == "1":
    w_user = st.query_params.get("user", "").strip()
    w_tok = st.query_params.get("token", "").strip()
    try:
        w_dur = float(st.query_params.get("min", "45"))
        w_yds = float(st.query_params.get("yds", "1000"))
    except ValueError:
        w_dur, w_yds = 45.0, 1000.0
    if w_user and hmac.compare_digest(w_tok, make_watch_token(w_user)):
        conn_w = get_db(sync_first=True)
        cur_w = conn_w.cursor()
        xp_w = calculate_workout_xp("Turf / Speed & Agility", w_dur, 0.0, w_yds, 7)
        cur_w.execute(
            "INSERT INTO workouts (username, workout_date, workout_type, duration_min, turf_yards, rpe, xp_earned, notes, is_public) VALUES (?, ?, 'Turf / Speed & Agility', ?, ?, 7, ?, 'Apple Watch Practice Log', 1)",
            (w_user, str(get_local_today()), w_dur, w_yds, xp_w),
        )
        try:
            conn_w.commit()
        except Exception:
            pass
        safe_sync(conn_w)
        st.session_state["user"] = w_user
        st.toast(f"Watch session logged (+{xp_w} XP)!")
    try:
        for k in ["watch_log", "user", "token", "min", "yds"]:
            if k in st.query_params:
                del st.query_params[k]
    except Exception:
        pass

if "user" not in st.session_state:
    st.session_state["user"] = None
if "remember_token_to_save" not in st.session_state:
    st.session_state["remember_token_to_save"] = None
if "clear_remember_token" not in st.session_state:
    st.session_state["clear_remember_token"] = False
if "pending_rival" not in st.session_state:
    st.session_state["pending_rival"] = ""
if "pending_pos" not in st.session_state:
    st.session_state["pending_pos"] = "QB"

url_rem_tok = st.query_params.get("rem", "").strip()
if not st.session_state["user"] and url_rem_tok:
    valid_u = verify_remember_token(url_rem_tok)
    if valid_u:
        st.session_state["user"] = valid_u
    try:
        del st.query_params["rem"]
    except Exception:
        pass

if st.session_state.get("clear_remember_token"):
    components.html("<script>try{window.parent.localStorage.removeItem('fr_rem_tok');}catch(e){}</script>", height=0)
    st.session_state["clear_remember_token"] = False
elif st.session_state.get("remember_token_to_save"):
    tok_js = json.dumps(st.session_state["remember_token_to_save"])
    components.html(f"<script>try{{window.parent.localStorage.setItem('fr_rem_tok', {tok_js});}}catch(e){{}}</script>", height=0)
    st.session_state["remember_token_to_save"] = None
elif not st.session_state["user"] and not url_rem_tok:
    components.html(
        """
        <script>
          try {
            const tok = window.parent.localStorage.getItem('fr_rem_tok');
            if (tok) {
              const u = new URL(window.parent.location.href);
              if (!u.searchParams.get('rem')) {
                u.searchParams.set('rem', tok);
                window.parent.location.replace(u.toString());
              }
            }
          } catch(e) {}
        </script>
        """,
        height=0,
    )

query_crew = st.query_params.get("crew", "").strip()

st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
    html, body, [class*="css"] { font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif; }
    .stApp, [data-testid="stAppViewContainer"], [data-testid="stHeader"], [data-testid="stSidebar"] {
        background-color: #0f172a !important;
        color: #f8fafc !important;
    }
    .stApp p, .stApp span, .stApp label, .stApp h1, .stApp h2, .stApp h3, .stApp h4,
    .stApp li, .stApp small, .stApp strong, .stApp em,
    .stApp div[data-testid="stCaptionContainer"],
    .stApp div[data-testid="stMetricValue"],
    .stApp div[data-testid="stMetricLabel"] {
        color: #f8fafc !important;
    }
    [data-testid="stAlert"] p, [data-testid="stAlert"] span, [data-testid="stAlert"] strong { color: #000000 !important; }
    .white-card, .white-card div, .white-card span, .white-card strong, .white-card a, .white-card p { color: #000000 !important; }
    [data-testid="stMetricValue"] { font-variant-numeric: tabular-nums; font-weight: 700 !important; }
    input, textarea, [data-baseweb="select"] > div, [data-baseweb="input"] > div {
        background-color: #1e293b !important; color: #f8fafc !important; border: 1px solid #334155 !important; border-radius: 6px !important;
    }
    [data-baseweb="popover"], [data-baseweb="menu"], ul[role="listbox"], li[role="option"] {
        background-color: #1e293b !important; color: #f8fafc !important;
    }
    button[kind="secondary"], button[kind="primary"], [data-testid="stFormSubmitButton"] button,
    [data-testid="stDownloadButton"] button, [data-testid="stPopover"] button {
        background-color: #1e293b !important; color: #f8fafc !important; border: 1px solid #475569 !important; border-radius: 6px !important; font-weight: 600 !important;
    }
    button[kind="primary"], [data-testid="stFormSubmitButton"] button[kind="primary"] {
        background-color: #d97706 !important; border-color: #d97706 !important; color: #ffffff !important;
    }
    [data-testid="stExpander"], [data-testid="stForm"], [data-testid="stVerticalBlockBorderWrapper"] {
        background-color: #131c31 !important; border-color: #334155 !important; border-radius: 8px !important;
    }
    button[data-baseweb="tab"][aria-selected="true"] p { color: #fbbf24 !important; font-weight: 700 !important; }
    code { background-color: #1e293b !important; color: #fbbf24 !important; border: 1px solid #334155; }
    </style>
    """,
    unsafe_allow_html=True,
)

hdr_left, hdr_right = st.columns([4, 1.2])
with hdr_left:
    st.title("Football Rivals")
    st.caption("Match your MaxPreps stats. Race weekly weight-room & turf grind.")
with hdr_right:
    st.write("")
    active_webhook = ""
    if st.session_state["user"]:
        u_curr = st.session_state["user"]
        active_webhook = f"{SITE_URL}/?watch_log=1&user={u_curr}&token={make_watch_token(u_curr)}&min=45&yds=1200"
    render_help_center(active_webhook)

# ---------------------------------------------------------
# Logged-Out Landing View (MaxPreps Rival Finder + Auth + Leaderboard)
# ---------------------------------------------------------
if not st.session_state["user"]:
    match_col, auth_col = st.columns([1.15, 1.0])

    with match_col:
        with st.container(border=True):
            st.subheader("1. Find Your MaxPreps Rival")
            match_mode = st.radio("Mode", ["Match by Position & Stats", "Search Name / School"], horizontal=True, key="mp_guest_mode")

            if match_mode == "Match by Position & Stats":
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
            else:
                m1, m2, m3 = st.columns([2.0, 0.9, 1.1])
                with m1:
                    q_name = st.text_input("Player Name or High School", placeholder="e.g., Ramona Bulldogs...", key="mp_guest_q")
                with m2:
                    q_pos = st.selectbox("Pos", POSITIONS, key="mp_guest_q_pos")
                with m3:
                    st.write("")
                    st.write("")
                    if st.button("Search", type="primary", use_container_width=True):
                        conn_g = get_db(sync_first=True)
                        cur_g = conn_g.cursor()
                        web_hits = search_maxpreps_by_name_or_school(q_name, position=q_pos)
                        for h in web_hits:
                            persist_maxpreps_rival(conn_g, cur_g, h)
                        if web_hits:
                            st.session_state["mp_guest_cands"] = web_hits
                            st.session_state["mp_guest_picked"] = web_hits[0]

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
            t_up, t_in, t_rst = st.tabs(["Create Account", "Sign In", "Reset Password"])
            with t_up:
                with st.form("fb_signup"):
                    u_new = st.text_input("Player Name / Username")
                    p_new = st.text_input("Password", type="password")
                    pin_new = st.text_input("4-Digit Recovery PIN", max_chars=6, placeholder="e.g., 2027")
                    team_new = st.text_input("High School / Club Team", value=query_crew, placeholder="e.g., Ramona Bulldogs")
                    pos_new = st.selectbox("Primary Position", POSITIONS, index=POSITIONS.index(st.session_state["pending_pos"]))
                    rem_up = st.checkbox("Remember me for 30 days", value=True, key="fb_rem_up")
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
                                if rem_up:
                                    st.session_state["remember_token_to_save"] = make_remember_token(u_new.strip())
                                st.rerun()

            with t_in:
                with st.form("fb_signin"):
                    u_in = st.text_input("Username")
                    p_in = st.text_input("Password", type="password")
                    rem_in = st.checkbox("Remember me for 30 days", value=True, key="fb_rem_in")
                    if st.form_submit_button("Sign In", type="primary", use_container_width=True):
                        conn = get_db(sync_first=True)
                        cur = conn.cursor()
                        cur.execute("SELECT username, password_hash FROM users WHERE username = ?", (u_in.strip(),))
                        row = cur.fetchone()
                        if row and verify_password(p_in, row[1]):
                            st.session_state["user"] = row[0]
                            if rem_in:
                                st.session_state["remember_token_to_save"] = make_remember_token(row[0])
                            st.rerun()
                        else:
                            st.error("Invalid username or password.")

            with t_rst:
                with st.form("fb_reset_pw"):
                    r_u = st.text_input("Username")
                    r_pin = st.text_input("Recovery PIN", type="password", max_chars=6)
                    r_np = st.text_input("New Password", type="password")
                    if st.form_submit_button("Reset Password", type="primary", use_container_width=True):
                        conn = get_db(sync_first=True)
                        cur = conn.cursor()
                        cur.execute("SELECT username, COALESCE(recovery_pin_hash, '') FROM users WHERE username = ?", (r_u.strip(),))
                        rr = cur.fetchone()
                        if not rr or not verify_password(r_pin.strip(), rr[1]):
                            st.error("Invalid username or Recovery PIN.")
                        elif len(r_np) < 4:
                            st.error("Password must be at least 4 characters.")
                        else:
                            cur.execute("UPDATE users SET password_hash = ? WHERE username = ?", (hash_password(r_np), rr[0]))
                            try:
                                conn.commit()
                            except Exception:
                                pass
                            safe_sync(conn)
                            st.success("Password updated! Switch to Sign In.")

    st.divider()
    l_col, r_col = st.columns([1.05, 1.15])
    with l_col:
        conn = get_db()
        cur = conn.cursor()
        st.subheader(f"{query_crew} Leaderboard" if query_crew else "Grind Leaderboard")
        if query_crew:
            cur.execute("""
                SELECT u.username, u.position, COALESCE(SUM(w.xp_earned), 0) as xp, COUNT(w.id) as sessions
                FROM users u LEFT JOIN workouts w ON u.username = w.username
                WHERE u.team = ? GROUP BY u.username, u.position ORDER BY xp DESC LIMIT 15
            """, (query_crew,))
        else:
            cur.execute("""
                SELECT u.username, u.position, COALESCE(SUM(w.xp_earned), 0) as xp, COUNT(w.id) as sessions
                FROM users u LEFT JOIN workouts w ON u.username = w.username
                WHERE COALESCE(u.is_ai_rival, 0) = 0 GROUP BY u.username, u.position ORDER BY xp DESC LIMIT 10
            """)
        leaders = cur.fetchall()
        if leaders:
            st.dataframe(pd.DataFrame(leaders, columns=["Player", "Pos", "Total XP", "Sessions"]), use_container_width=True, hide_index=True)
        else:
            st.caption("Create an account to claim #1 on the leaderboard.")

    with r_col:
        st.subheader("Recent Locker Room Activity")
        cur.execute("""
            SELECT w.username, u.team, u.position, w.workout_date, w.workout_type, w.duration_min, w.xp_earned, w.notes, COALESCE(w.photo_b64, '')
            FROM workouts w JOIN users u ON w.username = u.username
            WHERE COALESCE(w.is_public, 1) = 1 ORDER BY w.workout_date DESC, w.id DESC LIMIT 5
        """)
        for p_u, p_t, p_p, p_d, p_tp, p_dur, p_xp, p_nt, p_ph in cur.fetchall():
            with st.container(border=True):
                st.markdown(f"**{p_u}** • `{p_p}` {f'({p_t})' if p_t else ''} • `{p_d}`")
                st.caption(f"{p_tp} • {int(p_dur)} min • +{p_xp:,} XP")
                if p_nt:
                    st.write(p_nt)
                if p_ph:
                    st.image(base64.b64decode(p_ph), use_container_width=True)

    with st.expander("Football Combine, 1-Rep Max & Recruiting Benchmarks", expanded=False):
        render_football_calculators()
    st.stop()
# =========================================================
# LOGGED-IN APPLICATION (FULL FOOTBALL RIVALS)
# =========================================================
user = st.session_state["user"]
conn = get_db(sync_first=True)
cur = conn.cursor()

cur.execute("""
    SELECT team, position, grad_year, forty_yd, bench_max, squat_max, clean_max,
           vertical_in, maxpreps_stats_json, rival, rivals_list, contest_mode,
           weekly_xp_goal, goal_game_name, goal_game_date
    FROM users WHERE username = ?
""", (user,))
profile_row = cur.fetchone()
if not profile_row:
    st.session_state["user"] = None
    st.rerun()

(
    my_team, my_pos, my_grad, my_40, my_bench, my_squat, my_clean,
    my_vert, my_stats_json, legacy_rival, rivals_list_json, my_contest_mode,
    my_weekly_xp_goal, my_goal_game, my_goal_date,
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

# Top User & Active Rival Selector Bar
top_u1, top_u2, top_u3, top_u4 = st.columns([2.8, 1.4, 1.1, 0.8])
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
    mode_idx = CONTEST_MODES.index(my_contest_mode) if my_contest_mode in CONTEST_MODES else 0
    selected_mode = st.selectbox("Contest Mode", CONTEST_MODES, index=mode_idx, key="contest_mode_sel", label_visibility="collapsed")
    if selected_mode != my_contest_mode:
        cur.execute("UPDATE users SET contest_mode = ? WHERE username = ?", (selected_mode, user))
        try:
            conn.commit()
        except Exception:
            pass
        safe_sync(conn)
with top_u4:
    if st.button("Sign Out", use_container_width=True):
        st.session_state["user"] = None
        st.session_state["clear_remember_token"] = True
        st.rerun()

# Fetch User Workouts
cur.execute("""
    SELECT id, workout_date, workout_type, duration_min, tonnage_lbs, turf_yards,
           rpe, xp_earned, notes, COALESCE(cleat_gear, ''), COALESCE(surface, 'FieldTurf / Stadium'),
           COALESCE(photo_b64, ''), COALESCE(is_public, 1), COALESCE(tagged_players, '')
    FROM workouts
    WHERE username = ?
    ORDER BY workout_date DESC, id DESC
""", (user,))
my_workouts = cur.fetchall()

today = get_local_today()
week_start = get_week_start(today)

my_total_xp = sum(int(w[7] or 0) for w in my_workouts)
my_total_tonnage = sum(float(w[4] or 0.0) for w in my_workouts)
my_rank_title, my_next_xp = compute_player_tier(my_total_xp)
my_streak = calculate_streak([w[1] for w in my_workouts])
acute_load, chronic_load, acwr_ratio = compute_acwr_load(my_workouts, today)
earned_badges = compute_earned_badges(my_total_xp, my_streak, len(my_workouts), my_total_tonnage)

my_week_workouts = [w for w in my_workouts if parse_date_safe(w[1]) >= week_start]
my_week_xp = sum(int(w[7] or 0) for w in my_week_workouts)
my_week_tonnage = int(round(sum(float(w[4] or 0.0) for w in my_week_workouts)))
my_week_yards = int(round(sum(float(w[5] or 0.0) for w in my_week_workouts)))
my_week_days = len({parse_date_safe(w[1]) for w in my_week_workouts})

# Rival Data & Series History
riv_workouts_all = []
riv_profile_row = None
if active_rival:
    cur.execute(
        "SELECT team, position, forty_yd, bench_max, squat_max, clean_max, vertical_in, maxpreps_stats_json, COALESCE(stats_locked, 0) FROM users WHERE username = ?",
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

# Equalizer Handicap Adjustment (scales XP relative to 4-week rolling baseline)
my_28_xp = sum(int(w[7] or 0) for w in my_workouts if 0 <= (today - parse_date_safe(w[1])).days <= 27) / 4.0
riv_28_xp = sum(int(w[5] or 0) for w in riv_workouts_all if 0 <= (today - parse_date_safe(w[0])).days <= 27) / 4.0
my_eq_pts = int(round((my_week_xp / max(my_28_xp, 500.0)) * 1000))
riv_eq_pts = int(round((riv_week_xp / max(riv_28_xp, 500.0)) * 1000))

# Incoming Nudges & Monday Weekly Crown Banner
cur.execute("SELECT id, sender, message, created_at FROM nudges WHERE receiver = ? ORDER BY id DESC LIMIT 2", (user,))
incoming_nudges = cur.fetchall()
if incoming_nudges:
    st.info(f"Locker Room Nudge from **{incoming_nudges[0][1]}** ({incoming_nudges[0][3]}): \"{incoming_nudges[0][2]}\"")

if active_rival:
    my_last_wk, riv_last_wk = compute_last_week_recap(my_workouts, riv_workouts_all, today)
    w_rec, l_rec, t_rec, win_streak = compute_rivalry_series_record(my_workouts, riv_workouts_all, today)
    if today.weekday() == 0 and (my_last_wk > 0 or riv_last_wk > 0):
        if my_last_wk > riv_last_wk:
            st.success(f"Monday Weekly Crown: You defeated **{active_rival}** last week ({my_last_wk:,} vs {riv_last_wk:,} XP)! Series: {w_rec}-{l_rec}-{t_rec}.")
        elif riv_last_wk > my_last_wk:
            st.warning(f"Monday Weekly Recap: **{active_rival}** took last week ({riv_last_wk:,} vs {my_last_wk:,} XP). New week starts now—take the crown back!")
    if win_streak >= 3:
        st.info(f"Rivalry Streak Alert: You are on a **{win_streak}-week win streak** over {active_rival}!")

# Primary Navigation Tabs
tab_dash, tab_rivals, tab_log, tab_team, tab_profile = st.tabs([
    "Dashboard & Feed",
    "Rivals & 40-Yd Showdown",
    "Log Workout",
    "Team Hub",
    "Profile & Analytics",
])


# =========================================================
# TAB 1: DASHBOARD, WEEKLY RACE & ACTIVITY FEED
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

    if my_goal_game and my_goal_date:
        g_dt = parse_date_safe(my_goal_date)
        days_to_game = (g_dt - today).days
        if days_to_game >= 0:
            st.caption(f"Countdown to **{my_goal_game}** (`{my_goal_date}`): **{days_to_game} days** until kickoff.")

    if active_rival:
        if selected_mode == "Active Days":
            diff_val = my_week_days - riv_week_days
            unit_lbl = "active days"
        elif selected_mode == "Weight Room Volume (lbs)":
            diff_val = my_week_tonnage - riv_week_tonnage
            unit_lbl = "lbs lifted"
        elif selected_mode == "Equalizer Points":
            diff_val = my_eq_pts - riv_eq_pts
            unit_lbl = "equalizer pts"
        else:
            diff_val = my_week_xp - riv_week_xp
            unit_lbl = "XP"

        status_line = (
            f"You lead **{active_rival}** by **+{diff_val:,} {unit_lbl}** in **{selected_mode}** this week."
            if diff_val > 0
            else (
                f"You trail **{active_rival}** by **{abs(diff_val):,} {unit_lbl}** in **{selected_mode}**—log a lift or turf session to take the lead."
                if diff_val < 0
                else f"Dead heat with **{active_rival}** in **{selected_mode}**!"
            )
        )
    else:
        status_line = "Lock in a MaxPreps rival in **Rivals & 40-Yd Showdown** to race weekly grind head-to-head."

    st.markdown(
        f"""
        <div class="white-card" style="background:#FFFFFF; border:1px solid #000000; border-radius:8px; padding:0.75rem 1rem; margin:0.5rem 0 0.9rem 0;">
            <strong>Coach Report:</strong> {status_line}
        </div>
        """,
        unsafe_allow_html=True,
    )

    # Hype MVP Spotlight (Last 7 Days)
    seven_days_ago = str(today - timedelta(days=7))
    cur.execute("""
        SELECT giver, COUNT(*) as cnt FROM (
            SELECT giver FROM kudos k JOIN workouts w ON k.workout_id = w.id WHERE w.workout_date >= ?
            UNION ALL
            SELECT giver FROM workout_reactions r JOIN workouts w ON r.workout_id = w.id WHERE w.workout_date >= ?
        ) GROUP BY giver ORDER BY cnt DESC LIMIT 1
    """, (seven_days_ago, seven_days_ago))
    mvp_row = cur.fetchone()
    if mvp_row:
        st.caption(f"Locker Room Hype MVP (7d): **{mvp_row[0]}** ({mvp_row[1]} props & reactions given)")

    st.divider()
    st.subheader("Locker Room Feed")
    cur.execute("""
        SELECT w.id, w.username, u.team, u.position, w.workout_date, w.workout_type,
               w.duration_min, w.tonnage_lbs, w.turf_yards, w.rpe, w.xp_earned, w.notes,
               COALESCE(w.surface, 'FieldTurf / Stadium'), COALESCE(w.photo_b64, ''), COALESCE(w.tagged_players, '')
        FROM workouts w
        JOIN users u ON w.username = u.username
        WHERE COALESCE(w.is_public, 1) = 1 OR w.username = ?
        ORDER BY w.workout_date DESC, w.id DESC
        LIMIT 25
    """, (user,))
    feed_rows = cur.fetchall()

    if not feed_rows:
        st.caption("No workouts logged yet. Head to **Log Workout** to post your first lift, sprint session, or film study!")
    else:
        for f_id, f_user, f_team, f_pos, f_dt, f_type, f_dur, f_tons, f_yds, f_rpe, f_xp, f_notes, f_surf, f_photo, f_tags in feed_rows:
            with st.container(border=True):
                ha, hb = st.columns([3.2, 1.3])
                with ha:
                    st.markdown(f"**{f_user}** • `{f_pos}` {f'({f_team})' if f_team else ''}  •  `{f_dt}`")
                    stat_bits = [f"**{f_type}**", f"`{int(f_dur)} min`", f"`+{f_xp:,} XP`", f"RPE `{f_rpe}/10`", f"`{f_surf}`"]
                    if float(f_tons or 0) > 0:
                        stat_bits.append(f"`{int(f_tons):,} lbs lifted`")
                    if float(f_yds or 0) > 0:
                        stat_bits.append(f"`{int(f_yds):,} turf yds`")
                    st.markdown(" • ".join(stat_bits))
                    if f_tags:
                        st.caption(f"Trained with: **{f_tags}**")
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
# TAB 2: RIVALS, 40-YARD SHOWDOWN & MAXPREPS SEARCH
# =========================================================
with tab_rivals:
    if active_rival:
        w_rec, l_rec, t_rec, _ = compute_rivalry_series_record(my_workouts, riv_workouts_all, today)
        st.subheader(f"Head-to-Head: {user} vs. {active_rival}  •  Series ({w_rec}-{l_rec}-{t_rec})")
        sc1, sc2, sc3, sc4 = st.columns(4)
        sc1.metric(f"{user} Week XP", f"{my_week_xp:,}", delta=f"{my_week_xp - riv_week_xp:+,} XP")
        sc2.metric(f"{active_rival} Week XP", f"{riv_week_xp:,}", delta=f"Eq Pts: {my_eq_pts} vs {riv_eq_pts}")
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

        # Custom Weekly Rival Challenge
        cur.execute("""
            SELECT id, title, target_val FROM rival_challenges
            WHERE week_start = ? AND ((creator = ? AND rival = ?) OR (creator = ? AND rival = ?))
            ORDER BY id DESC LIMIT 1
        """, (str(week_start), user, active_rival, active_rival, user))
        ch_row = cur.fetchone()
        with st.container(border=True):
            if ch_row:
                _, ch_title, ch_target = ch_row
                st.markdown(f"**Active Weekly Challenge:** {ch_title} (Target: `{int(ch_target):,} XP`)")
                ch_c1, ch_c2 = st.columns(2)
                ch_c1.progress(min(my_week_xp / max(ch_target, 1.0), 1.0), text=f"{user}: {my_week_xp:,} / {int(ch_target):,} XP")
                ch_c2.progress(min(riv_week_xp / max(ch_target, 1.0), 1.0), text=f"{active_rival}: {riv_week_xp:,} / {int(ch_target):,} XP")
            with st.expander("Set Custom Weekly Rival Challenge", expanded=not bool(ch_row)):
                with st.form("custom_rival_ch_form"):
                    cc1, cc2 = st.columns([2.5, 1.2])
                    c_title = cc1.text_input("Challenge Title", value="First to 3,500 Grind XP Before Friday Kickoff")
                    c_targ = cc2.number_input("Target XP", 500.0, 25000.0, 3500.0, 250.0)
                    if st.form_submit_button("Launch Challenge", type="primary"):
                        cur.execute(
                            "INSERT INTO rival_challenges (creator, rival, title, target_val, week_start, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (user, active_rival, c_title.strip(), float(c_targ), str(week_start), get_local_now().strftime("%Y-%m-%d %H:%M")),
                        )
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.rerun()

        # 40-Yard Dash Turf Showdown + Combine & MaxPreps Comparison
        if riv_profile_row:
            r_team, r_pos, r_40, r_bench, r_squat, r_clean, r_vert, r_stats_json, r_locked = riv_profile_row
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
                {"Metric": "Power Clean Max", user: f"{int(my_clean or 205)} lbs", active_rival: f"{int(r_clean or 205)} lbs"},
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

            act1, act2, act3 = st.columns([1.3, 1.3, 1.0])
            with act1:
                if st.button("Sync Rival Stats from MaxPreps", use_container_width=True):
                    with st.spinner(f"Refreshing {active_rival} from MaxPreps.com..."):
                        ref_mp = fetch_full_maxpreps_stats(active_rival, school_or_team=r_team or "")
                    if ref_mp.get("found"):
                        cur.execute(
                            "UPDATE users SET maxpreps_stats_json = ?, stats_locked = 0, last_stat_sync = ? WHERE username = ?",
                            (json.dumps(ref_mp["stats"]), get_local_now().strftime("%Y-%m-%d %H:%M"), active_rival),
                        )
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.success(f"Synced latest MaxPreps stats for {active_rival}!")
                        st.rerun()
                    else:
                        st.info("No updated MaxPreps stats found right now.")
            with act2:
                with st.popover(f"Edit {active_rival}'s Combine Marks", use_container_width=True):
                    with st.form("edit_mp_rival_form"):
                        new_r40 = st.number_input("Rival 40-Yd Dash (s)", 4.15, 6.50, float(r_40 or 4.75), 0.01)
                        new_rb = st.number_input("Rival Bench Max (lbs)", 95.0, 600.0, float(r_bench or 225.0), 5.0)
                        new_rs = st.number_input("Rival Squat Max (lbs)", 135.0, 800.0, float(r_squat or 315.0), 5.0)
                        if st.form_submit_button("Save & Lock Marks"):
                            cur.execute(
                                "UPDATE users SET forty_yd = ?, bench_max = ?, squat_max = ?, stats_locked = 1 WHERE username = ?",
                                (float(new_r40), float(new_rb), float(new_rs), active_rival),
                            )
                            try:
                                conn.commit()
                            except Exception:
                                pass
                            safe_sync(conn)
                            st.rerun()
            with act3:
                if st.button("Remove Rival", use_container_width=True):
                    updated_rivs = [r for r in saved_rivals if r != active_rival]
                    new_primary = updated_rivs[0] if updated_rivs else ""
                    cur.execute("UPDATE users SET rival = ?, rivals_list = ? WHERE username = ?", (new_primary, json.dumps(updated_rivs), user))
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
                n_msg = st.text_input("Send Locker Room Nudge", value="Just finished heavy squats + 10-yd starts—your turn!", label_visibility="collapsed")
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
    in_search_mode = st.radio("Discovery Mode", ["Match Local MaxPreps Stats", "Search Player Name or High School"], horizontal=True, key="in_mp_disc_mode")

    if in_search_mode == "Match Local MaxPreps Stats":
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
    else:
        ns1, ns2, ns3 = st.columns([2.2, 0.9, 1.1])
        with ns1:
            q_in_name = st.text_input("Player Name or School", placeholder="e.g., Ramona High School...", key="in_mp_name_q")
        with ns2:
            q_in_pos = st.selectbox("Pos", POSITIONS, key="in_mp_name_pos")
        with ns3:
            st.write("")
            st.write("")
            if st.button("Search MaxPreps", type="primary", use_container_width=True):
                found_n = search_maxpreps_by_name_or_school(q_in_name, position=q_in_pos)
                for item in found_n:
                    persist_maxpreps_rival(conn, cur, item)
                st.session_state["in_mp_cands"] = found_n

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
# TAB 3: LOG WORKOUT (PRESETS, WATCH/CSV IMPORT & EDIT DRAWER)
# =========================================================
with tab_log:
    log_tabs = st.tabs(["Log Training Session", "Watch / CSV Import", "Edit / Delete Workouts"])

    with log_tabs[0]:
        preset_choice = st.segmented_control(
            "1-Tap Football Preset",
            list(FOOTBALL_PRESETS.keys()),
            selection_mode="single",
            key="fb_preset_sel",
        )
        p_def = FOOTBALL_PRESETS.get(
            preset_choice,
            {"w_type": "Weight Room (Lift)", "surface": "Weight Room", "duration_min": 60, "tonnage_lbs": 10000, "turf_yards": 200, "rpe": 7, "notes": ""},
        )

        cur.execute("SELECT gear_name FROM gear_cleats WHERE username = ?", (user,))
        user_cleat_opts = ["None"] + [r[0] for r in cur.fetchall()]

        with st.form("log_fb_workout_form", clear_on_submit=True):
            c1, c2, c3, c4 = st.columns(4)
            with c1:
                w_dt_in = st.date_input("Date", value=today)
            with c2:
                type_list = list(WORKOUT_TYPE_MULTIPLIERS.keys())
                t_idx = type_list.index(p_def["w_type"]) if p_def["w_type"] in type_list else 0
                w_type_in = st.selectbox("Session Type", type_list, index=t_idx)
            with c3:
                surf_list = list(SURFACE_MULTIPLIERS.keys())
                s_idx = surf_list.index(p_def.get("surface", "FieldTurf / Stadium")) if p_def.get("surface") in surf_list else 0
                surf_in = st.selectbox("Surface / Venue", surf_list, index=s_idx)
            with c4:
                dur_in = st.number_input("Duration (min)", min_value=5.0, max_value=360.0, value=float(p_def["duration_min"]), step=5.0)

            c5, c6, c7, c8 = st.columns(4)
            with c5:
                tons_in = st.number_input("Weight Room Tonnage (lbs)", min_value=0.0, max_value=100000.0, value=float(p_def["tonnage_lbs"]), step=500.0)
            with c6:
                yds_in = st.number_input("Turf / Sprint Yards", min_value=0.0, max_value=20000.0, value=float(p_def["turf_yards"]), step=100.0)
            with c7:
                rpe_in = st.slider("Effort (RPE 1–10)", 1, 10, int(p_def["rpe"]))
            with c8:
                cleat_in = st.selectbox("Cleats / Trainers", user_cleat_opts)

            notes_in = st.text_input("Workout / Film Notes", value=p_def["notes"], placeholder="Sets, reps, 40-yd times, film takeaways...")
            tagged_in = st.text_input("Tag Teammates (Group Lift / 7-on-7)", placeholder="e.g., @Jake, @Marcus")
            photo_up = st.file_uploader("Attach Weight Room / Turf Photo", type=["jpg", "jpeg", "png", "webp"])
            is_pub_in = st.checkbox("Share to Locker Room & Team Feed", value=True)

            if st.form_submit_button("Log Workout", type="primary", use_container_width=True):
                xp_val = calculate_workout_xp(w_type_in, dur_in, tons_in, yds_in, rpe_in, surf_in)
                photo_b64 = compress_uploaded_photo_to_b64(photo_up) if photo_up else ""
                cleat_val = "" if cleat_in == "None" else cleat_in
                cur.execute("""
                    INSERT INTO workouts (
                        username, workout_date, workout_type, duration_min, tonnage_lbs,
                        turf_yards, rpe, xp_earned, notes, cleat_gear, surface, photo_b64, is_public, tagged_players
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    cleat_val,
                    surf_in,
                    photo_b64,
                    1 if is_pub_in else 0,
                    tagged_in.strip(),
                ))
                try:
                    conn.commit()
                except Exception:
                    pass
                safe_sync(conn)
                st.success(f"Logged {w_type_in} (+{xp_val:,} Grind XP)!")
                st.rerun()

    with log_tabs[1]:
        st.markdown("**Apple Watch / GPS Export CSV Import (with Duplicate Guard)**")
        csv_up = st.file_uploader("Upload Workout CSV (`Date, Type, Duration_Min, Tonnage_Lbs, Turf_Yards`)", type=["csv"])
        if csv_up is not None and st.button("Import CSV Sessions", type="primary"):
            existing_sigs = {(str(w[1]), round(float(w[3] or 0), 1), round(float(w[4] or 0), 0)) for w in my_workouts}
            reader = csv.DictReader(io.StringIO(csv_up.getvalue().decode("utf-8", errors="ignore")))
            imported_cnt, skipped_cnt = 0, 0
            for row in reader:
                dt_s = str(row.get("Date") or row.get("workout_date") or today)[:10]
                tp_s = str(row.get("Type") or "Turf / Speed & Agility").strip()
                if tp_s not in WORKOUT_TYPE_MULTIPLIERS:
                    tp_s = "Turf / Speed & Agility"
                dur_v = float(row.get("Duration_Min") or row.get("duration_min") or 45.0)
                ton_v = float(row.get("Tonnage_Lbs") or row.get("tonnage_lbs") or 0.0)
                yds_v = float(row.get("Turf_Yards") or row.get("turf_yards") or 1000.0)
                sig = (dt_s, round(dur_v, 1), round(ton_v, 0))
                if sig in existing_sigs:
                    skipped_cnt += 1
                    continue
                existing_sigs.add(sig)
                xp_c = calculate_workout_xp(tp_s, dur_v, ton_v, yds_v, 7)
                cur.execute(
                    "INSERT INTO workouts (username, workout_date, workout_type, duration_min, tonnage_lbs, turf_yards, rpe, xp_earned, notes, is_public) VALUES (?, ?, ?, ?, ?, ?, 7, ?, 'CSV Watch Import', 1)",
                    (user, dt_s, tp_s, dur_v, ton_v, yds_v, xp_c),
                )
                imported_cnt += 1
            try:
                conn.commit()
            except Exception:
                pass
            safe_sync(conn)
            st.success(f"Imported {imported_cnt} sessions ({skipped_cnt} duplicates skipped).")
            st.rerun()

    with log_tabs[2]:
        if not my_workouts:
            st.caption("No workouts logged yet.")
        else:
            w_choices = {
                f"#{w[0]} • {w[1]} — {w[2]} ({int(w[3])} min • +{w[7]} XP)": w
                for w in my_workouts[:35]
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
                    new_xp = calculate_workout_xp(sel_w[2], ed_dur, ed_tons, float(sel_w[5]), int(sel_w[6]), sel_w[10])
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
# TAB 4: TEAM HUB (CREW GOAL, WOD, ROSTER, POLLS & CHAT)
# =========================================================
with tab_team:
    if not my_team:
        st.info("Add your High School or Club Team name in **Profile & Analytics** to unlock the Team Hub, Crew Goal, WOD, Polls, and Roster Leaderboard.")
    else:
        st.subheader(f"{my_team} Team Hub")
        st.caption(f"Team Invite Link: `{SITE_URL}/?crew={my_team.replace(' ', '%20')}`")

        # Team Crew Goal Progress
        cur.execute("""
            SELECT COALESCE(SUM(w.xp_earned), 0)
            FROM workouts w JOIN users u ON w.username = u.username
            WHERE u.team = ? AND w.workout_date >= ? AND COALESCE(u.is_ai_rival, 0) = 0
        """, (my_team, str(week_start)))
        team_wk_xp = int(cur.fetchone()[0] or 0)
        cur.execute("SELECT goal_title, target_xp FROM crew_goals WHERE team = ?", (my_team,))
        cg_row = cur.fetchone()
        cg_title = cg_row[0] if cg_row else "Weekly Roster Offseason Grind Target"
        cg_target = float(cg_row[1]) if cg_row else 25000.0
        st.progress(min(team_wk_xp / max(cg_target, 1.0), 1.0), text=f"{cg_title}: {team_wk_xp:,} / {int(cg_target):,} Team XP")

        with st.expander("Update Team Crew Goal", expanded=False):
            with st.form("fb_crew_goal_form"):
                cg1, cg2 = st.columns([2.5, 1.2])
                new_cg_t = cg1.text_input("Crew Goal Title", value=cg_title)
                new_cg_v = cg2.number_input("Weekly Target XP", 1000.0, 250000.0, cg_target, 1000.0)
                if st.form_submit_button("Save Crew Goal"):
                    cur.execute(
                        "INSERT INTO crew_goals (team, goal_title, target_xp) VALUES (?, ?, ?) ON CONFLICT(team) DO UPDATE SET goal_title=excluded.goal_title, target_xp=excluded.target_xp",
                        (my_team, new_cg_t.strip(), float(new_cg_v)),
                    )
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.rerun()

        # Team Lift / Practice of the Day (WOD)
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

        # Roster Weekly Leaderboard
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

        # Team Game Day & Lift Polls
        st.divider()
        st.markdown("**Team Locker Room Polls**")
        cur.execute("SELECT id, question, opt_a, opt_b, created_by FROM team_polls WHERE team = ? ORDER BY id DESC LIMIT 2", (my_team,))
        for p_id, p_q, opt_a, opt_b, p_by in cur.fetchall():
            with st.container(border=True):
                st.markdown(f"**{p_q}** *(by {p_by})*")
                cur.execute("SELECT choice, COUNT(*) FROM team_poll_votes WHERE poll_id = ? GROUP BY choice", (p_id,))
                v_map = dict(cur.fetchall())
                va, vb = v_map.get("A", 0), v_map.get("B", 0)
                pc1, pc2 = st.columns(2)
                if pc1.button(f"{opt_a} ({va})", key=f"poll_{p_id}_A", use_container_width=True):
                    cur.execute("INSERT INTO team_poll_votes (poll_id, voter, choice) VALUES (?, ?, 'A') ON CONFLICT(poll_id, voter) DO UPDATE SET choice='A'", (p_id, user))
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.rerun()
                if pc2.button(f"{opt_b} ({vb})", key=f"poll_{p_id}_B", use_container_width=True):
                    cur.execute("INSERT INTO team_poll_votes (poll_id, voter, choice) VALUES (?, ?, 'B') ON CONFLICT(poll_id, voter) DO UPDATE SET choice='B'", (p_id, user))
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.rerun()

        with st.expander("Create New Team Poll", expanded=False):
            with st.form("fb_new_poll_form"):
                pq_in = st.text_input("Question", placeholder="e.g., Saturday 7-on-7 Film + Lift Time?")
                pa_in = st.text_input("Option A", value="8:00 AM Weight Room")
                pb_in = st.text_input("Option B", value="10:30 AM Turf + Film")
                if st.form_submit_button("Post Poll"):
                    if pq_in.strip():
                        cur.execute(
                            "INSERT INTO team_polls (team, question, opt_a, opt_b, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (my_team, pq_in.strip(), pa_in.strip(), pb_in.strip(), user, get_local_now().strftime("%Y-%m-%d %H:%M")),
                        )
                        try:
                            conn.commit()
                        except Exception:
                            pass
                        safe_sync(conn)
                        st.rerun()

        # Team Locker Room Chat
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
# TAB 5: PROFILE, HEATMAP, ACWR, CLEATS, STORY CARD & TOOLS
# =========================================================
with tab_profile:
    p_tab1, p_tab2, p_tab3, p_tab4 = st.tabs([
        "Player Card & MaxPreps Stats",
        "Grind Heatmap & Workload",
        "Cleats & Story Cards",
        "Combine & Strength Tools",
    ])

    with p_tab1:
        st.subheader("Player Profile, Combine Metrics & MaxPreps Stats")
        if earned_badges:
            st.markdown(" **Earned Badges:** " + " • ".join(f"`{b}`" for b in earned_badges))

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

            gg1, gg2 = st.columns([2, 1.2])
            in_g_name = gg1.text_input("Target Rival Game / Combine Showcase", value=my_goal_game or "", placeholder="e.g., League Opener vs. Valley Center")
            in_g_date = gg2.text_input("Target Date (YYYY-MM-DD)", value=my_goal_date or "", placeholder="2027-08-20")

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
                        goal_game_name = ?, goal_game_date = ?,
                        forty_yd = ?, bench_max = ?, squat_max = ?, clean_max = ?, vertical_in = ?,
                        maxpreps_stats_json = ?
                    WHERE username = ?
                """, (
                    in_team.strip(),
                    in_pos,
                    in_grad.strip(),
                    float(in_goal),
                    in_g_name.strip(),
                    in_g_date.strip(),
                    float(in_40),
                    float(in_bench),
                    float(in_squat),
                    float(in_clean),
                    float(in_vert),
                    json.dumps(updated_mp),
                    user,
                ))
                for m_lbl, m_v in [("40-Yard Dash", float(in_40)), ("Bench Max", float(in_bench)), ("Squat Max", float(in_squat))]:
                    cur.execute(
                        "INSERT INTO combine_history (username, metric_name, metric_val, recorded_date) VALUES (?, ?, ?, ?)",
                        (user, m_lbl, m_v, str(today)),
                    )
                try:
                    conn.commit()
                except Exception:
                    pass
                safe_sync(conn)
                st.success("Player profile & combine progression saved!")
                st.rerun()

    with p_tab2:
        render_training_heatmap(my_workouts, today)
        st.divider()
        st.subheader("ACWR Injury Prevention & Workload Balance")
        ac1, ac2, ac3 = st.columns(3)
        ac1.metric("7-Day Acute Load", f"{acute_load:,} AU")
        ac2.metric("28-Day Chronic Avg", f"{chronic_load:,} AU")
        ac3.metric("ACWR Ratio", f"{acwr_ratio:.2f}x", delta="Sweet Spot: 0.80–1.30x")
        if acwr_ratio > 1.35:
            st.warning("High workload spike detected (>1.35x). Prioritize mobility, hydration, and active recovery.")

        cur.execute("SELECT recorded_date, metric_name, metric_val FROM combine_history WHERE username = ? ORDER BY recorded_date ASC", (user,))
        hist_rows = cur.fetchall()
        if hist_rows:
            st.divider()
            st.subheader("Combine & Lift PR Progression")
            df_h = pd.DataFrame(hist_rows, columns=["Date", "Metric", "Value"])
            sel_m = st.selectbox("Select Metric", df_h["Metric"].unique().tolist())
            sub_h = df_h[df_h["Metric"] == sel_m].set_index("Date")[["Value"]]
            st.line_chart(sub_h, height=200)

    with p_tab3:
        st.subheader("Cleat & Turf Shoe Wear Tracker")
        with st.form("add_cleat_form"):
            cl1, cl2, cl3 = st.columns([2.2, 1.0, 1.0])
            c_name = cl1.text_input("Cleat Model", placeholder="e.g., Nike Vapor Edge Pro 360")
            c_init = cl2.number_input("Prior Sessions", 0, 200, 0)
            c_price = cl3.number_input("Price ($)", 0.0, 400.0, 130.0, 5.0)
            if st.form_submit_button("Add Cleats"):
                if c_name.strip():
                    cur.execute(
                        "INSERT INTO gear_cleats (username, gear_name, initial_sessions, price) VALUES (?, ?, ?, ?)",
                        (user, c_name.strip(), int(c_init), float(c_price)),
                    )
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    safe_sync(conn)
                    st.rerun()

        cur.execute("SELECT id, gear_name, initial_sessions, price FROM gear_cleats WHERE username = ?", (user,))
        for g_id, g_nm, g_init, g_pr in cur.fetchall():
            logged_sess = sum(1 for w in my_workouts if w[9] == g_nm)
            tot_sess = int(g_init or 0) + logged_sess
            cost_per = round(float(g_pr or 0) / max(tot_sess, 1), 2)
            st.progress(min(tot_sess / 65.0, 1.0), text=f"{g_nm}: {tot_sess} / 65 turf sessions (${cost_per:.2f}/session)")
            if tot_sess >= 60:
                st.warning(f"Replace alert: {g_nm} has {tot_sess} turf sessions—stud traction may be worn.")

        st.divider()
        st.subheader("Export 1080×1920 Instagram / Snapchat Story Card")
        card_rows = [
            ("PLAYER & POSITION", f"{user} ({my_pos} • {my_team or 'Varsity'})"),
            ("WEEKLY GRIND XP", f"{my_week_xp:,} XP ({my_week_tonnage:,} lbs lifted)"),
            ("COMBINE BENCHMARKS", f"{float(my_40 or 4.75):.2f}s 40-Yd | {int(my_bench or 225)} Bench | {int(my_squat or 315)} Squat"),
            ("HEAD-TO-HEAD RIVAL", f"vs. {active_rival} ({my_week_xp:,} vs {riv_week_xp:,} XP)" if active_rival else f"Tier: {my_rank_title}"),
        ]
        png_bytes = generate_story_card_png("FOOTBALL RIVALS", f"WEEK OF {week_start}", card_rows)
        if png_bytes:
            st.download_button(
                "Download 1080×1920 Story Card (PNG)",
                data=png_bytes,
                file_name=f"football_rivals_{user}_{week_start}.png",
                mime="image/png",
                type="primary",
            )

    with p_tab4:
        render_football_calculators(
            default_40=float(my_40 or 4.75),
            default_bench=float(my_bench or 225.0),
            default_squat=float(my_squat or 315.0),
        )
