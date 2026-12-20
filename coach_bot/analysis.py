"""Turn raw EA match + member data into compact stats for coaching."""
from collections import defaultdict


import datetime
import json
import os
from zoneinfo import ZoneInfo

_TZ = ZoneInfo(os.getenv("COACH_TZ", "Asia/Kolkata"))


def played_at(ts):
    """'Sat 19 Dec 22:36' in the club's timezone."""
    try:
        return datetime.datetime.fromtimestamp(int(ts), _TZ).strftime("%a %d %b %H:%M")
    except (TypeError, ValueError, OSError):
        return None

# EA's match data only gives a broad position (goalkeeper/defender/midfielder/forward).
# If another field in the match data separates e.g. CAM from winger, set ROLE_FIELD to its
# name and ROLE_LABELS to a JSON map of value -> label, e.g.
#   ROLE_FIELD=archetypeid  ROLE_LABELS={"12":"CAM","15":"Winger"}
# Use /coachdata (owner only) to see which fields and values exist. Unmapped values fall
# back to the broad position, so nothing breaks if the map is incomplete.
ROLE_FIELD = os.getenv("ROLE_FIELD", "").strip()
try:
    ROLE_LABELS = {str(k): v for k, v in json.loads(os.getenv("ROLE_LABELS", "{}") or "{}").items()}
except ValueError:
    ROLE_LABELS = {}


def role_of(p):
    """Role a player actually played in one match."""
    if ROLE_FIELD and str(p.get(ROLE_FIELD)) in ROLE_LABELS:
        return ROLE_LABELS[str(p.get(ROLE_FIELD))]
    return p.get("pos") or "?"


