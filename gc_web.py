"""
GameChanger Scouting Report — Web App
Run: python gc_web.py
Then open http://localhost:5000
"""

import asyncio
import json
import os
import sys
import time
import uuid

def _ensure(pkg, import_as=None):
    try:
        __import__(import_as or pkg)
    except ImportError:
        import subprocess
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])

_ensure("flask")
_ensure("requests")
# Only install Playwright locally — Railway uses refresh-token auth (no browser needed)
if not os.environ.get("GC_REFRESH_TOKEN"):
    _ensure("playwright", "playwright.sync_api")

from flask import Flask, render_template, request
import requests as http

# ---------------------------------------------------------------------------
# Load .env if present (simple parser — no dependency on python-dotenv)
# ---------------------------------------------------------------------------
def _load_env_file():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip())

_load_env_file()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gc_scout

app = Flask(__name__, template_folder="templates")
app.secret_key = os.urandom(24)

BASE       = "https://api.team-manager.gc.com"
GC_AUTH_URL = "https://api.team-manager.gc.com/auth"
GC_CLIENT_ID = "3de9edad-6bd6-4d53-ba82-a75bbc43d6f1"
TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gc_tokens.json")

# ---------------------------------------------------------------------------
# Token persistence
# ---------------------------------------------------------------------------

