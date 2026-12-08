import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import libsql_experimental as libsql
import pandas as pd
import streamlit as st

from football_matcher import (
    COMBINE_TO_DB_COL,
    POSITIONS,
    auto_sync_player_stats,
    fetch_football_player_stats,
    search_football_rivals,
)

st.set_page_config(page_title="Gridiron Rivals", page_icon="🏈", layout="wide", initial_sidebar_state="collapsed")

# ---------------------------------------------------------
# Combine Position Benchmarks (40-Yard Dash, Shuttle, Vertical)
# ---------------------------------------------------------
POSITION_BENCHMARKS = {
    "QB": {"40": 4.75, "shuttle": 4.28, "vert": 31.0, "bench": 12},
    "RB": {"40": 4.52, "shuttle": 4.18, "vert": 34.0, "bench": 16},
    "WR": {"40": 4.50, "shuttle": 4.15, "vert": 35.0, "bench": 12},
    "TE": {"40": 4.72, "shuttle": 4.30, "vert": 32.0, "bench": 18},
    "OL": {"40": 5.15, "shuttle": 4.65, "vert": 26.0, "bench": 22},
    "DL": {"40": 4.88, "shuttle": 4.45, "vert": 29.0, "bench": 21},
    "LB": {"40": 4.68, "shuttle": 4.25, "vert": 33.0, "bench": 18},
    "DB": {"40": 4.50, "shuttle": 4.12, "vert": 35.5, "bench": 12},
    "K/P": {"40": 4.85, "shuttle": 4.35, "vert": 30.0, "bench": 10},
    "ATH": {"40": 4.55, "shuttle": 4.18, "vert": 34.5, "bench": 14},
}

WORKOUT_TEMPLATES = {
    "Heavy Lift": {"type": "Weight Room", "minutes": 60, "points": 85, "notes": "Squat 4x5, Bench 4x6, Power Clean 4x3 + core"},
    "Speed & Agility": {"type": "Field Speed", "minutes": 45, "points": 75, "notes": "6x40yd sprints, 5-10-5 pro agility shuttles, sled pushes"},
    "Position Skill Work": {"type": "Position Drills", "minutes": 50, "points": 80, "notes": "Route tree / footwork / 1-on-1 technique reps"},
    "Film Study": {"type": "Film Room", "minutes": 40, "points": 50, "notes": "Hudl opponent breakdown & coverage keys"},
    "Friday Game": {"type": "Game Performance", "minutes": 120, "points": 150, "notes": "Varsity Friday night game box score:"},
}


def get_local_now() -> datetime:
    try:
        return datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:
        return datetime.now()


def get_week_start(ref_date=None):
    d = ref_date or get_local_now().date()
    return d - timedelta(days=d.weekday())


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
        conn = libsql.connect("gridironrivals.db", sync_url=url, auth_token=token)
        if sync_first:
            safe_sync(conn)
        return conn
    return libsql.connect("gridironrivals.db")


