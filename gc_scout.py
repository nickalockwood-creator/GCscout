"""
GameChanger Scouting Report Generator
"""

import csv
import re
import sys
import time

try:
    import requests
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"])
    import requests

BASE = "https://api.team-manager.gc.com"

_PLAYER_ID_RE = re.compile(r"\$\{([^}]+)\}")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def build_headers(gc_token, gc_device_id, accept):
    return {
        "Gc-Token": gc_token,
        "Gc-Device-Id": gc_device_id,
        "Gc-App-Name": "web",
        "Accept": accept,
        "Origin": "https://web.gc.com",
        "Referer": "https://web.gc.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/148.0.0.0 Safari/537.36"
        ),
    }


def safe_get(url, headers, timeout=15):
    resp = requests.get(url, headers=headers, timeout=timeout)
    if resp.status_code in (304, 404, 204):
        return None
    resp.raise_for_status()
    if not resp.text.strip():
        return None
    return resp.json()


# ---------------------------------------------------------------------------
# API calls
# ---------------------------------------------------------------------------

def extract_team_id(url_or_id):
    match = re.search(r"/teams/([^/?#]+)", url_or_id)
    return match.group(1) if match else url_or_id.strip()


def get_games(team_id):
    url = f"{BASE}/public/teams/{team_id}/games"
    headers = {
        "Gc-App-Name": "web",
        "Accept": "application/vnd.gc.com.public_team_schedule_event:list+json; version=0.0.0",
        "Origin": "https://web.gc.com",
        "Referer": "https://web.gc.com/",
    }
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        return data
    for key in ("games", "events", "data"):
        if key in data:
            return data[key]
    return data


def get_boxscore(game_id, gc_token, gc_device_id):
    url = f"{BASE}/game-stream-processing/{game_id}/boxscore"
    headers = build_headers(
        gc_token, gc_device_id,
        "application/vnd.gc.com.event_box_score+json; version=0.0.0",
    )
    return safe_get(url, headers)


def get_plays(game_id, gc_token, gc_device_id):
    url = f"{BASE}/game-stream-processing/{game_id}/plays"
    headers = build_headers(
        gc_token, gc_device_id,
        "application/vnd.gc.com.event_plays+json; version=0.0.0",
    )
    return safe_get(url, headers)


# ---------------------------------------------------------------------------
# Player record
# ---------------------------------------------------------------------------

def init_player(name):
    return {
        "name": name, "G": 0,
        # --- Batting (box score) ---
        "AB": 0, "R": 0, "H": 0, "2B": 0, "3B": 0, "HR": 0,
        "RBI": 0, "BB": 0, "SO": 0, "TB": 0,
        "HBP": 0, "SF": 0, "SB": 0, "CS": 0,
        # --- Pitching (box score) ---
        "GS_P": 0, "IP_OUTS": 0, "BF": 0, "ER": 0,
        "H_allowed": 0, "BB_allowed": 0, "SO_pitching": 0, "Pitches": 0,
        "HBP_p": 0,   # batters hit by pitch (pitcher side)
        "TS_p": 0,    # total strikes thrown
        # --- Pitcher-side plays stats (attributed from opponent at-bats) ---
        "pit_whiffs": 0,        # swinging strikes thrown
        "pit_pitches_p": 0,     # pitches tracked from plays
        "pit_bf_p": 0,          # opponent BF tracked from plays
        "pit_quick_bf": 0,      # opponent BF ending in ≤3 pitches
        "pit_leadoff_outs": 0,  # innings where leadoff batter was retired
        "pit_inn_started": 0,   # half-innings started
        "pit_123_inn": 0,       # 1-2-3 innings (3 up, 3 down)
        "pit_eff_inn": 0,       # innings with ≤13 pitches
        # --- Batting (plays-derived) ---
        "PA_p": 0,           # plate appearances counted from plays
        "pitches_seen": 0,
        "K_look": 0,         # strikeouts looking
        "K_swing": 0,        # strikeouts swinging
        "swings": 0,         # total swings (whiff + foul + in-play)
        "whiffs": 0,         # swings and misses
        "BIP": 0,            # balls put in play (hits + outs in play)
        "GB": 0, "FB": 0, "LD": 0, "PU": 0,
        "pull": 0, "center_dir": 0, "oppo": 0,
        "FP_strike": 0,      # first-pitch strikes
        "FP_total": 0,       # PAs where first pitch was tracked
        "strikes_seen": 0,
        "one_pitch_pa": 0,   # PAs ending on the first pitch
        "two_strike_pa": 0,  # PAs that reached a 2-strike count
        "two_strike_k": 0,   # Ks among two-strike PAs
        "qab": 0,            # quality at bats
        "hard_hit": 0,       # hard hit balls in play
        # Spray chart zones — batter (where our players hit the ball)
        "zone_lf": 0, "zone_cf": 0, "zone_rf": 0,
        "zone_3bss": 0, "zone_2b1b": 0, "zone_p": 0, "zone_c": 0,
        # Spray chart zones — pitcher (where opponents hit against this pitcher)
        "pit_zone_lf": 0, "pit_zone_cf": 0, "pit_zone_rf": 0,
        "pit_zone_3bss": 0, "pit_zone_2b1b": 0, "pit_zone_p": 0, "pit_zone_c": 0,
        "count_stats": {},   # {"B-S": {"PA": n, "H": n}}
    }


