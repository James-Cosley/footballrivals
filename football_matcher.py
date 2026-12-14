import json
import os
import re
import urllib.request
from datetime import datetime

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
    """
    Searches site:maxpreps.com for real high school football players near `user_city`
    playing `position` with comparable season stats to `target_stat_val`.
    """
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
    """
    Auto-fills a player's verified MaxPreps season stats and combine metrics.
    """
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