@st.cache_resource
def init_db():
    conn = get_db(sync_first=True)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS players (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            team TEXT DEFAULT '',
            position TEXT DEFAULT 'WR',
            rival TEXT DEFAULT '',
            weekly_goal_pts REAL DEFAULT 350.0,
            pr_40 TEXT DEFAULT '',
            pr_shuttle TEXT DEFAULT '',
            pr_vert TEXT DEFAULT '',
            pr_broad TEXT DEFAULT '',
            pr_bench TEXT DEFAULT '',
            pr_squat TEXT DEFAULT '',
            stat_yards TEXT DEFAULT '',
            stat_tds TEXT DEFAULT '',
            stat_tackles TEXT DEFAULT '',
            stat_sacks TEXT DEFAULT '',
            last_sync TEXT DEFAULT '',
            stats_locked INTEGER DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            log_date TEXT NOT NULL,
            session_type TEXT NOT NULL,
            minutes REAL NOT NULL,
            points REAL NOT NULL,
            notes TEXT DEFAULT ''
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
    conn.commit()
    safe_sync(conn)
    return True


def hash_pw(pw: str) -> str:
    salt = os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
    return f"pbkdf2${salt}${dk}"


def check_pw(pw: str, stored: str) -> bool:
    if not stored or not stored.startswith("pbkdf2$"):
        return False
    _, salt, expected = stored.split("$", 2)
    actual = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
    return hmac.compare_digest(actual, expected)


def compute_athleticism_score(pos: str, forty_s: float, shuttle_s: float, vert_in: float, bench_reps: int) -> float:
    ref = POSITION_BENCHMARKS.get(pos, POSITION_BENCHMARKS["ATH"])
    s_40 = max(0.0, min(40.0, 25.0 + (ref["40"] - forty_s) * 45.0))
    s_sh = max(0.0, min(25.0, 15.0 + (ref["shuttle"] - shuttle_s) * 40.0))
    s_vt = max(0.0, min(20.0, 12.0 + (vert_in - ref["vert"]) * 1.2))
    s_bn = max(0.0, min(15.0, 9.0 + (bench_reps - ref["bench"]) * 0.6))
    return round(s_40 + s_sh + s_vt + s_bn, 1)


init_db()

st.markdown(
    """
    <style>
    .stApp, [data-testid="stAppViewContainer"], [data-testid="stHeader"] {
        background-color: #0b1120 !important;
        color: #f8fafc !important;
    }
    .stApp p, .stApp span, .stApp label, .stApp h1, .stApp h2, .stApp h3, .stApp div {
        color: #f8fafc !important;
    }
    [data-testid="stAlert"] p, [data-testid="stAlert"] span, [data-testid="stAlert"] strong,
    .white-card, .white-card span, .white-card strong {
        color: #000000 !important;
    }
    input, textarea, [data-baseweb="select"] > div {
        background-color: #1e293b !important;
        color: #f8fafc !important;
        border: 1px solid #334155 !important;
    }
    button[kind="primary"] {
        background-color: #ea580c !important;
        border-color: #ea580c !important;
        color: #ffffff !important;
        font-weight: 700 !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("Gridiron Rivals")
st.caption("Match your position & stats. Outwork your rival every week.")

if "fb_user" not in st.session_state:
    st.session_state["fb_user"] = None

# ---------------------------------------------------------
# Logged-Out Landing View
# ---------------------------------------------------------
if not st.session_state["fb_user"]:
    c_left, c_right = st.columns([1.15, 1.0])
    with c_left:
        with st.container(border=True):
            st.subheader("1. Find Your Football Rival")
            f1, f2, f3, f4 = st.columns([1.1, 0.9, 1.2, 1.0])
            with f1:
                g_city = st.text_input("City / Area", placeholder="San Diego", key="fb_g_city")
            with f2:
                g_pos = st.selectbox("Position", POSITIONS, index=2, key="fb_g_pos")
            with f3:
                g_metric = st.selectbox("Compare By", list(COMBINE_TO_DB_COL.keys()), index=6, key="fb_g_met")
            with f4:
                g_val = st.text_input("Your Stat / Time", value="850", key="fb_g_val")

            if st.button("Match Rival", type="primary", use_container_width=True):
                with st.spinner("Searching MaxPreps & Combine stats..."):
                    hits = search_football_rivals(g_city, g_pos, g_metric, g_val)
                if hits:
                    st.session_state["fb_guest_hits"] = hits
                else:
                    st.warning("No match found—try broadening your city or stat.")

            for h in st.session_state.get("fb_guest_hits", [])[:3]:
                st.markdown(
                    f"""
                    <div class="white-card" style="background:#FFFFFF; border:1px solid #000; border-radius:8px; padding:0.7rem 0.9rem; margin-top:0.5rem;">
                        <strong>{h['username']}</strong> ({h['school']} • {h['position']}) — {h['metric']}: <strong>{h['value']}</strong>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

    with c_right:
        with st.container(border=True):
            st.subheader("2. Enter the Locker Room")
            t_up, t_in = st.tabs(["Create Player Card", "Sign In"])
            with t_up:
                with st.form("fb_signup"):
                    su_u = st.text_input("Full Name / Username")
                    su_p = st.text_input("Password", type="password")
                    su_tm = st.text_input("High School / Team", placeholder="e.g., Ramona Bulldogs")
                    su_pos = st.selectbox("Primary Position", POSITIONS, index=2)
                    if st.form_submit_button("Create Account", type="primary", use_container_width=True):
                        if su_u.strip() and su_p:
                            conn = get_db(sync_first=True)
                            cur = conn.cursor()
                            cur.execute("SELECT username FROM players WHERE username = ?", (su_u.strip(),))
                            if cur.fetchone():
                                st.error("Username already taken.")
                            else:
                                top_hit = (st.session_state.get("fb_guest_hits") or [{}])[0].get("username", "")
                                if top_hit and top_hit != su_u.strip():
                                    cur.execute(
                                        "INSERT OR IGNORE INTO players (username, password_hash, team, position) VALUES (?, ?, ?, ?)",
                                        (top_hit, hash_pw(os.urandom(8).hex()), (st.session_state["fb_guest_hits"][0]).get("school", ""), su_pos),
                                    )
                                cur.execute(
                                    "INSERT INTO players (username, password_hash, team, position, rival) VALUES (?, ?, ?, ?, ?)",
                                    (su_u.strip(), hash_pw(su_p), su_tm.strip(), su_pos, top_hit),
                                )
                                conn.commit()
                                auto_sync_player_stats(conn, cur, su_u.strip(), school_hint=su_tm.strip())
                                safe_sync(conn)
                                st.session_state["fb_user"] = su_u.strip()
                                st.rerun()
            with t_in:
                with st.form("fb_signin"):
                    li_u = st.text_input("Username")
                    li_p = st.text_input("Password", type="password")
                    if st.form_submit_button("Sign In", type="primary", use_container_width=True):
                        conn = get_db(sync_first=True)
                        cur = conn.cursor()
                        cur.execute("SELECT username, password_hash FROM players WHERE username = ?", (li_u.strip(),))
                        row = cur.fetchone()
                        if row and check_pw(li_p, row[1]):
                            st.session_state["fb_user"] = row[0]
                            st.rerun()
                        else:
                            st.error("Invalid credentials.")
    st.stop()

# ---------------------------------------------------------
# Logged-In Player Dashboard
# ---------------------------------------------------------
username = st.session_state["fb_user"]
conn = get_db(sync_first=True)
cur = conn.cursor()

cur.execute(
    "SELECT team, position, rival, weekly_goal_pts, pr_40, pr_shuttle, pr_vert, pr_broad, pr_bench, pr_squat, "
    "stat_yards, stat_tds, stat_tackles, stat_sacks FROM players WHERE username = ?",
    (username,),
)
prof = cur.fetchone()
team, pos, rival, goal_pts, pr_40, pr_shuttle, pr_vert, pr_broad, pr_bench, pr_squat, st_yds, st_tds, st_tkl, st_sck = prof
week_start = get_week_start()

cur.execute("SELECT id, log_date, session_type, minutes, points, notes FROM sessions WHERE username = ? ORDER BY log_date DESC, id DESC", (username,))
my_sessions = cur.fetchall()
my_wk_pts = round(sum(float(s[4]) for s in my_sessions if datetime.strptime(str(s[1])[:10], "%Y-%m-%d").date() >= week_start), 1)

riv_wk_pts = 0.0
if rival:
    auto_sync_player_stats(conn, cur, rival, force=False, respect_manual_lock=True)
    cur.execute("SELECT log_date, points FROM sessions WHERE username = ?", (rival,))
    riv_wk_pts = round(sum(float(x[1]) for x in cur.fetchall() if datetime.strptime(str(x[0])[:10], "%Y-%m-%d").date() >= week_start), 1)

h1, h2 = st.columns([4, 1])
with h1:
    st.markdown(f"### **{username}** • `{pos}` {f'({team})' if team else ''}")
with h2:
    if st.button("Sign Out", use_container_width=True):
        st.session_state["fb_user"] = None
        st.rerun()

if rival:
    diff = round(my_wk_pts - riv_wk_pts, 1)
    status = f"Ahead by {diff} pts" if diff > 0 else (f"Behind by {abs(diff)} pts" if diff < 0 else "Tied")
    st.markdown(
        f"""
        <div class="white-card" style="background:#FFFFFF; border:1px solid #000; border-radius:8px; padding:0.75rem 1rem; margin:0.4rem 0; display:flex; justify-content:space-between;">
            <span><strong>Weekly Grind:</strong> You ({my_wk_pts} pts) vs. {rival} ({riv_wk_pts} pts)</span>
            <span><strong>{status}</strong></span>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.progress(min(max(my_wk_pts / max(my_wk_pts + riv_wk_pts, 1.0), 0.05), 0.95))

tab_riv, tab_log, tab_combine, tab_team, tab_prof = st.tabs([
    "Rival Matchup",
    "Log Grind",
    "Combine & SPARQ",
    "Team Hub",
    "Stats & Combine PRs",
])

with tab_riv:
    st.subheader("Head-to-Head Scouting Report")
    if rival:
        cur.execute(
            "SELECT team, position, pr_40, pr_shuttle, pr_vert, pr_bench, stat_yards, stat_tds, stat_tackles, stat_sacks FROM players WHERE username = ?",
            (rival,),
        )
        rp = cur.fetchone()
        if rp:
            comp_df = pd.DataFrame([
                {"Metric": "40-Yard Dash", username: pr_40 or "—", rival: rp[2] or "—"},
                {"Metric": "5-10-5 Shuttle", username: pr_shuttle or "—", rival: rp[3] or "—"},
                {"Metric": "Vertical Jump", username: pr_vert or "—", rival: rp[4] or "—"},
                {"Metric": "225 Bench Reps", username: pr_bench or "—", rival: rp[5] or "—"},
                {"Metric": "Season Yards", username: st_yds or "—", rival: rp[6] or "—"},
                {"Metric": "Season TDs", username: st_tds or "—", rival: rp[7] or "—"},
                {"Metric": "Season Tackles", username: st_tkl or "—", rival: rp[8] or "—"},
                {"Metric": "Season Sacks", username: st_sck or "—", rival: rp[9] or "—"},
            ])
            st.dataframe(comp_df, use_container_width=True, hide_index=True)

            if st.button("Sync Rival Stats from MaxPreps Now"):
                with st.spinner("Syncing latest stats..."):
                    auto_sync_player_stats(conn, cur, rival, school_hint=rp[0] or "", force=True, respect_manual_lock=False)
                    safe_sync(conn)
                st.rerun()

with tab_log:
    st.subheader("Log Workout, Film, or Game")
    cols_t = st.columns(len(WORKOUT_TEMPLATES))
    for i, t_name in enumerate(WORKOUT_TEMPLATES.keys()):
        if cols_t[i].button(t_name, use_container_width=True):
            st.session_state["fb_tpl"] = WORKOUT_TEMPLATES[t_name]

    tpl = st.session_state.get("fb_tpl", WORKOUT_TEMPLATES["Heavy Lift"])
    with st.form("fb_log_form"):
        c1, c2, c3 = st.columns(3)
        with c1:
            s_type = st.selectbox("Session Type", ["Weight Room", "Field Speed", "Position Drills", "Film Room", "Game Performance"], index=0)
        with c2:
            s_min = st.number_input("Minutes", 5.0, 300.0, float(tpl["minutes"]), 5.0)
        with c3:
            s_pts = st.number_input("Work Points", 10.0, 500.0, float(tpl["points"]), 5.0)
        s_notes = st.text_input("Sets / Reps / Game Box Score", value=tpl["notes"])
        if st.form_submit_button("Save Session", type="primary", use_container_width=True):
            cur.execute(
                "INSERT INTO sessions (username, log_date, session_type, minutes, points, notes) VALUES (?, ?, ?, ?, ?, ?)",
                (username, str(get_local_now().date()), s_type, float(s_min), float(s_pts), s_notes.strip()),
            )
            conn.commit()
            safe_sync(conn)
            st.success(f"Logged +{s_pts} pts!")
            st.rerun()

    if my_sessions:
        st.dataframe(
            pd.DataFrame(my_sessions, columns=["ID", "Date", "Type", "Minutes", "Points", "Notes"])[["Date", "Type", "Minutes", "Points", "Notes"]],
            use_container_width=True,
            hide_index=True,
        )

with tab_combine:
    st.subheader("Combine Athleticism Score Calculator")
    c_pos = st.selectbox("Position", POSITIONS, index=POSITIONS.index(pos) if pos in POSITIONS else 2)
    m1, m2, m3, m4 = st.columns(4)
    in_40 = m1.number_input("40-Yard Dash (sec)", 4.15, 6.50, float(pr_40) if pr_40 else 4.65, 0.01)
    in_sh = m2.number_input("5-10-5 Shuttle (sec)", 3.80, 6.00, float(pr_shuttle) if pr_shuttle else 4.25, 0.01)
    in_vt = m3.number_input("Vertical Jump (in)", 15.0, 48.0, float(pr_vert) if pr_vert else 32.0, 0.5)
    in_bn = m4.number_input("225 Bench Reps", 0, 50, int(float(pr_bench)) if pr_bench else 14, 1)

    score = compute_athleticism_score(c_pos, in_40, in_sh, in_vt, in_bn)
    st.metric(f"{c_pos} Athleticism Index (0–100)", f"{score} / 100")

with tab_team:
    if not team:
        st.info("Add your High School / Team in **Stats & Combine PRs** to unlock Team Chat.")
    else:
        st.subheader(f"{team} Locker Room Chat")
        with st.form("fb_chat", clear_on_submit=True):
            msg = st.text_input("Message teammates", placeholder="7-on-7 time, lift group, film notes...")
            if st.form_submit_button("Post", type="primary") and msg.strip():
                cur.execute(
                    "INSERT INTO team_chat (team, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (team, username, msg.strip(), get_local_now().strftime("%b %d %I:%M%p")),
                )
                conn.commit()
                safe_sync(conn)
                st.rerun()
        cur.execute("SELECT author, body, created_at FROM team_chat WHERE team = ? ORDER BY id DESC LIMIT 30", (team,))
        for au, bd, ts in cur.fetchall():
            with st.container(border=True):
                st.markdown(f"**{au}** • `{ts}`")
                st.write(bd)

with tab_prof:
    st.subheader("AI Auto-Fill & Editable Stats")
    ac1, ac2, ac3 = st.columns([2, 2, 1.3])
    lookup_nm = ac1.text_input("MaxPreps Full Name", value=username)
    lookup_sc = ac2.text_input("High School", value=team)
    with ac3:
        st.write("")
        st.write("")
        if st.button("AI Auto-Fill My Stats", use_container_width=True):
            with st.spinner("Searching MaxPreps..."):
                res = fetch_football_player_stats(lookup_nm, school=lookup_sc, position=pos)
            if res.get("found"):
                st.session_state["fb_ai_stats"] = res["metrics"]
                st.success("Pre-filled from MaxPreps! Edit anything below and click Save.")
            else:
                st.warning("No MaxPreps profile found—enter your stats manually below.")

    ai_m = st.session_state.get("fb_ai_stats", {})
    with st.form("fb_prof_form"):
        p_c1, p_c2 = st.columns(2)
        new_tm = p_c1.text_input("High School / Team", value=team)
        new_pos = p_c2.selectbox("Position", POSITIONS, index=POSITIONS.index(pos) if pos in POSITIONS else 2)

        s1, s2 = st.columns(2)
        with s1:
            v_40 = st.text_input("40-Yard Dash", value=ai_m.get("40-Yard Dash") or pr_40)
            v_sh = st.text_input("5-10-5 Shuttle", value=ai_m.get("5-10-5 Shuttle") or pr_shuttle)
            v_vt = st.text_input("Vertical Jump (in)", value=ai_m.get("Vertical Jump") or pr_vert)
            v_br = st.text_input("Broad Jump", value=ai_m.get("Broad Jump") or pr_broad)
            v_bn = st.text_input("Bench Press (225 reps)", value=ai_m.get("Bench Press (225)") or pr_bench)
        with s2:
            v_sq = st.text_input("Squat Max (lbs)", value=ai_m.get("Squat Max") or pr_squat)
            v_yd = st.text_input("Season Yards", value=ai_m.get("Season Yards") or st_yds)
            v_td = st.text_input("Season TDs", value=ai_m.get("Season TDs") or st_tds)
            v_tk = st.text_input("Season Tackles", value=ai_m.get("Season Tackles") or st_tkl)
            v_sk = st.text_input("Season Sacks", value=ai_m.get("Season Sacks") or st_sck)

        if st.form_submit_button("Save Stats & Measurables", type="primary", use_container_width=True):
            cur.execute(
                "UPDATE players SET team=?, position=?, pr_40=?, pr_shuttle=?, pr_vert=?, pr_broad=?, pr_bench=?, pr_squat=?, "
                "stat_yards=?, stat_tds=?, stat_tackles=?, stat_sacks=?, stats_locked=1 WHERE username=?",
                (new_tm.strip(), new_pos, v_40.strip(), v_sh.strip(), v_vt.strip(), v_br.strip(), v_bn.strip(), v_sq.strip(), v_yd.strip(), v_td.strip(), v_tk.strip(), v_sk.strip(), username),
            )
            conn.commit()
            safe_sync(conn)
            st.session_state.pop("fb_ai_stats", None)
            st.success("Saved!")
            st.rerun()
