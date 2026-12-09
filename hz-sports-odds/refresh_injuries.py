"""Fetch public league injury reports, preserving source timestamps and failures.

No credentials, paid API or betting data are used. Run from the repository root.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.request import Request, urlopen

LEAGUES = (
    "soccer/eng.1", "soccer/esp.1", "soccer/ger.1", "soccer/ita.1",
    "soccer/fra.1", "soccer/uefa.champions", "basketball/nba",
    "basketball/mens-college-basketball", "basketball/nbl", "basketball/tpbl",
    "baseball/mlb", "baseball/npb", "baseball/kbo", "baseball/cpbl", "baseball/milb",
    "hockey/nhl", "hockey/ahl", "football/nfl", "football/college-football",
    "football/ufl", "football/cfl",
)
BASE = "https://site.api.espn.com/apis/site/v2/sports/"
OUT = Path(__file__).resolve().parents[1] / "hz-sports" / "injury-cache.json"
MAX_BYTES = 5_000_000
NFL_MAX_BYTES = 20_000_000


def now():
    return datetime.now(timezone.utc).isoformat()


def valid_report(data):
    # A successful transport does not make a multi-year-old season current.
    season = data.get('season') if isinstance(data, dict) else None
    year = season.get('year') if isinstance(season, dict) else None
    if isinstance(year, int) and year < datetime.now(timezone.utc).year - 1:
        raise ValueError('Outdated injury season')
    top = data if isinstance(data, list) else data.get("injuries") if isinstance(data, dict) else None
    if not isinstance(top, list):
        raise ValueError("Missing injuries array")
    if not top:
        return
    def recognized(row, depth=0):
        if not isinstance(row, dict) or depth > 3:
            return False
        nested = row.get("injuries")
        if isinstance(nested, list):
            return all(recognized(x, depth + 1) for x in nested)
        athlete = row.get("athlete") or row.get("player") or row
        return isinstance(athlete, dict) and bool(athlete.get("displayName") or athlete.get("fullName") or athlete.get("name")) and bool(row.get("status") or row.get("details") or row.get("type") or row.get("shortComment"))
    if not all(recognized(row) for row in top):
        raise ValueError("Unrecognized injury records")


def compact_nfl_report(data):
    """Keep only the source fields consumed by the injury view."""
    def team(value):
        if not isinstance(value, dict):
            return value
        return {k: value[k] for k in (
            "id", "uid", "slug", "abbreviation", "displayName", "name",
            "shortDisplayName", "location", "nickname", "logo", "logos",
            "logoUrl", "sport", "league"
        ) if k in value}

    def athlete(value):
        if not isinstance(value, dict):
            return value
        result = {k: value[k] for k in ("id", "displayName", "fullName", "name") if k in value}
        if "team" in value:
            result["team"] = team(value["team"])
        return result

    def row(value):
        result = {k: value[k] for k in (
            "id", "displayName", "name", "fullName", "logo", "logos", "logoUrl",
            "status", "type", "details", "shortComment", "longComment",
            "description", "date", "updated", "returnDate"
        ) if k in value}
        if "team" in value:
            result["team"] = team(value["team"])
        for key in ("athlete", "player"):
            if key in value:
                result[key] = athlete(value[key])
        if isinstance(value.get("injuries"), list):
            result["injuries"] = [row(x) for x in value["injuries"]]
        return result

    if isinstance(data, list):
        return [row(x) for x in data]
    result = {k: data[k] for k in ("timestamp", "status", "season") if k in data}
    result["injuries"] = [row(x) for x in data["injuries"]]
    return result


def fetch(league):
    url = BASE + league + "/injuries"
    try:
        req = Request(url, headers={"Accept": "application/json", "User-Agent": "HzSportsInjuryRefresh/1.0"})
        cap = NFL_MAX_BYTES if league == "football/nfl" else MAX_BYTES
        with urlopen(req, timeout=25 if league == "football/nfl" else 15) as response:
            if response.status != 200:
                raise ValueError("Unexpected HTTP status")
            body = response.read(cap + 1)
        if len(body) > cap:
            raise ValueError("Response too large")
        data = json.loads(body)
        valid_report(data)
        if league == "football/nfl":
            data = compact_nfl_report(data)
            valid_report(data)
        return league, {"state": "ok", "captured_at": now(), "source_url": url, "data": data}
    except Exception as exc:
        return league, {"state": "unavailable", "source_url": url, "error": type(exc).__name__}


def main():
    try:
        prev = json.loads(OUT.read_text(encoding="utf-8")).get("leagues", {})
    except (OSError, ValueError, AttributeError):
        prev = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(pool.map(fetch, LEAGUES))
    for league, entry in results.items():
        old = prev.get(league, {})
        if entry["state"] == "unavailable" and isinstance(old, dict) and old.get("data") is not None and old.get("captured_at"):
            # Never resurrect a report rejected by current validation.
            try:
                valid_report(old["data"])
            except (ValueError, TypeError, AttributeError):
                pass
            else:
                entry.update(state="stale", data=old["data"], captured_at=old["captured_at"])
        print(league, entry["state"], entry.get("captured_at", "-"), entry.get("error", ""))
    output = {"schema_version": 1, "checked_at": now(), "leagues": results}
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(output, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(OUT)


if __name__ == "__main__":
    main()