# ---------------------------------------------------------------------------
# Box score aggregation (unchanged logic)
# ---------------------------------------------------------------------------

def aggregate_boxscore(boxscore, players, team_id):
    if not boxscore:
        return

    team_data = boxscore.get(team_id)
    if not team_data:
        candidates = {k: v for k, v in boxscore.items()
                      if isinstance(v, dict) and "players" in v}
        if not candidates:
            return
        team_data = max(candidates.values(), key=lambda v: len(v.get("players", [])))

    player_lookup = {}
    for p in team_data.get("players", []):
        pid = p.get("id", "")
        first = p.get("first_name", "")
        last = p.get("last_name", "")
        number = p.get("number", "")
        display = (f"#{number} {first} {last}".strip()
                   if number else f"{first} {last}".strip())
        player_lookup[pid] = display

    for group in team_data.get("groups", []):
        category = group.get("category", "")
        for entry in group.get("stats", []):
            pid = entry.get("player_id", "")
            if not pid:
                continue
            name = player_lookup.get(pid, f"Unknown ({pid[:8]})")
            if name not in players:
                players[name] = init_player(name)
            p = players[name]
            s = entry.get("stats", {})

            if category == "lineup":
                ab = s.get("AB", 0)
                if ab > 0:
                    p["G"] += 1
                p["AB"]  += ab
                p["R"]   += s.get("R", 0)
                p["H"]   += s.get("H", 0)
                p["RBI"] += s.get("RBI", 0)
                p["BB"]  += s.get("BB", s.get("W", 0))
                p["SO"]  += s.get("SO", s.get("K", 0))

            elif category == "pitching":
                ip_raw = s.get("IP", 0)
                if isinstance(ip_raw, (float, int)):
                    whole = int(ip_raw)
                    frac = round((ip_raw - whole) * 10)
                    ip_outs = whole * 3 + frac
                else:
                    ip_outs = 0
                if ip_outs > 0 or s.get("BF", 0) > 0:
                    p["GS_P"]        += 1
                    p["IP_OUTS"]     += ip_outs
                    p["BF"]          += s.get("BF", s.get("TBF", s.get("batters_faced", 0)))
                    p["ER"]          += s.get("ER", 0)
                    p["H_allowed"]   += s.get("H", 0)
                    p["BB_allowed"]  += s.get("BB", 0)
                    p["SO_pitching"] += s.get("SO", s.get("K", 0))
                    p["Pitches"]     += s.get("NP", 0)

        # Group-level extras
        for stat_block in group.get("extra", []):
            stat_name = stat_block.get("stat_name", "")
            for entry in stat_block.get("stats", []):
                pid   = entry.get("player_id", "")
                value = entry.get("value", 0)
                name  = player_lookup.get(pid, f"Unknown ({pid[:8]})")
                if name not in players:
                    players[name] = init_player(name)
                p = players[name]
                if category == "lineup":
                    if stat_name == "2B":          p["2B"]  += value
                    elif stat_name == "3B":        p["3B"]  += value
                    elif stat_name == "HR":        p["HR"]  += value
                    elif stat_name == "HBP":       p["HBP"] += value
                    elif stat_name in ("SF","SHF"):p["SF"]  += value
                    elif stat_name == "SB":        p["SB"]  += value
                    elif stat_name == "CS":        p["CS"]  += value
                    # TB provided by GC — use it only if we haven't computed it ourselves yet
                elif category == "pitching":
                    if stat_name == "#P":               p["Pitches"] += value
                    elif stat_name in ("BF", "TBF"):    p["BF"]      += value
                    elif stat_name == "TS":             p["TS_p"]    += value
                    elif stat_name == "HBP":            p["HBP_p"]   += value

    # Team-level extras fallback (confirmed empty for this API version, kept for safety)
    for stat_block in team_data.get("extra", []):
        stat_name = stat_block.get("stat_name", "")
        for entry in stat_block.get("stats", []):
            pid   = entry.get("player_id", "")
            value = entry.get("value", 0)
            name  = player_lookup.get(pid)
            if not name:
                continue
            if name not in players:
                players[name] = init_player(name)
            p = players[name]
            if stat_name == "2B":            p["2B"]      += value
            elif stat_name == "3B":          p["3B"]      += value
            elif stat_name == "HR":          p["HR"]      += value
            elif stat_name == "HBP":         p["HBP"]     += value
            elif stat_name in ("SF","SHF"):  p["SF"]      += value
            elif stat_name == "SB":          p["SB"]      += value
            elif stat_name == "CS":          p["CS"]      += value
            elif stat_name == "#P":          p["Pitches"] += value
            elif stat_name in ("BF","TBF"):  p["BF"]      += value

    for name, p in players.items():
        singles = max(0, p["H"] - p["2B"] - p["3B"] - p["HR"])
        p["TB"] = singles + (p["2B"] * 2) + (p["3B"] * 3) + (p["HR"] * 4)


