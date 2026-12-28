"""Treat several EA clubs as one team.

The first ID in CLUB_ID is the primary; matches from the other clubs are re-keyed to
it, so the history and analysis code only ever sees one club.
"""
import os

MILLENNIAL_UTD = "2739836"


def club_ids(primary):
    """primary: CLUB_ID (may be comma-separated). EXTRA_CLUB_IDS adds more."""
    raw = f"{primary},{os.getenv('EXTRA_CLUB_IDS', MILLENNIAL_UTD)}"
    return list(dict.fromkeys(i.strip() for i in raw.split(",") if i.strip()))


def as_primary(match, club_id, primary):
    """Return the match with club_id's entries moved under the primary ID."""
    if club_id == primary or primary in match.get("clubs", {}):
        return match
    out = dict(match)
    for field in ("clubs", "players"):
        out[field] = {(primary if k == club_id else k): v
                      for k, v in match.get(field, {}).items()}
    return out


def _n(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


SUMS = ("gamesPlayed", "goals", "assists", "cleanSheetsDef", "cleanSheetsGK",
        "passesMade", "tacklesMade", "manOfTheMatch", "redCards")


def _average(rows, key, weight):
    total = sum(weight(r) for r in rows)
    if not total:
        return None
    return sum(_n(r.get(key)) * weight(r) for r in rows) / total


def _attempts(made, rate):
    """Weight a success rate by estimated attempts (EA gives made + rate only)."""
    return lambda r: _n(r.get(made)) * 100 / _n(r.get(rate)) if _n(r.get(rate)) else 0


def merge_members(responses):
    """Combine members/stats responses: one row per gamertag."""
    by_name = {}
    for res in responses:
        for m in (res or {}).get("members", []):
            by_name.setdefault(m.get("name", "").lower(), []).append(m)
    merged = []
    for rows in by_name.values():
        rows.sort(key=lambda r: -_n(r.get("gamesPlayed")))
        out = dict(rows[0])  # profile fields come from the club with most games
        if len(rows) > 1:
            for k in SUMS:
                out[k] = str(int(sum(_n(r.get(k)) for r in rows)))
            games = lambda r: _n(r.get("gamesPlayed"))
            for key, weight, digits in (
                    ("ratingAve", games, 1), ("winRate", games, 0),
                    ("shotSuccessRate", games, 0),
                    ("passSuccessRate", _attempts("passesMade", "passSuccessRate"), 0),
                    ("tackleSuccessRate", _attempts("tacklesMade", "tackleSuccessRate"), 0)):
                v = _average(rows, key, weight)
                if v is not None:
                    out[key] = f"{v:.{digits}f}"
            # per-match goal lists and club-specific history can't be combined
            for k in [k for k in out if k.startswith("prevGoals")]:
                del out[k]
        merged.append(out)
    return {"members": merged}
