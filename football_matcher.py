import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

POSITIONS = ["QB", "RB", "WR", "TE", "OL", "DL", "LB", "DB", "K/P", "ATH"]

COMBINE_TO_DB_COL = {
    "40-Yard Dash": "pr_40",
    "5-10-5 Shuttle": "pr_shuttle",
    "Vertical Jump": "pr_vert",
    "Broad Jump": "pr_broad",
    "Bench Press (225)": "pr_bench",
    "Squat Max": "pr_squat",
    "Season Yards": "stat_yards",
    "Season TDs": "stat_tds",
    "Season Tackles": "stat_tackles",
    "Season Sacks": "stat_sacks",
}


def _parse_num(val_str: str) -> float | None:
    if not val_str:
        return None
    cleaned = re.sub(r"[^0-9.]", "", str(val_str))
    try:
        v = float(cleaned)
        return v if v > 0 else None
    except ValueError:
        return None


def _call_gemini_grounded_raw(prompt: str) -> Any:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": 0.0},
    }
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=22) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        text_out = raw["candidates"][0]["content"]["parts"][0]["text"].strip()
        text_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_out).strip()
        return json.loads(text_out)
    except Exception:
        return None


def fetch_football_player_stats(player_name: str, school: str = "", position: str = "") -> dict[str, Any]:
    """Searches MaxPreps and combine sources for a football player's verified season stats & measurables."""
    name_clean = (player_name or "").strip()
    if not name_clean:
        return {}

    school_hint = f' at "{school.strip()}"' if school.strip() else ""
    pos_hint = f" ({position})" if position else ""
    prompt = f"""Search MaxPreps and football recruiting databases for high school football player "{name_clean}"{pos_hint}{school_hint}.

STRICT RULES:
1. ONLY include verified numbers found in MaxPreps or official combine results for "{name_clean}".
2. Leave unverified fields as "". Never invent stats.

Respond ONLY with valid JSON (no markdown fences):
{{
  "found": true,
  "school": "Official High School Name",
  "position": "QB",
  "profile_url": "https://www.maxpreps.com/...",
  "metrics": {{
    "40-Yard Dash": "",
    "5-10-5 Shuttle": "",
    "Vertical Jump": "",
    "Broad Jump": "",
    "Bench Press (225)": "",
    "Squat Max": "",
    "Season Yards": "",
    "Season TDs": "",
    "Season Tackles": "",
    "Season Sacks": ""
  }}
}}"""

    data = _call_gemini_grounded_raw(prompt)
    if not isinstance(data, dict):
        return {}

    raw_metrics = data.get("metrics") or {}
    clean_metrics = {
        k: str(raw_metrics.get(k, "")).strip()
        for k in COMBINE_TO_DB_COL.keys()
        if str(raw_metrics.get(k, "")).strip()
    }
    return {
        "found": bool(clean_metrics),
        "school": str(data.get("school", "")).strip(),
        "position": str(data.get("position", "")).strip(),
        "profile_url": str(data.get("profile_url", "")).strip(),
        "metrics": clean_metrics,
    }


def auto_sync_player_stats(conn, cur, username: str, school_hint: str = "", force: bool = False, respect_manual_lock: bool = True) -> dict[str, str]:
    """Refreshes a player's MaxPreps/combine metrics every 24h unless manually locked."""
    u_clean = (username or "").strip()
    if not u_clean:
        return {}

    cur.execute(
        "SELECT team, position, COALESCE(last_sync, ''), COALESCE(stats_locked, 0) FROM players WHERE username = ?",
        (u_clean,),
    )
    row = cur.fetchone()
    if not row:
        return {}

    db_team, db_pos, last_sync, stats_locked = row
    if respect_manual_lock and int(stats_locked or 0) == 1 and not force:
        return {}

    if not force and last_sync:
        try:
            if (datetime.utcnow() - datetime.fromisoformat(last_sync)).total_seconds() < 86400:
                return {}
        except Exception:
            pass

    fetched = fetch_football_player_stats(u_clean, school=school_hint or db_team or "", position=db_pos or "")
    now_iso = datetime.utcnow().isoformat(timespec="seconds")

    if not fetched.get("found"):
        cur.execute("UPDATE players SET last_sync = ? WHERE username = ?", (now_iso, u_clean))
        conn.commit()
        return {}

    metrics = fetched["metrics"]
    set_clauses = ["last_sync = ?"]
    params: list[Any] = [now_iso]

    if fetched.get("school") and not db_team:
        set_clauses.append("team = ?")
        params.append(fetched["school"])

    for k, val in metrics.items():
        col = COMBINE_TO_DB_COL.get(k)
        if col and val:
            set_clauses.append(f"{col} = ?")
            params.append(val)

    params.append(u_clean)
    cur.execute(f"UPDATE players SET {', '.join(set_clauses)} WHERE username = ?", tuple(params))
    conn.commit()
    return metrics


def search_football_rivals(city: str, position: str, metric_name: str, user_val_str: str) -> list[dict[str, Any]]:
    """Finds real high school football rivals at the same position with similar combine or MaxPreps stats."""
    target_num = _parse_num(user_val_str)
    area = city.strip() or "California / USA"
    prompt = f"""Search MaxPreps 2025 and 2026 high school football stat leaders near {area} for varsity {position} players whose {metric_name} is close to {user_val_str}.

STRICT RULES:
1. ONLY return real players whose exact stats appear in MaxPreps search results.
2. Never fabricate player names, schools, or stats.

Respond ONLY with valid JSON array (no markdown fences) of up to 5 players:
[
  {{
    "username": "First Last",
    "school": "High School Name",
    "position": "{position}",
    "metric": "{metric_name}",
    "value": "Exact stat or time",
    "profile_url": "https://www.maxpreps.com/..."
  }}
]"""

    data = _call_gemini_grounded_raw(prompt)
    raw_hits = data if isinstance(data, list) else []
    results = []
    seen = set()

    for item in raw_hits:
        name = str(item.get("username", "")).strip()
        school = str(item.get("school", "")).strip() or area
        val = str(item.get("value", "")).strip()
        prof_url = str(item.get("profile_url", "")).strip()
        if not name or not val or name.lower() in seen:
            continue
        seen.add(name.lower())
        cand_num = _parse_num(val)
        diff = abs(cand_num - target_num) if (cand_num is not None and target_num is not None) else 0.0
        if not prof_url.startswith("https://www.maxpreps.com/"):
            prof_url = f"https://www.maxpreps.com/search/default.aspx?type=athlete&search={urllib.parse.quote(name + ' ' + school)}"
        results.append({
            "username": name,
            "school": school,
            "position": position,
            "metric": metric_name,
            "value": val,
            "diff": round(diff, 2),
            "profile_url": prof_url,
        })

    results.sort(key=lambda x: x["diff"])
    return results[:5]