# ---------------------------------------------------------------------------
# Plays parsing helpers
# ---------------------------------------------------------------------------

def _extract_batter_id(final_details):
    """
    Batter is the first ${<player_id>} token in final_details[0].template.
    GC templates look like: "${lXJ8FcnNVnYP} singles to left field"
    """
    if not final_details:
        return None
    template = final_details[0].get("template", "")
    match = _PLAYER_ID_RE.search(template)
    return match.group(1) if match else None


def _extract_pitcher_id(final_details):
    """
    Pitcher ID appears in K and BB templates:
    "${batter_id} strikes out swinging, ${pitcher_id} pitching"
    "${batter_id} walks, ${pitcher_id} pitching"
    Returns pitcher_id string or None.
    """
    if not final_details:
        return None
    template = final_details[0].get("template", "")
    if " pitching" not in template:
        return None
    match = re.search(r"\$\{([^}]+)\}\s+pitching", template)
    return match.group(1) if match else None


def _classify_outcome(template):
    """Return a string outcome tag from name_template.template, or None if not a PA."""
    t = template.lower()
    if "strikeout" in t or "strike out" in t:
        return "K"
    if "home run" in t:
        return "HR"
    if "triple" in t:
        return "3B"
    if "double play" in t or "twin killing" in t:
        return "OUT_BIP"
    if "double" in t:
        return "2B"
    if "single" in t:
        return "1B"
    if "walk" in t or "base on balls" in t:
        return "BB"
    if "hit by pitch" in t:
        return "HBP"
    # Any play that changes outs and isn't the above → out in play
    # We pass did_outs_change separately for this check.
    if any(x in t for x in (
        "groundout", "ground out", "flyout", "fly out", "lineout", "line out",
        "popout", "pop out", "pop up", "force out", "double play", "fielder",
        "sac", "sacrifice", "bunt", "out",
    )):
        return "OUT_BIP"
    return None


def _parse_pitches(at_plate_details, outcome):
    """
    Walk at_plate_details pitch-by-pitch and return a stats dict.

    Pitch template patterns observed:
      "Ball N"            → ball
      "Strike N looking"  → called strike
      "Strike N swinging" → swinging strike (whiff)
      "Foul"              → foul ball (swing, no whiff)
      "In play, ..."      → ball in play (swing)
    """
    total = len(at_plate_details)
    strikes_seen = 0
    swings = 0
    whiffs = 0
    fp_tracked = bool(total)
    fp_strike = 0
    k_looking = False
    live_s = 0              # running strike count
    reached_two_strikes = False
    pitches_at_2s = 0       # pitches thrown while count already shows 2 strikes

    # Running count to reconstruct count at final pitch
    b, s = 0, 0

    for i, detail in enumerate(at_plate_details):
        raw = detail.get("template", "")
        t = raw.lower()
        is_last = (i == total - 1)

        # First pitch strike flag
        if i == 0:
            if re.match(r"strike", t) or "foul" in t:
                fp_strike = 1

        # Count pitches while already at 2 strikes (before updating live_s)
        if live_s >= 2:
            reached_two_strikes = True
            pitches_at_2s += 1

        if re.match(r"ball\s+\d", t):
            if not is_last:
                b = min(b + 1, 3)
        elif "foul" in t:
            strikes_seen += 1
            swings += 1
            live_s = min(live_s + 1, 2)
            if not is_last:
                s = min(s + 1, 2)
        elif "swinging" in t:
            strikes_seen += 1
            swings += 1
            whiffs += 1
            live_s += 1
            if is_last and outcome == "K":
                k_looking = False
            if not is_last:
                s = min(s + 1, 2)
        elif "looking" in t:
            strikes_seen += 1
            live_s += 1
            if is_last and outcome == "K":
                k_looking = True
            if not is_last:
                s = min(s + 1, 2)
        elif "in play" in t:
            swings += 1

        if live_s >= 2:
            reached_two_strikes = True

    final_count = f"{b}-{s}" if total else None

    return {
        "total":               total,
        "strikes":             strikes_seen,
        "swings":              swings,
        "whiffs":              whiffs,
        "fp_tracked":          fp_tracked,
        "fp_strike":           fp_strike,
        "k_looking":           k_looking,
        "final_count":         final_count,
        "one_pitch":           (total == 1),
        "reached_two_strikes": reached_two_strikes,
        "pitches_at_2s":       pitches_at_2s,
    }