def _load_tokens():
    try:
        with open(TOKEN_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def _save_tokens(email, data):
    all_tokens = _load_tokens()
    all_tokens[email] = data
    with open(TOKEN_FILE, "w") as f:
        json.dump(all_tokens, f)

def _bootstrap_from_env():
    """
    If GC_REFRESH_TOKEN is set (e.g. on Railway) and the token file has no
    entry for GC_EMAIL, seed the file from env vars so the refresh flow works
    without ever needing Playwright on the server.
    """
    email        = os.environ.get("GC_EMAIL", "")
    refresh_tok  = os.environ.get("GC_REFRESH_TOKEN", "")
    device_id    = os.environ.get("GC_DEVICE_ID", "")
    if not (email and refresh_tok):
        return
    existing = _load_tokens()
    if email in existing and existing[email].get("refresh_token"):
        return  # already seeded from a previous run
    _save_tokens(email, {
        "access_token":    "",
        "access_expires":  0,
        "refresh_token":   refresh_tok,
        "refresh_expires": time.time() + 14 * 86400,
        "device_id":       device_id or str(uuid.uuid4()),
    })
    print("  [auth] bootstrapped token from env vars", flush=True)

_bootstrap_from_env()


# ---------------------------------------------------------------------------
# Auth — Playwright browser login with token caching
# ---------------------------------------------------------------------------

def _playwright_login(email, password):
    """
    Opens a real browser, logs into GC, intercepts the auth token,
    then closes. Only called when no valid cached token exists.
    Returns (access_token, device_id, refresh_token, refresh_expires).
    """
    if os.environ.get("GC_REFRESH_TOKEN"):
        raise RuntimeError(
            "Server environment: GC_REFRESH_TOKEN is set but expired or missing. "
            "Run gc_export_token.py locally and update the Railway env var."
        )
    from playwright.sync_api import sync_playwright

    access_token    = None
    refresh_token   = None
    access_expires  = 0
    refresh_expires = 0
    device_id       = None

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context()
        page    = context.new_page()

        # Intercept /auth responses to capture the token
        def _on_response(response):
            nonlocal access_token, refresh_token, access_expires, refresh_expires
            if "/auth" in response.url and response.status == 200:
                try:
                    data = response.json()
                    if "access" in data:
                        access_token   = data["access"]["data"]
                        access_expires = data["access"].get("expires", 0)
                    if "refresh" in data:
                        refresh_token   = data["refresh"]["data"]
                        refresh_expires = data["refresh"].get("expires", 0)
                except Exception:
                    pass

        page.on("response", _on_response)

        print("  [auth] opening browser for login...", flush=True)
        page.goto("https://web.gc.com/login", wait_until="networkidle")

        # Step 1: fill email and continue
        page.wait_for_selector('input[type="email"], input[name="email"]', timeout=15000)
        page.fill('input[type="email"], input[name="email"]', email)
        time.sleep(0.4)
        page.press('input[type="email"], input[name="email"]', "Enter")

        # Step 2: wait for password field and fill it
        page.wait_for_selector('input[type="password"]', timeout=15000)
        time.sleep(0.4)
        page.fill('input[type="password"]', password)
        time.sleep(0.3)

        # If GC also requires a verification code, the code field will be present.
        # Auto-submit only when there is NO code field — otherwise wait for the
        # user to enter the code manually and click Sign In themselves.
        has_code_field = page.query_selector('input[name="code"], input[autocomplete="one-time-code"]') is not None
        if not has_code_field:
            page.press('input[type="password"]', "Enter")
        else:
            print("  [auth] CHECK YOUR EMAIL — enter the verification code in the browser window, then click Sign In", flush=True)
            print("  [auth] Waiting up to 3 minutes for you to complete login...", flush=True)

        # Wait for auth to complete — up to 3 minutes (user may need to enter a code)
        try:
            page.wait_for_function(
                "() => Object.keys(localStorage).some(k => localStorage.getItem(k) && localStorage.getItem(k).includes('deviceId'))",
                timeout=180000,
            )
        except Exception:
            time.sleep(3)

        # Extract deviceId from localStorage
        try:
            device_id = page.evaluate("""() => {
                for (const k of Object.keys(localStorage)) {
                    try {
                        const v = JSON.parse(localStorage.getItem(k));
                        if (v && v.deviceId) return v.deviceId;
                    } catch(e) {}
                }
                return null;
            }""")
        except Exception:
            pass

        browser.close()

    if not access_token:
        raise ValueError("Login failed — token not captured. Check credentials.")

    if not device_id:
        device_id = str(uuid.uuid4())

    print("  [auth] browser login successful", flush=True)
    return access_token, device_id, refresh_token, refresh_expires


def get_token(email, password):
    """
    Return (access_token, device_id).
    Priority: cached access token → cached refresh token → Playwright login.
    Browser only opens when no valid token exists (first run or every ~14 days).
    """
    saved = _load_tokens().get(email, {})
    now   = time.time()

    # 1. Valid cached access token (skip everything)
    if saved.get("access_expires", 0) > now + 300:
        print("  [auth] using cached access token", flush=True)
        return saved["access_token"], saved.get("device_id", "")

    # 2. Valid refresh token — no browser needed
    if saved.get("refresh_token") and saved.get("refresh_expires", 0) > now + 300:
        try:
            print("  [auth] refreshing access token (no browser)...", flush=True)
            device_id = saved.get("device_id", str(uuid.uuid4()))
            r = http.post(
                GC_AUTH_URL,
                json={"type": "refresh", "token": saved["refresh_token"]},
                headers={
                    "Content-Type": "application/json",
                    "Gc-App-Name": "web", "Gc-App-Version": "0.0.0",
                    "Gc-Client-Id": GC_CLIENT_ID, "Gc-Device-Id": device_id,
                    "Origin": "https://web.gc.com", "Referer": "https://web.gc.com/",
                },
                timeout=15,
            )
            r.raise_for_status()
            d = r.json()
            if "access" in d:
                result = {
                    "access_token":    d["access"]["data"],
                    "access_expires":  d["access"].get("expires", 0),
                    "refresh_token":   d.get("refresh", {}).get("data", saved["refresh_token"]),
                    "refresh_expires": d.get("refresh", {}).get("expires", saved["refresh_expires"]),
                    "device_id":       device_id,
                }
                _save_tokens(email, result)
                print("  [auth] token refreshed", flush=True)
                return result["access_token"], device_id
        except Exception as e:
            resp_text = getattr(getattr(e, 'response', None), 'text', '')
            print(f"  [auth] refresh failed: {e} | response: {resp_text[:300]}", flush=True)

    # 3. Full Playwright login (browser opens briefly)
    access_token, device_id, refresh_token, refresh_expires = _playwright_login(email, password)
    result = {
        "access_token":    access_token,
        "access_expires":  time.time() + 3600,   # GC access tokens ~1hr
        "refresh_token":   refresh_token or "",
        "refresh_expires": refresh_expires or (time.time() + 14 * 86400),
        "device_id":       device_id,
    }
    _save_tokens(email, result)
    return access_token, device_id


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def _ba(val):
    """Format batting average / OBP / SLG without leading zero: .338 not 0.338"""
    s = f"{val:.3f}"
    return s[1:] if s.startswith("0.") else s


def _resolve_team_name(games, team_id, gc_token, device_id):
    """Get the human-readable team name from the API."""
    # Try authenticated team endpoint (most reliable)
    for accept in (
        "application/vnd.gc.com.team+json; version=0.0.0",
        "application/json",
    ):
        try:
            url  = f"https://api.team-manager.gc.com/teams/{team_id}"
            hdrs = gc_scout.build_headers(gc_token, device_id, accept)
            resp = http.get(url, headers=hdrs, timeout=10)
            if resp.ok:
                data = resp.json()
                name = (data.get("name") or
                        data.get("team", {}).get("name"))
                if name and name != team_id:
                    return name
        except Exception:
            pass

    # Fallback: try public team endpoint
    try:
        url  = f"https://api.team-manager.gc.com/public/teams/{team_id}"
        hdrs = {"Gc-App-Name": "web", "Accept": "application/json",
                "Origin": "https://web.gc.com", "Referer": "https://web.gc.com/"}
        resp = http.get(url, headers=hdrs, timeout=10)
        if resp.ok:
            data = resp.json()
            name = data.get("name") or data.get("team_name")
            if name and name != team_id:
                return name
    except Exception:
        pass

    # Last resort: game objects sometimes embed team info
    for g in games[:5]:
        for path in [
            lambda g: g.get("team", {}).get("name"),
            lambda g: g.get("home_team", {}).get("name"),
            lambda g: g.get("team_name"),
        ]:
            try:
                n = path(g)
                if n and n != team_id:
                    return n
            except Exception:
                pass

    return team_id


# Tooltip explanations shown when hovering over column headers
STAT_TIPS = {
    # Batting — basic
    "G":    "Games played",
    "AB":   "At bats",
    "R":    "Runs scored",
    "H":    "Hits",
    "1B":   "Singles",
    "2B":   "Doubles",
    "3B":   "Triples",
    "HR":   "Home runs",
    "RBI":  "Runs batted in",
    "BB":   "Walks (base on balls)",
    "HBP":  "Hit by pitch",
    "SO":   "Strikeouts",
    "SB":   "Stolen bases",
    "CS":   "Caught stealing",
    "SF":   "Sacrifice flies",
    "TB":   "Total bases",
    "AVG":  "Batting average — H ÷ AB",
    "OBP":  "On-base percentage — (H + BB + HBP) ÷ (AB + BB + HBP + SF)",
    "SLG":  "Slugging percentage — TB ÷ AB",
    "OPS":  "On-base plus slugging — OBP + SLG",
    # Batting — advanced
    "PA":     "Plate appearances",
    "R/PA":   "Runs per plate appearance — R ÷ (AB + BB + HBP + SF)",
    "P/PA":   "Pitches seen per plate appearance",
    "K%":     "Strikeout rate — K ÷ PA",
    "BB%":    "Walk rate — BB ÷ PA",
    "KL":     "Strikeouts looking (called third strike)",
    "KS":     "Strikeouts swinging",
    "2KR":    "Two-strike K rate — Ks as % of PAs that reached 2 strikes",
    "Cont%":  "Contact rate — swings that made contact ÷ total swings",
    "GB%":    "Ground ball rate — GBs ÷ balls in play",
    "FB%":    "Fly ball rate — FBs ÷ balls in play",
    "LD%":    "Line drive rate — LDs ÷ balls in play",
    "BABIP":  "Batting average on balls in play — (H − HR) ÷ (AB − K − HR + SF)",
    "Left%":  "% of balls in play hit to left field",
    "Center%":"% of balls in play hit to center field",
    "Right%": "% of balls in play hit to right field",
    "FPS%":   "First pitch strike % — how often the batter sees a first pitch strike",
    "Strk%":  "Strike % — all strikes seen ÷ total pitches seen",
    "QAB":    "Quality at bats — raw count of qualifying at bats",
    "QAB%":   "Quality at bat % — PA qualifying via: 3+ pitches at 2 strikes, 6+ pitch PA, XBH, hard hit, walk, or sacrifice",
    "HH%":    "Hard hit % — hard hit balls ÷ balls in play",
    # Pitching
    "IP":     "Innings pitched",
    "BF":     "Batters faced",
    "ER":     "Earned runs allowed",
    "ERA":    "Earned run average — (ER × 7) ÷ IP  (based on 7-inning game)",
    "WHIP":   "Walks + hits per inning pitched",
    "BAA":    "Batting average against — H allowed ÷ AB against",
    "K/BB":   "Strikeout-to-walk ratio — SO ÷ BB",
    "P/Out":  "Pitches per out recorded",
    "P/IP":   "Pitches per inning pitched",
    "P/BF":   "Pitches per batter faced",
    "Strk%":   "Strike percentage — total strikes thrown ÷ total pitches",
    "Whiff%":  "Swing and miss % — swinging strikes thrown ÷ total pitches tracked",
    "Quick%":  "% of batters faced whose PA ended in 3 pitches or fewer",
    "LO":      "Leadoff outs — innings where the first batter was retired",
    "1-2-3":   "1-2-3 innings — three up, three down, nobody reached",
    "Eff Inn": "Efficient innings — ≤13 pitches thrown in the inning",
    "Pitches": "Total pitches thrown",
}


def _fmt_game_boxscore(boxscore, team_id):
    """Extract per-game hitting and pitching rows from a single boxscore."""
    if not boxscore:
        return [], []

    team_data = boxscore.get(team_id)
    if not team_data:
        candidates = {k: v for k, v in boxscore.items()
                      if isinstance(v, dict) and "players" in v}
        if not candidates:
            return [], []
        team_data = max(candidates.values(), key=lambda v: len(v.get("players", [])))

    player_lookup = {}
    for p in team_data.get("players", []):
        pid    = p.get("id", "")
        number = p.get("number", "")
        last   = p.get("last_name", "")
        first  = p.get("first_name", "")
        player_lookup[pid] = f"#{number} {last}" if number else f"{first} {last}".strip()

    # Per-player stat accumulation for this game only
    phit  = {}   # pid → hitting dict
    ppitch = {}  # pid → pitching dict

    for group in team_data.get("groups", []):
        cat = group.get("category", "")
        for entry in group.get("stats", []):
            pid = entry.get("player_id", "")
            if not pid:
                continue
            s   = entry.get("stats", {})
            nm  = player_lookup.get(pid, f"({pid[:6]})")
            if cat == "lineup":
                ab = s.get("AB", 0)
                bb = s.get("BB", s.get("W", 0))
                if ab > 0 or bb > 0:
                    phit[pid] = {
                        "name": nm, "AB": ab,
                        "H": s.get("H", 0), "2B": 0, "3B": 0, "HR": 0,
                        "BB": bb, "HBP": 0,
                        "K": s.get("SO", s.get("K", 0)),
                        "SF": 0, "R": s.get("R", 0), "RBI": s.get("RBI", 0),
                    }
            elif cat == "pitching":
                ip_raw = s.get("IP", 0)
                if isinstance(ip_raw, (float, int)):
                    w = int(ip_raw); f = round((ip_raw - w) * 10)
                    ip_str = f"{w}.{f}"
                else:
                    ip_str = "0.0"
                if ip_raw > 0 or s.get("BF", 0) > 0:
                    ppitch[pid] = {
                        "name": nm, "IP": ip_str,
                        "H": s.get("H", 0), "R": s.get("R", 0), "ER": s.get("ER", 0),
                        "BB": s.get("BB", 0), "K": s.get("SO", s.get("K", 0)),
                        "BF": s.get("BF", 0), "NP": s.get("NP", 0),
                    }

        # Group-level extras (2B, 3B, HR, #P etc.)
        for stat_block in group.get("extra", []):
            sn = stat_block.get("stat_name", "")
            for entry in stat_block.get("stats", []):
                pid = entry.get("player_id", ""); v = entry.get("value", 0)
                if sn == "2B"  and pid in phit:  phit[pid]["2B"]  += v
                elif sn == "3B"  and pid in phit: phit[pid]["3B"]  += v
                elif sn == "HR"  and pid in phit: phit[pid]["HR"]  += v
                elif sn == "HBP" and pid in phit: phit[pid]["HBP"] += v
                elif sn == "SF"  and pid in phit: phit[pid]["SF"]  += v
                elif sn == "#P"  and pid in ppitch: ppitch[pid]["NP"] += v

    # Top-level extras fallback
    for stat_block in team_data.get("extra", []):
        sn = stat_block.get("stat_name", "")
        for entry in stat_block.get("stats", []):
            pid = entry.get("player_id", ""); v = entry.get("value", 0)
            if sn == "2B"  and pid in phit:  phit[pid]["2B"]  = phit[pid].get("2B", 0) + v
            elif sn == "3B"  and pid in phit: phit[pid]["3B"]  = phit[pid].get("3B", 0) + v
            elif sn == "HR"  and pid in phit: phit[pid]["HR"]  = phit[pid].get("HR", 0) + v
            elif sn == "HBP" and pid in phit: phit[pid]["HBP"] = phit[pid].get("HBP", 0) + v
            elif sn == "SF"  and pid in phit: phit[pid]["SF"]  = phit[pid].get("SF", 0) + v

    hit_rows   = list(phit.values())
    pitch_rows = list(ppitch.values())

    # Hitting totals
    if hit_rows:
        tot = {"name": "TEAM TOTALS"}
        for k in ("AB","H","2B","3B","HR","BB","HBP","K","SF","R","RBI"):
            tot[k] = sum(r.get(k, 0) for r in hit_rows)
        hit_rows.append(tot)

    # Pitching totals (IP needs outs-based addition)
    if pitch_rows:
        total_outs = 0
        for r in pitch_rows:
            try:
                w, f = r["IP"].split(".")
                total_outs += int(w) * 3 + int(f)
            except Exception:
                pass
        ip_str = f"{total_outs // 3}.{total_outs % 3}"
        tot = {
            "name": "TEAM TOTALS", "IP": ip_str,
            "H":  sum(r.get("H",  0) for r in pitch_rows),
            "R":  sum(r.get("R",  0) for r in pitch_rows),
            "ER": sum(r.get("ER", 0) for r in pitch_rows),
            "BB": sum(r.get("BB", 0) for r in pitch_rows),
            "K":  sum(r.get("K",  0) for r in pitch_rows),
            "BF": sum(r.get("BF", 0) for r in pitch_rows),
            "NP": sum(r.get("NP", 0) for r in pitch_rows),
        }
        pitch_rows.append(tot)

    return hit_rows, pitch_rows


def _game_meta(game):
    """Extract date, opponent, H/A, score string, W/L from a game dict."""
    date     = game.get("start_ts", "")[:10]
    opponent = game.get("opponent_team", {}).get("name", "Unknown")

    # home_away field confirmed from API: "home" or "away"
    ha_raw = game.get("home_away", "")
    ha = "H" if ha_raw == "home" else ("A" if ha_raw == "away" else "?")

    # score field confirmed present — structure is {"home": N, "away": N} or similar
    score_obj = game.get("score", {}) or {}
    if not hasattr(_game_meta, "_score_printed"):
        _game_meta._score_printed = True
        print(f"  [score structure] {score_obj}", flush=True)

    home_s = score_obj.get("home", score_obj.get("home_score",
             score_obj.get("home_runs", score_obj.get("r_home"))))
    away_s = score_obj.get("away", score_obj.get("away_score",
             score_obj.get("away_runs", score_obj.get("r_away"))))

    if home_s is not None and away_s is not None and ha != "?":
        score_us   = home_s if ha == "H" else away_s
        score_them = away_s if ha == "H" else home_s
        score_str  = f"{score_us} – {score_them}"
        wl = "W" if score_us > score_them else ("L" if score_us < score_them else "T")
    else:
        score_str = ""
        wl = ""

    return date, opponent, ha, score_str, wl


def run_report(team_id, gc_token, device_id):
    games     = gc_scout.get_games(team_id)
    completed = [g for g in games if g.get("game_status") == "completed"]
    team_name = _resolve_team_name(games, team_id, gc_token, device_id)

    players   = {}
    has_plays = False
    game_log  = []

    for game in completed:
        gid  = game["id"]
        date, opponent, ha, score_str, wl = _game_meta(game)
        entry = {"id": gid, "date": date, "opponent": opponent,
                 "ha": ha, "score": score_str, "wl": wl,
                 "hitting": [], "pitching": [], "team_stats": {}}
        try:
            bs = gc_scout.get_boxscore(gid, gc_token, device_id)
            if bs:
                gc_scout.aggregate_boxscore(bs, players, team_id)
                entry["hitting"], entry["pitching"] = _fmt_game_boxscore(bs, team_id)
                # Extract team totals from hitting rows (last row = TEAM TOTALS)
                if entry["hitting"]:
                    tot = entry["hitting"][-1]
                    entry["team_stats"] = {
                        k: tot.get(k, 0)
                        for k in ("R","H","2B","3B","HR","BB","HBP","K","RBI","AB")
                    }
        except Exception:
            pass
        try:
            plays = gc_scout.get_plays(gid, gc_token, device_id)
        except Exception:
            plays = None
        if plays:
            # Score extraction is separated so aggregation errors don't block it
            try:
                play_list = plays.get("plays", [])
                if play_list and not entry["score"]:
                    last = play_list[-1]
                    hs  = last.get("home_score")
                    as_ = last.get("away_score")
                    if hs is not None and as_ is not None:
                        ha  = entry.get("ha", "?")
                        us   = hs  if ha == "H" else as_
                        them = as_ if ha == "H" else hs
                        entry["score"] = f"{us} – {them}"
                        entry["wl"]    = ("W" if us > them else
                                          "L" if us < them else "T")
            except Exception:
                pass
            try:
                gc_scout.aggregate_plays(plays, players, team_id)
                has_plays = True
            except Exception:
                pass
        game_log.append(entry)
        time.sleep(0.2)

    return players, team_name, len(completed), has_plays, game_log


# ---------------------------------------------------------------------------
# Scouting widgets
# ---------------------------------------------------------------------------

def build_hitter_widgets(players, has_plays):
    """Top 3 dangerous hitters: high OPS, low K%, high 0-0 AVG."""
    MIN_AB = 10
    candidates = []
    for name, p in players.items():
        if p["AB"] < MIN_AB:
            continue
        avg, obp, slg, ops, _ = gc_scout.calc_batting(p)

        # K% — use plays data if available, else SO/AB as proxy
        if has_plays and p["PA_p"] > 0:
            k_pct = (p["K_look"] + p["K_swing"]) / p["PA_p"]
        else:
            k_pct = p["SO"] / p["AB"] if p["AB"] > 0 else 1.0

        # 0-0 count AVG
        cs    = p["count_stats"].get("0-0", {}) if has_plays else {}
        pa_00 = cs.get("PA", 0)
        avg_00 = cs["H"] / pa_00 if pa_00 >= 3 else None

        # Danger score: OPS × (1 − K%) × 0-0 bonus
        score = ops * (1 - k_pct)
        if avg_00 is not None:
            score *= (1 + avg_00)

        candidates.append({
            "name":   name,
            "ops":    f"{ops:.3f}",
            "avg":    f"{avg:.3f}",
            "k_pct":  f"{k_pct:.1%}",
            "avg_00": f"{avg_00:.3f}" if avg_00 is not None else "-",
            "score":  score,
        })

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates[:3]


def build_contact_hitter_widgets(players, has_plays):
    """Top 3 contact hitters: weighted composite of AVG, OBP, low K%, QAB%."""
    MIN_AB = 10
    candidates = []
    for name, p in players.items():
        if p["AB"] < MIN_AB:
            continue
        avg, obp, slg, ops, _ = gc_scout.calc_batting(p)
        if has_plays and p["PA_p"] > 0:
            k_pct   = (p["K_look"] + p["K_swing"]) / p["PA_p"]
            qab_pct = p["qab"] / p["PA_p"]
        else:
            k_pct   = p["SO"] / p["AB"] if p["AB"] > 0 else 0.0
            qab_pct = 0.0
        # Option B: weighted composite
        score = (avg * 0.35) + (obp * 0.35) + ((1 - k_pct) * 0.20) + (qab_pct * 0.10)
        candidates.append({
            "name":    name,
            "avg":     _ba(avg),
            "obp":     _ba(obp),
            "k_pct":   f"{k_pct:.1%}",
            "qab_pct": f"{qab_pct:.1%}" if has_plays and p["PA_p"] > 0 else "—",
            "score":   score,
        })
    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates[:3]


def build_consistent_pitcher_widgets(players):
    """Top 3 consistent pitchers: high IP, low P/Out, high K/BB, high Strike%."""
    pitchers = [(n, p) for n, p in players.items()
                if p["GS_P"] > 0 and p["IP_OUTS"] > 0]
    if not pitchers:
        return []

    avg_ip = sum(p["IP_OUTS"] for _, p in pitchers) / len(pitchers)
    candidates = []

    for name, p in pitchers:
        if p["IP_OUTS"] < avg_ip:
            continue
        c = gc_scout.calc_pitching(p)
        innings   = p["IP_OUTS"] / 3
        k_bb_val  = (p["SO_pitching"] / p["BB_allowed"]
                     if p["BB_allowed"] > 0 else float(p["SO_pitching"]))
        p_out_val = p["Pitches"] / p["IP_OUTS"] if p["IP_OUTS"] > 0 else 99
        strk_val  = p["TS_p"] / p["Pitches"] if p["Pitches"] > 0 else 0

        # Higher IP + higher K/BB + higher Strike% + lower P/Out = better
        score = (innings * k_bb_val * strk_val) / max(p_out_val, 0.01)

        candidates.append({
            "name":  name,
            "ip":    c["IP"],
            "p_out": c["P/Out"],
            "k_bb":  c["K/BB"],
            "strk":  c["Strk%"],
            "score": score,
        })

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates[:3]


def build_pitcher_widgets(players):
    """Top 3 pitchers: qualify by >= avg IP, rank by K/BB and WHIP."""
    pitchers = [(n, p) for n, p in players.items()
                if p["GS_P"] > 0 and p["IP_OUTS"] > 0]
    if not pitchers:
        return []

    avg_ip_outs = sum(p["IP_OUTS"] for _, p in pitchers) / len(pitchers)
    qualified   = []

    for name, p in pitchers:
        if p["IP_OUTS"] < avg_ip_outs:
            continue
        c = gc_scout.calc_pitching(p)
        innings = p["IP_OUTS"] / 3

        k_bb_val = (p["SO_pitching"] / p["BB_allowed"]
                    if p["BB_allowed"] > 0 else float(p["SO_pitching"]))
        whip_val = ((p["BB_allowed"] + p["H_allowed"]) / innings
                    if innings > 0 else 99.0)

        score = k_bb_val / whip_val if whip_val > 0 else 0

        qualified.append({
            "name":  name,
            "ip":    c["IP"],
            "era":   c["ERA"],
            "whip":  c["WHIP"],
            "k_bb":  c["K/BB"],
            "so":    p["SO_pitching"],
            "bb":    p["BB_allowed"],
            "score": score,
        })

    qualified.sort(key=lambda x: x["score"], reverse=True)
    return qualified[:3]


def compute_player_tags(players, has_plays):
    """
    Returns {player_name: [{"label": str, "type": str}, ...]}
    Types: "danger" (red), "warning" (orange), "info" (blue)
    """
    tags = {}

    # --- Box-score tags (no plays data required) ---

    # 👻 Nightmare on the Bases: top 25% of team by SB
    sb_list = sorted(
        [(name, p["SB"]) for name, p in players.items() if p["SB"] > 0],
        key=lambda x: x[1], reverse=True,
    )
    if sb_list:
        cutoff = max(1, len(sb_list) // 4)
        for name, _ in sb_list[:cutoff]:
            tags.setdefault(name, []).append({"label": "👻", "type": "info"})

    if not has_plays:
        return tags

    # --- Plays-derived tags ---
    MIN_PA = 5

    one_pitch_rates = [
        (name, p["one_pitch_pa"] / p["PA_p"])
        for name, p in players.items() if p["PA_p"] >= MIN_PA
    ]
    one_pitch_rates.sort(key=lambda x: x[1], reverse=True)
    first_pitch_swingers = {name for name, _ in one_pitch_rates[:3]}

    for name, p in players.items():
        if p["PA_p"] < MIN_PA:
            continue
        pa  = p["PA_p"]
        bip = p["BIP"]
        k   = p["K_look"] + p["K_swing"]
        ptags = []

        if pa > 0 and k / pa > 0.325:
            ptags.append({"label": "K-Target", "type": "danger"})

        if name in first_pitch_swingers:
            ptags.append({"label": "1P Swinger", "type": "warning"})

        if bip >= 5:
            if p["pull"] / bip > 0.40:
                ptags.append({"label": "Left Side", "type": "info"})
            elif p["oppo"] / bip > 0.40:
                ptags.append({"label": "Right Side", "type": "info"})

        if ptags:
            tags.setdefault(name, []).extend(ptags)

    return tags


def build_defensive_plan(players, has_plays, player_tags):
    """
    Build defensive game plan rows, one per batter, sorted by AB descending.
    Includes shift arrows, OF depth, and approach chips.
    """
    if not players:
        return []

    # --- XBH-based OF depth (bottom 25% = shallow, top 25% = deep) ---
    batters = [(name, p) for name, p in players.items() if p["AB"] > 0]
    batters_by_xbh = sorted(batters, key=lambda x: x[1]["2B"] + x[1]["3B"] + x[1]["HR"])
    n = len(batters_by_xbh)
    depth_map = {}
    for i, (name, _) in enumerate(batters_by_xbh):
        if i < n * 0.25:
            depth_map[name] = "shallow"
        elif i >= n * 0.75:
            depth_map[name] = "deep"
        else:
            depth_map[name] = "middle"

    # --- OPS for "Be Careful" (top 40%) and "Attack the Zone" (bottom 25%) ---
    ops_sorted = sorted(
        [(name, gc_scout.calc_batting(p)[3]) for name, p in batters],
        key=lambda x: x[1], reverse=True
    )
    be_careful_cutoff   = max(1, int(len(ops_sorted) * 0.40))
    bottom25_cutoff     = max(0, int(len(ops_sorted) * 0.75))
    be_careful_names    = {name for name, _ in ops_sorted[:be_careful_cutoff]}
    bottom25_ops_names  = {name for name, _ in ops_sorted[bottom25_cutoff:]}

    # --- "Don't Let Him Beat You" = in ⚡ or 🎯 widget ---
    dont_beat_names = set()
    for name, tags in player_tags.items():
        if any(t["label"] in ("⚡", "🎯") for t in tags):
            dont_beat_names.add(name)

    # --- "Free Swinger" = top 25% K/BB ratio ---
    def _kbb(p):
        if has_plays:
            k  = p["K_look"] + p["K_swing"]
            bb = p["BB"]
        else:
            k, bb = p["SO"], p["BB"]
        if bb == 0:
            return k * 999 if k > 0 else 0
        return k / bb

    kbb_sorted = sorted(batters, key=lambda x: _kbb(x[1]), reverse=True)
    free_swing_cutoff  = max(1, int(len(kbb_sorted) * 0.25))
    free_swing_names   = {name for name, _ in kbb_sorted[:free_swing_cutoff]}

    # --- "Attack the Zone" also triggered by K-Target tag ---
    k_target_names = {
        name for name, p in batters
        if has_plays and p["PA_p"] > 0
        and (p["K_look"] + p["K_swing"]) / p["PA_p"] > 0.325
    }

    rows = []
    for name, p in batters:
        # Direction / shift (plays data only)
        if has_plays:
            dirs = p["pull"] + p["center_dir"] + p["oppo"]
            left_pct  = round(p["pull"]       / dirs * 100) if dirs > 0 else 0
            cntr_pct  = round(p["center_dir"] / dirs * 100) if dirs > 0 else 0
            right_pct = round(p["oppo"]       / dirs * 100) if dirs > 0 else 0
            has_dir   = dirs > 0

            # Arrow points toward dominant BIP side
            if left_pct > right_pct and left_pct > cntr_pct:
                dom = left_pct
                shift = "⇐⇐⇐" if dom > 65 else ("⇐⇐" if dom > 55 else ("⇐" if dom >= 40 else "—"))
            elif right_pct > left_pct and right_pct > cntr_pct:
                dom = right_pct
                shift = "⇒⇒⇒" if dom > 65 else ("⇒⇒" if dom > 55 else ("⇒" if dom >= 40 else "—"))
            else:
                shift = "—"
        else:
            left_pct = cntr_pct = right_pct = 0
            has_dir  = False
            shift    = "—"

        # Approach chips
        chips = []
        is_red = name in dont_beat_names
        if is_red:
            chips.append({"label": "🔴 Don't Let Him Beat You", "cls": "red"})
        else:
            if name in be_careful_names:
                chips.append({"label": "⚠️ Be Careful", "cls": "yellow"})
            if name in k_target_names or name in bottom25_ops_names:
                chips.append({"label": "🎯 Attack the Zone", "cls": "green"})
        if name in free_swing_names:
            chips.append({"label": "🔓 Free Swinger", "cls": "gray"})

        rows.append({
            "name":      name,
            "ab":        p["AB"],
            "tags":      player_tags.get(name, []),
            "left_pct":  left_pct,
            "cntr_pct":  cntr_pct,
            "right_pct": right_pct,
            "has_dir":   has_dir,
            "shift":     shift,
            "of_depth":  depth_map.get(name, "middle"),
            "chips":     chips,
        })

    rows.sort(key=lambda x: x["ab"], reverse=True)
    return rows


def build_pitcher_popup_data(players, player_tags):
    """Per-pitcher data for the pitcher popup overlay."""
    out = {}
    for name, p in players.items():
        if p["GS_P"] == 0:
            continue
        c = gc_scout.calc_pitching(p)
        out[name] = {
            # Banner
            "era": c["ERA"], "whip": c["WHIP"],
            "ip": c["IP"], "k_bb": c["K/BB"],
            "so": p["SO_pitching"], "bb": p["BB_allowed"],
            "bf": p["BF"], "baa": c["BAA"],
            # Efficiency
            "p_out": c["P/Out"], "p_ip": c["P/IP"],
            "p_bf":  c["P/BF"],  "strk": c["Strk%"],
            "whiff": c["Whiff%"],"quick": c["Quick%"],
            # Results
            "lo":      c["LO"],      "inn_123": c["1-2-3"],
            "eff_inn": c["Eff Inn"],
            # Spray chart — where opponents hit the ball
            "pit_zones": {
                "lf":   p.get("pit_zone_lf",   0),
                "cf":   p.get("pit_zone_cf",   0),
                "rf":   p.get("pit_zone_rf",   0),
                "3bss": p.get("pit_zone_3bss", 0),
                "2b1b": p.get("pit_zone_2b1b", 0),
                "p":    p.get("pit_zone_p",    0),
                "c":    p.get("pit_zone_c",    0),
            },
            "also_batter": p["AB"] > 0,
            "tags": player_tags.get(name, []),
        }
    return out


def _calc_rpa(p):
    """R / PA, formatted as .XX without leading zero. Returns '—' if PA=0."""
    pa = p["AB"] + p["BB"] + p["HBP"] + p["SF"]
    if pa == 0:
        return "—"
    val = p["R"] / pa
    s = f"{val:.2f}"
    return s[1:] if s.startswith("0.") else s


def build_batting_rows(players, has_plays):
    rows = []
    all_players = dict(sorted(players.items()))

    for name, p in all_players.items():
        avg, obp, slg, ops, singles = gc_scout.calc_batting(p)
        pa = p["AB"] + p["BB"] + p["HBP"] + p["SF"]
        row = {
            "Name": name, "G": p["G"], "AB": p["AB"], "PA": pa, "R": p["R"],
            "H": p["H"], "1B": singles, "2B": p["2B"], "3B": p["3B"],
            "HR": p["HR"], "RBI": p["RBI"], "BB": p["BB"], "HBP": p["HBP"],
            "SO": p["SO"], "SB": p["SB"], "CS": p["CS"], "SF": p["SF"],
            "TB": p["TB"],
            "AVG": _ba(avg), "OBP": _ba(obp),
            "SLG": _ba(slg), "OPS": _ba(ops),
            "R/PA": _calc_rpa(p),
        }
        if has_plays:
            row.update(gc_scout.calc_batting_plays(p))
            row["QAB"] = p.get("qab", 0)
        rows.append(row)

    totals = gc_scout.build_totals_player(players)
    avg, obp, slg, ops, singles = gc_scout.calc_batting(totals)
    t_pa = totals["AB"] + totals["BB"] + totals["HBP"] + totals["SF"]
    trow = {
        "Name": "TEAM TOTALS", "G": totals["G"], "AB": totals["AB"], "PA": t_pa,
        "R": totals["R"],
        "H": totals["H"], "1B": singles, "2B": totals["2B"], "3B": totals["3B"],
        "HR": totals["HR"], "RBI": totals["RBI"], "BB": totals["BB"], "HBP": totals["HBP"],
        "SO": totals["SO"], "SB": totals["SB"], "CS": totals["CS"], "SF": totals["SF"],
        "TB": totals["TB"],
        "AVG": _ba(avg), "OBP": _ba(obp),
        "SLG": _ba(slg), "OPS": _ba(ops),
        "R/PA": _calc_rpa(totals),
    }
    if has_plays:
        trow.update(gc_scout.calc_batting_plays(totals))
        trow["QAB"] = totals.get("qab", 0)
    rows.append(trow)
    return rows


def build_player_popup_data(players, has_plays, player_tags):
    """Build per-player data dict for the popup overlay (embedded as JSON in page)."""
    out = {}
    for name, p in players.items():
        avg, obp, slg, ops, _ = gc_scout.calc_batting(p)
        adv = gc_scout.calc_batting_plays(p) if has_plays and p["PA_p"] > 0 else {}

        out[name] = {
            # Season line
            "avg": _ba(avg), "obp": _ba(obp), "slg": _ba(slg), "ops": _ba(ops),
            "rpa": _calc_rpa(p),
            # Basic counting
            "G": p["G"], "AB": p["AB"], "H": p["H"], "R": p["R"],
            "2B": p["2B"], "3B": p["3B"], "HR": p["HR"],
            "RBI": p["RBI"], "BB": p["BB"], "SO": p["SO"], "SB": p["SB"],
            # Approach (plays)
            "K%":    adv.get("K%",    "—"), "BB%":   adv.get("BB%",   "—"),
            "PPA":   adv.get("P/PA",  "—"), "Cont%": adv.get("Cont%", "—"),
            "2KR":   adv.get("2KR",   "—"), "FPS%":  adv.get("FPS%",  "—"),
            "QAB%":  adv.get("QAB%",  "—"), "HH%":   adv.get("HH%",   "—"),
            # Batted ball
            "GB%":   adv.get("GB%",   "—"), "FB%":   adv.get("FB%",   "—"),
            "LD%":   adv.get("LD%",   "—"), "BABIP": adv.get("BABIP", "—"),
            "Left%": adv.get("Left%", "—"), "Cntr%": adv.get("Center%","—"),
            "Rght%": adv.get("Right%","—"),
            # Spray chart zones (raw counts — use .get() for safety)
            "zones": {
                "lf":   p.get("zone_lf",   0), "cf":   p.get("zone_cf",   0),
                "rf":   p.get("zone_rf",   0), "3bss": p.get("zone_3bss", 0),
                "2b1b": p.get("zone_2b1b", 0), "p":    p.get("zone_p",    0),
                "c":    p.get("zone_c",    0),
            },
            # Count AVG (all 12 counts)
            "counts": {
                c: _count_fmt(
                    p["count_stats"].get(c, {}).get("H",  0),
                    p["count_stats"].get(c, {}).get("PA", 0),
                )
                for c in gc_scout.COUNT_COLUMNS
            } if p.get("count_stats") else {},
            # Tags
            "tags": player_tags.get(name, []),
            # Counting stats for secondary popup line
            "RBI": p["RBI"],
            "R":   p["R"],
            "sb_att": (f"{p['SB']}/{p['SB']+p['CS']}"
                       if (p["SB"] + p["CS"]) > 0 else "—"),
        }
    return out


def _pitch_row(name, p, g_key="GS_P"):
    """Basic pitching row — core counting stats and ERA/WHIP/K-BB/BAA."""
    c = gc_scout.calc_pitching(p)
    return {
        "Name": name, "G": p[g_key], "IP": c["IP"],
        "BF": p["BF"], "ER": p["ER"],
        "H": p["H_allowed"], "BB": p["BB_allowed"],
        "SO": p["SO_pitching"], "Pitches": p["Pitches"],
        "ERA": c["ERA"], "WHIP": c["WHIP"], "K/BB": c["K/BB"], "BAA": c["BAA"],
    }


def _pitch_adv_row(name, p):
    """Advanced pitching row — efficiency and plays-derived stats."""
    c = gc_scout.calc_pitching(p)
    return {
        "Name": name,
        "P/Out": c["P/Out"], "P/IP": c["P/IP"], "P/BF": c["P/BF"],
        "Strk%": c["Strk%"], "Whiff%": c["Whiff%"], "Quick%": c["Quick%"],
        "LO": c["LO"], "1-2-3": c["1-2-3"], "Eff Inn": c["Eff Inn"],
    }


def build_pitching_rows(players):
    rows = []
    pitchers = {n: p for n, p in sorted(players.items()) if p["GS_P"] > 0}
    if not pitchers:
        return rows
    for name, p in pitchers.items():
        rows.append(_pitch_row(name, p))
    totals = gc_scout.build_totals_player(players)
    rows.append(_pitch_row("TEAM TOTALS", totals))
    return rows


def build_pitching_adv_rows(players):
    rows = []
    pitchers = {n: p for n, p in sorted(players.items()) if p["GS_P"] > 0}
    if not pitchers:
        return rows
    for name, p in pitchers.items():
        rows.append(_pitch_adv_row(name, p))
    totals = gc_scout.build_totals_player(players)
    rows.append(_pitch_adv_row("TEAM TOTALS", totals))
    return rows


def _count_fmt(h, pa):
    """Format count AVG as .273 (3/11)"""
    if pa == 0:
        return "-"
    return f"{_ba(h/pa)} ({h}/{pa})"


def build_count_rows(players):
    rows = []
    for name, p in sorted(players.items()):
        if not p.get("count_stats"):
            continue
        row = {"Name": name}
        for c in gc_scout.COUNT_COLUMNS:
            cs = p["count_stats"].get(c, {})
            row[c] = _count_fmt(cs.get("H", 0), cs.get("PA", 0))
        rows.append(row)
    totals = gc_scout.build_totals_player(players)
    trow = {"Name": "TEAM TOTALS"}
    for c in gc_scout.COUNT_COLUMNS:
        cs = totals["count_stats"].get(c, {})
        trow[c] = _count_fmt(cs.get("H", 0), cs.get("PA", 0))
    rows.append(trow)
    return rows


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def index():
    has_saved_creds = bool(
        os.environ.get("GC_EMAIL") and
        (os.environ.get("GC_PASSWORD") or os.environ.get("GC_REFRESH_TOKEN"))
    )
    return render_template("index.html", has_saved_creds=has_saved_creds)


@app.route("/report", methods=["POST"])
def report():
    team_url = request.form.get("team_url", "").strip()
    # Use form values if provided, otherwise fall back to .env
    email    = request.form.get("email",    "").strip() or os.environ.get("GC_EMAIL",    "")
    password = request.form.get("password", "").strip() or os.environ.get("GC_PASSWORD", "")

    server_mode = bool(os.environ.get("GC_REFRESH_TOKEN"))
    if not team_url or not email or (not password and not server_mode):
        return render_template("index.html", error="All fields are required.",
                               has_saved_creds=bool(os.environ.get("GC_EMAIL")))

    team_id = gc_scout.extract_team_id(team_url)

    try:
        gc_token, device_id = get_token(email, password)
    except Exception as e:
        return render_template("index.html", error=f"Login failed: {e}")

    try:
        players, team_name, game_count, has_plays, game_log = run_report(team_id, gc_token, device_id)
    except Exception as e:
        return render_template("index.html", error=f"Data fetch failed: {e}")

    if not players:
        return render_template("index.html",
                               error="No player data found. Check the team URL.")

    batting      = build_batting_rows(players, has_plays)
    pitching     = build_pitching_rows(players)
    pitching_adv = build_pitching_adv_rows(players)
    count        = build_count_rows(players) if has_plays else []
    pitching_cols     = list(pitching[0].keys())     if pitching     else []
    pitching_adv_cols = list(pitching_adv[0].keys()) if pitching_adv else []
    count_cols        = ["Name"] + gc_scout.COUNT_COLUMNS if count else []

    # Split batting into basic and advanced tables
    BATTING_BASE = ["Name","G","AB","PA","R","H","1B","2B","3B","HR",
                    "RBI","BB","HBP","SO","SB","CS","SF","TB",
                    "AVG","OBP","SLG","OPS"]
    BATTING_ADV  = ["Name","R/PA","P/PA","K%","BB%","KL","KS","2KR",
                    "Cont%","GB%","FB%","LD%","BABIP",
                    "Direction","FPS%",
                    "QAB","QAB%","HH%"]
    batting_base_cols = BATTING_BASE
    batting_adv_cols  = BATTING_ADV if has_plays else []

    # 1. Basic scouting tags (K-Target, 1P Swinger, direction)
    player_tags = compute_player_tags(players, has_plays)

    # 2. Widgets
    top_hitters      = build_hitter_widgets(players, has_plays)
    top_contact      = build_contact_hitter_widgets(players, has_plays)
    top_consistent_p = build_consistent_pitcher_widgets(players)
    top_pitchers     = build_pitcher_widgets(players)

    # 3. Add widget-membership emoji tags to player_tags
    for entry in top_hitters:
        player_tags.setdefault(entry["name"], []).append({"label": "⚡", "type": "warning"})
    for entry in top_contact:
        player_tags.setdefault(entry["name"], []).append({"label": "🎯", "type": "info"})
    for entry in top_consistent_p:
        player_tags.setdefault(entry["name"], []).append({"label": "🎖️", "type": "info"})
    for entry in top_pitchers:
        player_tags.setdefault(entry["name"], []).append({"label": "💪", "type": "warning"})

    # 4. Popup data — built last so player_tags is complete
    player_popup_data  = build_player_popup_data(players, has_plays, player_tags)
    pitcher_popup_data = build_pitcher_popup_data(players, player_tags)
    defensive_plan     = build_defensive_plan(players, has_plays, player_tags)

    return render_template("results.html",
        team_name=team_name,
        game_count=game_count,
        has_plays=has_plays,
        batting=batting,
        batting_base_cols=batting_base_cols,
        batting_adv_cols=batting_adv_cols,
        pitching=pitching,     pitching_cols=pitching_cols,
        pitching_adv=pitching_adv, pitching_adv_cols=pitching_adv_cols,
        count=count,       count_cols=count_cols,
        top_hitters=top_hitters,
        top_contact=top_contact,
        top_consistent_p=top_consistent_p,
        top_pitchers=top_pitchers,
        player_tags=player_tags,
        game_log=game_log,
        STAT_TIPS=STAT_TIPS,
        player_popup_data=player_popup_data,
        pitcher_popup_data=pitcher_popup_data,
        defensive_plan=defensive_plan,
    )


if __name__ == "__main__":
    import webbrowser, threading
    def _open():
        time.sleep(1.2)
        webbrowser.open("http://localhost:5000")
    threading.Thread(target=_open, daemon=True).start()
    print("\nGC Scout running at http://localhost:5000\n")
    app.run(debug=False, host="0.0.0.0", port=5000)