def _i(v, d=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d


def _f(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


# Decoded from EA's unlabeled match_event_aggregate_* fields by comparing with the
# in-game stats screen (8 player-matches, 8/8 exact): code 174 = dribbles COMPLETED.
CODE_DRIBBLES_COMPLETED = "174"


def event_count(p, code):
    total = 0
    for i in range(4):
        for kv in (p.get(f"match_event_aggregate_{i}") or "").split(","):
            if kv.startswith(code + ":"):
                total += _i(kv.split(":")[1])
    return total


OUR_KEYS = ("playername", "pos", "archetypeid", "rating", "goals", "assists", "shots",
            "passesmade", "passattempts", "tacklesmade", "tackleattempts", "saves", "mom",
            "goalsconceded", "redcards", "match_event_aggregate_0", "match_event_aggregate_1",
            "match_event_aggregate_2", "match_event_aggregate_3")
OPP_KEYS = ("shots", "goals", "passesmade", "passattempts", "tackleattempts", "pos")


def match_key(m):
    return str(m.get("matchId") or f"t{m.get('timestamp')}")


def compact_match(m, club_id):
    """Keep only what summarise() reads, so months of matches stay small."""
    club_id = str(club_id)
    ours = m.get("clubs", {}).get(club_id, {})
    out = {"matchId": match_key(m), "timestamp": m.get("timestamp"),
           "clubs": {club_id: {"goals": ours.get("goals"), "goalsAgainst": ours.get("goalsAgainst")}},
           "players": {}}
    for cid, plist in m.get("players", {}).items():
        keys = OUR_KEYS if cid == club_id else OPP_KEYS
        out["players"][cid] = {pid: {k: p[k] for k in keys if k in p} for pid, p in plist.items()}
    return out


def summarise(club_id, matches, members, last_n=15):
    club_id = str(club_id)
    matches = matches[:last_n]
    team = dict(played=0, w=0, d=0, l=0, gf=0, ga=0, clean=0)
    players = defaultdict(lambda: defaultdict(float))
    by_role = defaultdict(lambda: defaultdict(float))   # (name, role) -> totals
    match_log = []
    gk_games = {True: dict(g=0, w=0, d=0, l=0, ga=0, shots_against=0),
                False: dict(g=0, w=0, d=0, l=0, ga=0, shots_against=0)}
    by_humans = defaultdict(lambda: dict(g=0, w=0, d=0, l=0, gf=0, ga=0))
    by_matchup = defaultdict(lambda: dict(g=0, w=0, d=0, l=0, gf=0, ga=0))   # "3v4" = us v them
    by_edge = defaultdict(lambda: dict(g=0, w=0, d=0, l=0, gf=0, ga=0))      # outnumbered/even/outnumbering
    pos_games = defaultdict(lambda: defaultdict(int))
    opp = dict(shots=0, goals=0, pass_made=0, pass_att=0, tackle_att=0)
    ours = dict(shots=0, pass_att=0)

    for m in matches:
        c = m.get("clubs", {}).get(club_id)
        if not c:
            continue
        gf, ga = _i(c.get("goals")), _i(c.get("goalsAgainst"))
        team["played"] += 1
        team["gf"] += gf
        team["ga"] += ga
        team["clean"] += ga == 0
        team["w"] += gf > ga
        team["d"] += gf == ga
        team["l"] += gf < ga
        opp_shots_this = 0
        opp_n = 0
        opp_pos = defaultdict(int)
        for oid, plist in m.get("players", {}).items():
            if oid == club_id:
                continue
            opp_n += len(plist)
            for p in plist.values():
                opp_pos[p.get("pos") or "?"] += 1
                opp_shots_this += _f(p.get("shots"))
                opp["shots"] += _f(p.get("shots"))
                opp["goals"] += _f(p.get("goals"))
                opp["pass_made"] += _f(p.get("passesmade"))
                opp["pass_att"] += _f(p.get("passattempts"))
                opp["tackle_att"] += _f(p.get("tackleattempts"))
        mine = list(m.get("players", {}).get(club_id, {}).values())
        res = "W" if gf > ga else "D" if gf == ga else "L"
        has_gk = any(p.get("pos") == "goalkeeper" for p in mine)
        gb = gk_games[has_gk]
        gb["g"] += 1
        gb[res.lower()] += 1
        gb["ga"] += ga
        gb["shots_against"] += opp_shots_this
        hb = by_humans[len(mine)]
        hb["g"] += 1
        hb[res.lower()] += 1
        hb["gf"] += gf
        hb["ga"] += ga
        edge = ("outnumbered" if len(mine) < opp_n else
                "outnumbering" if len(mine) > opp_n else "even")
        for bucket, key in ((by_matchup, f"{len(mine)}v{opp_n}"), (by_edge, edge)):
            bucket[key]["g"] += 1
            bucket[key][res.lower()] += 1
            bucket[key]["gf"] += gf
            bucket[key]["ga"] += ga
        match_log.append({
            "played_at": played_at(m.get("timestamp")),
            "result": f"{res} {gf}-{ga}",
            "humans": len(mine),
            "opponent_humans": opp_n,
            "human_edge": edge,
            "opponent_human_positions": dict(opp_pos),
            "shots_against": int(opp_shots_this),
            "lineup": [{"name": p.get("playername", "?"), "role": role_of(p),
                        "rating": _f(p.get("rating")), "g": _i(p.get("goals")),
                        "a": _i(p.get("assists"))} for p in mine],
        })
        for p in mine:
            r = by_role[(p.get("playername", "?"), role_of(p))]
            r["games"] += 1
            r["dribbles_done"] += event_count(p, CODE_DRIBBLES_COMPLETED)
            r["rating_sum"] += _f(p.get("rating"))
            for k in ("goals", "assists", "shots", "passesmade", "passattempts",
                      "tacklesmade", "tackleattempts", "saves", "mom",
                      "goalsconceded"):
                r[k] += _f(p.get(k))
            players[p.get("playername", "?")]["dribbles_done"] += event_count(
                p, CODE_DRIBBLES_COMPLETED)
            ours["shots"] += _f(p.get("shots"))
            ours["pass_att"] += _f(p.get("passattempts"))
            n = p.get("playername", "?")
            s = players[n]
            s["games"] += 1
            for k in ("goals", "assists", "shots", "passesmade", "passattempts",
                      "tacklesmade", "tackleattempts", "saves", "mom",
                      "goalsconceded", "redcards"):
                s[k] += _f(p.get(k))
            s["rating_sum"] += _f(p.get("rating"))
            pos_games[n][p.get("pos", "?")] += 1

    def build_row(s, g):
        row = {
            "games": int(g),
            "goals": int(s["goals"]),
            "assists": int(s["assists"]),
            "shots": int(s["shots"]),
            "shot_conv_pct": round(100 * s["goals"] / s["shots"]) if s["shots"] else None,
            "pass_pct": round(100 * s["passesmade"] / s["passattempts"]) if s["passattempts"] else None,
            "tackle_pct": round(100 * s["tacklesmade"] / s["tackleattempts"]) if s["tackleattempts"] else None,
            "tackles_per_game": round(s["tacklesmade"] / g, 1),
            "dribbles_completed_per_game": round(s["dribbles_done"] / g, 1),
            "saves": int(s["saves"]),
            "mom": int(s["mom"]),
            "avg_rating": round(s["rating_sum"] / g, 2),
        }
        faced = s["saves"] + s["goalsconceded"]
        if s["saves"] or s["goalsconceded"]:  # goalkeeper numbers
            row["saves_per_game"] = round(s["saves"] / g, 1)
            row["goals_conceded_per_game"] = round(s["goalsconceded"] / g, 1)
            row["save_pct"] = round(100 * s["saves"] / faced) if faced else None
        return row

    rows = []
    for n, s in players.items():
        g = s["games"]
        rows.append({"name": n, "main_pos": max(pos_games[n], key=pos_games[n].get),
                     **build_row(s, g)})
    rows.sort(key=lambda r: -r["games"])

    # the same stats split by the role each player actually played (a player who
    # played CAM, wing and GK gets one row per role, so numbers are never blended)
    roles_rows = [{"name": n, "role": role, **build_row(s, s["games"])}
                  for (n, role), s in by_role.items()]
    roles_rows.sort(key=lambda r: (r["name"], -r["games"]))

    pos_count = {}
    for r in rows:
        pos_count[r["main_pos"]] = pos_count.get(r["main_pos"], 0) + 1

    need = {"goalkeeper": 1, "defender": 3, "midfielder": 3, "forward": 2}
    recruitment_needs = {
        k: max(0, v - pos_count.get(k, 0)) for k, v in need.items()
        if pos_count.get(k, 0) < v
    }
    g = team["played"] or 1
    opponent_context = {
        "our_shots_per_game": round(ours["shots"] / g, 1),
        "shots_conceded_per_game": round(opp["shots"] / g, 1),
        "opp_shot_conversion_pct": round(100 * opp["goals"] / opp["shots"]) if opp["shots"] else None,
        "our_pass_attempts_per_game": round(ours["pass_att"] / g),
        "opp_pass_attempts_per_game": round(opp["pass_att"] / g),
        "opp_pass_pct": round(100 * opp["pass_made"] / opp["pass_att"]) if opp["pass_att"] else None,
        "opp_tackle_attempts_per_game": round(opp["tackle_att"] / g),
    }
    def split(b):
        gg = b["g"] or 1
        out = {k: b[k] for k in b}
        out["goals_against_per_game"] = round(b["ga"] / gg, 2)
        if "shots_against" in b:
            out["shots_against_per_game"] = round(b["shots_against"] / gg, 1)
            out["goals_per_shot_against_pct"] = (
                round(100 * b["ga"] / b["shots_against"]) if b["shots_against"] else None)
        return out

    return {
        "players_by_role": roles_rows,
        "match_log": match_log,
        "human_goalkeeper_split": {
            "games_with_human_gk": split(gk_games[True]),
            "games_with_ai_gk": split(gk_games[False]),
        },
        "results_by_number_of_humans": {str(k): split(v) for k, v in sorted(by_humans.items())},
        "results_by_human_matchup": {k: split(v) for k, v in sorted(by_matchup.items())},
        "results_by_human_edge": {k: split(v) for k, v in by_edge.items()},
        "recruitment_needs": recruitment_needs,
        "opponent_context": opponent_context,
        "team_last_matches": team,
        "goals_for_per_game": round(team["gf"] / team["played"], 2) if team["played"] else None,
        "goals_against_per_game": round(team["ga"] / team["played"], 2) if team["played"] else None,
        "players_in_recent_matches": rows,
        "position_spread": pos_count,
        "alltime_member_stats": members.get("members", []) if isinstance(members, dict) else [],
    }