def _classify_batted_ball(template):
    """
    Return (btype, direction) from a final_details template string.
    btype: "GB" | "FB" | "LD" | "PU" | None
    direction: "left" | "center" | "right" | None
    Direction is field side (left field = left side), pull/oppo depends on handedness
    which we don't have — callers label columns as L/C/R.
    """
    t = template.lower()

    if "line drive" in t or " liner" in t:
        btype = "LD"
    elif "ground" in t:
        btype = "GB"
    elif "pop" in t:
        btype = "PU"
    elif "fly" in t or "home run" in t:
        btype = "FB"
    else:
        btype = None

    if "left field" in t or "left-field" in t:
        direction = "left"
    elif "center field" in t or "centerfield" in t or "center-field" in t:
        direction = "center"
    elif "right field" in t or "right-field" in t:
        direction = "right"
    else:
        direction = None

    return btype, direction


# ---------------------------------------------------------------------------
# Plays aggregation
# ---------------------------------------------------------------------------

def aggregate_plays(plays_data, players, team_id):
    if not plays_data:
        return

    # Build player lookup for our team only
    team_players_map = plays_data.get("team_players", {})
    my_players_list = team_players_map.get(team_id)
    if not my_players_list:
        # Fallback: use the team with the most players
        candidates = {k: v for k, v in team_players_map.items()
                      if isinstance(v, list)}
        if not candidates:
            return
        my_players_list = max(candidates.values(), key=len)

    player_lookup = {}
    my_ids = set()
    for p in my_players_list:
        pid = p.get("id", "")
        if not pid:
            continue
        first = p.get("first_name", "")
        last = p.get("last_name", "")
        number = p.get("number", "")
        display = (f"#{number} {first} {last}".strip()
                   if number else f"{first} {last}".strip())
        player_lookup[pid] = display
        my_ids.add(pid)

    for play in plays_data.get("plays", []):
        final_details = play.get("final_details", [])
        name_tmpl = play.get("name_template", {}).get("template", "")
        at_plate  = play.get("at_plate_details", [])

        batter_id = _extract_batter_id(final_details)
        if not batter_id or batter_id not in my_ids:
            continue

        outcome = _classify_outcome(name_tmpl)
        # Also catch generic outs via did_outs_change when name wasn't matched
        if outcome is None and play.get("did_outs_change"):
            outcome = "OUT_BIP"
        if outcome is None:
            continue

        name = player_lookup[batter_id]
        if name not in players:
            players[name] = init_player(name)
        p = players[name]

        p["PA_p"] += 1

        ps = _parse_pitches(at_plate, outcome)
        p["pitches_seen"] += ps["total"]
        p["strikes_seen"] += ps["strikes"]
        p["swings"]       += ps["swings"]
        p["whiffs"]       += ps["whiffs"]
        if ps["fp_tracked"]:
            p["FP_total"]  += 1
            p["FP_strike"] += ps["fp_strike"]

        if ps["one_pitch"]:
            p["one_pitch_pa"] += 1
        if ps["reached_two_strikes"]:
            p["two_strike_pa"] += 1
            if outcome == "K":
                p["two_strike_k"] += 1

        if outcome == "K":
            if ps["k_looking"]:
                p["K_look"] += 1
            else:
                p["K_swing"] += 1

        # Batted ball classification
        if outcome in ("1B", "2B", "3B", "HR", "OUT_BIP"):
            p["BIP"] += 1
            fd_tmpl = final_details[0].get("template", "") if final_details else ""
            btype, direction = _classify_batted_ball(fd_tmpl)
            if btype == "GB":   p["GB"] += 1
            elif btype == "FB": p["FB"] += 1
            elif btype == "LD": p["LD"] += 1
            elif btype == "PU": p["PU"] += 1
            if direction == "left":    p["pull"]       += 1
            elif direction == "center": p["center_dir"] += 1
            elif direction == "right":  p["oppo"]       += 1

        # Spray chart zone — classify by fielder position in final_details template
        if outcome in ("1B","2B","3B","HR","OUT_BIP"):
            ft = fd_tmpl.lower() if fd_tmpl else ""
            if "left field" in ft or "left-field" in ft:
                p["zone_lf"] += 1
            elif "center field" in ft or "centerfield" in ft:
                p["zone_cf"] += 1
            elif "right field" in ft or "right-field" in ft:
                p["zone_rf"] += 1
            elif any(x in ft for x in ("shortstop","short stop","third base","third baseman")):
                p["zone_3bss"] += 1
            elif any(x in ft for x in ("second base","second baseman","first base","first baseman")):
                p["zone_2b1b"] += 1
            elif any(x in ft for x in ("pitcher","pitching","mound")):
                p["zone_p"] += 1
            elif "catcher" in ft:
                p["zone_c"] += 1

        # Hard hit detection — check all templates for "hard" keyword
        all_templates = [d.get("template","") for d in at_plate] + \
                        [d.get("template","") for d in final_details]
        is_hard = any("hard" in tmpl.lower() or "sharp" in tmpl.lower()
                      for tmpl in all_templates)
        if is_hard and outcome in ("1B","2B","3B","HR","OUT_BIP"):
            p["hard_hit"] += 1

        # Quality at bat
        is_qab = (
            outcome == "BB"                                   # walk
            or outcome in ("2B","3B","HR")                    # extra base hit
            or ps["total"] >= 6                               # 6+ pitch PA
            or ps["pitches_at_2s"] >= 3                       # 3+ pitches at 2 strikes
            or "sacrifice" in name_tmpl.lower()               # any sacrifice
            or is_hard                                        # hard hit
        )
        if is_qab:
            p["qab"] += 1

        # Count AVG: track count at the time the PA-ending pitch was thrown
        if ps["final_count"]:
            cs = p["count_stats"].setdefault(ps["final_count"], {"PA": 0, "H": 0})
            cs["PA"] += 1
            if outcome in ("1B", "2B", "3B", "HR"):
                cs["H"] += 1

    # -----------------------------------------------------------------------
    # Pitcher-side: process opponent at-bats, attribute to our pitchers
    # -----------------------------------------------------------------------
    opponent_ids = set()
    for tid, plist in team_players_map.items():
        if tid != team_id:
            for opp_p in plist:
                opponent_ids.add(opp_p.get("id", ""))

    # Inning state
    current_inn_key    = None
    inn_pitcher        = None   # pitcher who started this half-inning
    inn_pitches        = 0
    inn_outs           = 0
    inn_anyone_reached = False
    inn_leadoff_done   = False
    inn_leadoff_is_out = False
    last_known_pitcher = {}     # {half_str: pitcher_name}

    for play in sorted(plays_data.get("plays", []), key=lambda x: x.get("order", 0)):
        fd        = play.get("final_details", [])
        batter_id = _extract_batter_id(fd)
        if not batter_id or batter_id not in opponent_ids:
            continue  # only process opponent at-bats

        outcome_tmpl = play.get("name_template", {}).get("template", "")
        if "at bat" in outcome_tmpl.lower():
            continue  # batter-announcement play, no result

        inning = play.get("inning", 0)
        half   = play.get("half", "")
        key    = (inning, half)

        # Half-inning boundary — finalize previous inning's stats
        if key != current_inn_key:
            if current_inn_key is not None and inn_pitcher and inn_pitcher in players:
                p = players[inn_pitcher]
                p["pit_inn_started"] += 1
                if inn_leadoff_is_out:
                    p["pit_leadoff_outs"] += 1
                if inn_outs == 3 and not inn_anyone_reached:
                    p["pit_123_inn"] += 1
                if inn_pitches <= 13:
                    p["pit_eff_inn"] += 1
            current_inn_key    = key
            inn_pitcher        = last_known_pitcher.get(half)
            inn_pitches        = 0
            inn_outs           = 0
            inn_anyone_reached = False
            inn_leadoff_done   = False
            inn_leadoff_is_out = False

        # Identify pitcher from K/BB template ("${pitcher_id} pitching")
        pitcher_id = _extract_pitcher_id(fd)
        if pitcher_id and pitcher_id in player_lookup:
            pitcher_name = player_lookup[pitcher_id]
            last_known_pitcher[half] = pitcher_name
            if inn_pitcher is None:
                inn_pitcher = pitcher_name

        current_pitcher = last_known_pitcher.get(half)

        # Parse pitch sequence
        at_plate = play.get("at_plate_details", [])
        outcome  = _classify_outcome(outcome_tmpl)
        if outcome is None and play.get("did_outs_change"):
            outcome = "OUT_BIP"

        # Attribute per-batter stats to identified pitcher
        if current_pitcher and current_pitcher in players:
            p  = players[current_pitcher]
            ps = _parse_pitches(at_plate, outcome or "OUT_BIP")
            p["pit_whiffs"]    += ps["whiffs"]
            p["pit_pitches_p"] += ps["total"]
            p["pit_bf_p"]      += 1
            if ps["total"] <= 3:
                p["pit_quick_bf"] += 1

            # Zone tracking — where opponents hit the ball against this pitcher
            if outcome in ("1B","2B","3B","HR","OUT_BIP"):
                ft = fd[0].get("template","").lower() if fd else ""
                if "left field" in ft or "left-field" in ft:
                    p["pit_zone_lf"] += 1
                elif "center field" in ft or "centerfield" in ft:
                    p["pit_zone_cf"] += 1
                elif "right field" in ft or "right-field" in ft:
                    p["pit_zone_rf"] += 1
                elif any(x in ft for x in ("shortstop","short stop","third base","third baseman")):
                    p["pit_zone_3bss"] += 1
                elif any(x in ft for x in ("second base","second baseman","first base","first baseman")):
                    p["pit_zone_2b1b"] += 1
                elif any(x in ft for x in ("pitcher","pitching","mound")):
                    p["pit_zone_p"] += 1
                elif "catcher" in ft:
                    p["pit_zone_c"] += 1

        # Update inning running totals
        inn_pitches += len(at_plate)
        did_out = play.get("did_outs_change", False)
        if did_out:
            inn_outs += 1
        else:
            inn_anyone_reached = True   # reached base (hit, walk, HBP, error)

        if not inn_leadoff_done:
            inn_leadoff_done   = True
            inn_leadoff_is_out = did_out  # True = leadoff batter was retired

    # Finalize the last half-inning
    if current_inn_key is not None and inn_pitcher and inn_pitcher in players:
        p = players[inn_pitcher]
        p["pit_inn_started"] += 1
        if inn_leadoff_is_out:
            p["pit_leadoff_outs"] += 1
        if inn_outs == 3 and not inn_anyone_reached:
            p["pit_123_inn"] += 1
        if inn_pitches <= 13:
            p["pit_eff_inn"] += 1


# ---------------------------------------------------------------------------
# Stat calculations
# ---------------------------------------------------------------------------

def calc_batting(p):
    ab, h, bb, hbp, sf = p["AB"], p["H"], p["BB"], p["HBP"], p["SF"]
    avg = round(h / ab, 3) if ab > 0 else 0.0
    obp_d = ab + bb + hbp + sf
    obp = round((h + bb + hbp) / obp_d, 3) if obp_d > 0 else 0.0
    slg = round(p["TB"] / ab, 3) if ab > 0 else 0.0
    ops = round(obp + slg, 3)
    singles = max(0, h - p["2B"] - p["3B"] - p["HR"])
    return avg, obp, slg, ops, singles


def calc_batting_plays(p):
    """Rate stats derived from plays data. Returns a dict of formatted strings."""
    pa     = p["PA_p"]
    pitch  = p["pitches_seen"]
    k      = p["K_look"] + p["K_swing"]
    bb     = p["BB"]
    ab, h, hr, sf = p["AB"], p["H"], p["HR"], p["SF"]

    def pct(num, den): return f"{num/den:.1%}" if den else "—"
    def rat(num, den, dec=1): return f"{num/den:.{dec}f}" if den else "—"

    # BABIP = (H − HR) / (AB − K − HR + SF)  [K from box score SO]
    babip_d = ab - p["SO"] - hr + sf
    babip = f"{(h - hr)/babip_d:.3f}" if babip_d > 0 else "—"

    bip  = p["BIP"]
    sw   = p["swings"]
    dirs = p["pull"] + p["center_dir"] + p["oppo"]

    two_k_pa = p["two_strike_pa"]
    two_k    = p["two_strike_k"]

    return {
        "PA":       pa,
        "P/PA":     rat(pitch, pa, 2),
        "QAB%":     pct(p["qab"], pa),
        "HH%":      pct(p["hard_hit"], p["BIP"]) if p["BIP"] > 0 else "—",
        "K%":       pct(k, pa),
        "BB%":      pct(bb, pa),
        "KL":       p["K_look"],
        "KS":       p["K_swing"],
        "2KR":      pct(two_k, two_k_pa),
        "Cont%":    pct(sw - p["whiffs"], sw),
        "GB%":      pct(p["GB"], bip),
        "FB%":      pct(p["FB"], bip),
        "LD%":      pct(p["LD"], bip),
        "BABIP":    babip,
        "Left%":    pct(p["pull"], dirs),
        "Center%":  pct(p["center_dir"], dirs),
        "Right%":   pct(p["oppo"], dirs),
        "FPS%":     pct(p["FP_strike"], p["FP_total"]),
        "Strk%":    pct(p["strikes_seen"], pitch),
    }


def _ba_fmt(val):
    """Format avg / BAA without leading zero: .338 not 0.338"""
    s = f"{val:.3f}"
    return s[1:] if s.startswith("0.") else s


def calc_pitching(p):
    """Return a dict of formatted pitching stats."""
    ip_outs = p["IP_OUTS"]
    innings = ip_outs / 3
    pitches = p["Pitches"]
    bf      = p["BF"]

    def _f(num, den, fmt): return f"{num/den:{fmt}}" if den else "—"

    ip    = f"{ip_outs // 3}.{ip_outs % 3}"
    era   = f"{(p['ER'] * 7) / innings:.2f}"  if innings > 0 else "—"
    whip  = f"{(p['BB_allowed'] + p['H_allowed']) / innings:.2f}" if innings > 0 else "—"
    k_bb  = _f(p["SO_pitching"], p["BB_allowed"], ".2f")
    p_out = _f(pitches, ip_outs, ".2f")
    p_ip  = _f(pitches, innings, ".2f")
    p_bf  = _f(pitches, bf, ".2f")
    strk  = f"{p['TS_p'] / pitches:.1%}" if pitches > 0 else "—"

    # BAA = H_allowed / (BF − BB − HBP_p)
    ab_ag = bf - p["BB_allowed"] - p["HBP_p"]
    baa   = _ba_fmt(p["H_allowed"] / ab_ag) if ab_ag > 0 else "—"

    # Pitcher-side plays stats
    pit_pitches = p.get("pit_pitches_p", 0)
    pit_bf_p    = p.get("pit_bf_p", 0)
    whiff_pct   = f"{p.get('pit_whiffs',0) / pit_pitches:.1%}" if pit_pitches > 0 else "—"
    quick_pct   = f"{p.get('pit_quick_bf',0) / pit_bf_p:.1%}" if pit_bf_p > 0 else "—"

    return {
        "IP": ip, "ERA": era, "WHIP": whip, "K/BB": k_bb, "BAA": baa,
        "P/Out": p_out, "P/IP": p_ip, "P/BF": p_bf, "Strk%": strk,
        "Whiff%":  whiff_pct,
        "Quick%":  quick_pct,
        "LO":      p.get("pit_leadoff_outs", 0),
        "1-2-3":   p.get("pit_123_inn", 0),
        "Eff Inn": p.get("pit_eff_inn",  0),
    }


# ---------------------------------------------------------------------------
# Totals helper
# ---------------------------------------------------------------------------

def build_totals_player(players):
    """Sum every numeric accumulator across all players into one synthetic record."""
    totals = init_player("TEAM TOTALS")
    int_keys = {k for k, v in totals.items() if isinstance(v, int)}
    for p in players.values():
        for k in int_keys:
            totals[k] += p.get(k, 0)
        # Merge count_stats dicts
        for count, cs in p.get("count_stats", {}).items():
            t = totals["count_stats"].setdefault(count, {"PA": 0, "H": 0})
            t["PA"] += cs["PA"]
            t["H"]  += cs["H"]
    # TB needs to be recalculated from totals (singles double-count otherwise)
    singles = max(0, totals["H"] - totals["2B"] - totals["3B"] - totals["HR"])
    totals["TB"] = singles + totals["2B"]*2 + totals["3B"]*3 + totals["HR"]*4
    return totals


# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------

# Key counts to show in the count-AVG section (most strategically useful)
COUNT_COLUMNS = ["0-0", "0-1", "0-2", "1-0", "1-1", "1-2",
                 "2-0", "2-1", "2-2", "3-0", "3-1", "3-2"]


def write_csv(players, team_name, output_file, has_plays):
    batting_base = ["Name", "G", "AB", "R", "H", "1B", "2B", "3B", "HR",
                    "RBI", "BB", "HBP", "SO", "SB", "CS", "SF", "TB",
                    "AVG", "OBP", "SLG", "OPS"]
    plays_cols   = ["PA", "P/PA", "K%", "BB%", "KL", "KS", "2KR",
                    "Cont%", "GB%", "FB%", "LD%", "BABIP",
                    "Left%", "Center%", "Right%", "FPS%", "Strk%"]
    batting_fields = batting_base + (plays_cols if has_plays else [])

    pitching_fields = ["Name", "G", "IP", "BF", "ER", "H", "BB", "SO",
                       "Pitches", "ERA", "WHIP", "K/BB", "BAA",
                       "P/Out", "P/IP", "P/BF", "Strk%",
                       "Whiff%", "Quick%", "LO", "1-2-3", "Eff Inn"]

    count_fields = (["Name"] + [f"AVG {c}" for c in COUNT_COLUMNS]
                    if has_plays else [])

    batting_rows  = []
    pitching_rows = []
    count_rows    = []

    def batting_row(name, p):
        avg, obp, slg, ops, singles = calc_batting(p)
        row = {
            "Name": name, "G": p["G"], "AB": p["AB"], "R": p["R"],
            "H": p["H"], "1B": singles, "2B": p["2B"], "3B": p["3B"],
            "HR": p["HR"], "RBI": p["RBI"], "BB": p["BB"], "HBP": p["HBP"],
            "SO": p["SO"], "SB": p["SB"], "CS": p["CS"], "SF": p["SF"],
            "TB": p["TB"],
            "AVG": f"{avg:.3f}", "OBP": f"{obp:.3f}",
            "SLG": f"{slg:.3f}", "OPS": f"{ops:.3f}",
        }
        if has_plays:
            row.update(calc_batting_plays(p))
        return row

    def pitching_row(name, p):
        c = calc_pitching(p)
        return {
            "Name": name, "G": p["GS_P"], "IP": c["IP"],
            "BF": p["BF"], "ER": p["ER"],
            "H": p["H_allowed"], "BB": p["BB_allowed"],
            "SO": p["SO_pitching"], "Pitches": p["Pitches"],
            "ERA": c["ERA"], "WHIP": c["WHIP"], "K/BB": c["K/BB"], "BAA": c["BAA"],
            "P/Out": c["P/Out"], "P/IP": c["P/IP"], "P/BF": c["P/BF"], "Strk%": c["Strk%"],
            "Whiff%": c["Whiff%"], "Quick%": c["Quick%"],
            "LO": c["LO"], "1-2-3": c["1-2-3"], "Eff Inn": c["Eff Inn"],
        }

    def count_row(name, p):
        crow = {"Name": name}
        for c in COUNT_COLUMNS:
            cs = p["count_stats"].get(c, {})
            pa_c = cs.get("PA", 0)
            h_c  = cs.get("H", 0)
            crow[f"AVG {c}"] = f"{h_c/pa_c:.3f}" if pa_c > 0 else "-"
        return crow

    for name, p in sorted(players.items()):
        batting_rows.append(batting_row(name, p))

        if p["GS_P"] > 0:
            pitching_rows.append(pitching_row(name, p))

        if has_plays and p["count_stats"]:
            count_rows.append(count_row(name, p))

    # Team totals rows
    totals = build_totals_player(players)
    batting_rows.append(batting_row("TEAM TOTALS", totals))
    if pitching_rows:
        pitching_rows.append(pitching_row("TEAM TOTALS", totals))
    if has_plays and count_rows:
        count_rows.append(count_row("TEAM TOTALS", totals))

    with open(output_file, "w", newline="", encoding="utf-8-sig") as f:
        f.write(f"BATTING — {team_name}\n")
        w = csv.DictWriter(f, fieldnames=batting_fields)
        w.writeheader()
        w.writerows(batting_rows)

        f.write("\n\nPITCHING\n")
        w2 = csv.DictWriter(f, fieldnames=pitching_fields)
        w2.writeheader()
        w2.writerows(pitching_rows)

        if has_plays and count_rows:
            f.write("\n\nCOUNT AVG\n")
            w3 = csv.DictWriter(f, fieldnames=count_fields)
            w3.writeheader()
            w3.writerows(count_rows)

    print(f"\n✅  Saved → {output_file}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("=" * 55)
    print("  GameChanger Scouting Report Generator")
    print("=" * 55)

    team_input   = input("\nPaste GameChanger team URL or team ID:\n> ").strip()
    team_id      = extract_team_id(team_input)
    gc_token     = input("\nPaste your Gc-Token (from DevTools):\n> ").strip()
    gc_device_id = input("\nPaste your Gc-Device-Id (from DevTools):\n> ").strip()
    fetch_plays  = input("\nFetch plays data for advanced stats? (Y/n):\n> ").strip().lower()
    fetch_plays  = fetch_plays != "n"
    output_file  = input(f"\nOutput CSV filename [default: {team_id}_stats.csv]:\n> ").strip()
    if not output_file:
        output_file = f"{team_id}_stats.csv"

    print(f"\n[1/2] Fetching games for {team_id}...")
    try:
        games = get_games(team_id)
    except Exception as e:
        print(f"❌ Failed: {e}")
        sys.exit(1)

    completed = [g for g in games if g.get("game_status") == "completed"]
    print(f"  {len(games)} total games, {len(completed)} completed")

    if not completed:
        print("❌ No completed games found.")
        sys.exit(1)

    label = "[2/2]" if not fetch_plays else "[2/3]"
    print(f"\n{label} Fetching box scores...")
    players = {}
    ok = skipped = errors = 0

    for i, game in enumerate(completed, 1):
        game_id  = game["id"]
        opponent = game.get("opponent_team", {}).get("name", "Unknown")
        date     = game.get("start_ts", "")[:10]

        try:
            boxscore = get_boxscore(game_id, gc_token, gc_device_id)
            if boxscore:
                aggregate_boxscore(boxscore, players, team_id)
                print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ✓")
                ok += 1
            else:
                print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ⚠ empty")
                skipped += 1
        except requests.HTTPError as e:
            print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ✗ HTTP {e.response.status_code}")
            errors += 1
        except Exception as e:
            print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ✗ {e}")
            errors += 1

        time.sleep(0.25)

    print(f"\n  ✓ {ok}  ⚠ skipped {skipped}  ✗ errors {errors}")
    print(f"  Players found: {len(players)}")

    has_plays = False
    if fetch_plays and players:
        print(f"\n[3/3] Fetching plays data...")
        p_ok = p_skipped = p_errors = 0

        for i, game in enumerate(completed, 1):
            game_id  = game["id"]
            opponent = game.get("opponent_team", {}).get("name", "Unknown")
            date     = game.get("start_ts", "")[:10]

            try:
                plays = get_plays(game_id, gc_token, gc_device_id)
                if plays:
                    aggregate_plays(plays, players, team_id)
                    print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ✓")
                    p_ok += 1
                    has_plays = True
                else:
                    print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ⚠ empty")
                    p_skipped += 1
            except requests.HTTPError as e:
                print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ✗ HTTP {e.response.status_code}")
                p_errors += 1
            except Exception as e:
                print(f"  [{i}/{len(completed)}] {date} vs {opponent[:28]:<28} ✗ {e}")
                p_errors += 1

            time.sleep(0.25)

        print(f"\n  ✓ {p_ok}  ⚠ skipped {p_skipped}  ✗ errors {p_errors}")

    if not players:
        print("\n❌ No player data found.")
        sys.exit(1)

    team_name = games[0].get("team", {}).get("name", team_id) if games else team_id
    write_csv(players, team_name, output_file, has_plays)
    print("\nDone! Open the CSV in Excel.")
    input("\nPress Enter to close...")


if __name__ == "__main__":
    main()
