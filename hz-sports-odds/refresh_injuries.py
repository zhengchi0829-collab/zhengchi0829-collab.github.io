"""Fetch public league injury reports, preserving source timestamps and failures.

No credentials, paid API or betting data are used. Run from the repository root.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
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
TPBL_REPORTS = "https://api.tpbl.basketball/api/injury-reports"
TPBL_SOURCE = "https://tpbl.basketball/injuries"
TPBL_ZONE = timezone(timedelta(hours=8))
TPBL_STATUSES = {"OUT": "Out", "Q": "Questionable", "QUESTIONABLE": "Questionable", "P": "Probable", "PROBABLE": "Probable", "GTD": "Game Time Decision"}


class NoCurrentTPBLReport(ValueError):
    """The official list is readable, but no published period covers today."""


def now():
    return datetime.now(timezone.utc).isoformat()


def tpbl_period(report, day):
    """Only the official season's explicitly published, current week applies."""
    try:
        start = date.fromisoformat(report["starts_on"])
        end = date.fromisoformat(report["ends_on"])
        return (type(report["id"]) is int and report["id"] > 0
                and report["season"]["status"] == "IN_PROGRESS"
                and start.isoformat() == report["starts_on"] and end.isoformat() == report["ends_on"]
                and start <= day <= end and (end - start).days <= 7)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def tpbl_select(payload, day):
    reports = payload.get("result")
    if not isinstance(reports, list):
        raise ValueError("Missing TPBL report list")
    matching = [r for r in reports if tpbl_period(r, day)]
    if not matching:
        raise NoCurrentTPBLReport("No published current TPBL report")
    if len(matching) != 1:
        raise ValueError("Ambiguous current TPBL reports")
    return matching[0]


def tpbl_normalize(payload, period, day):
    report = payload.get("result")
    if not tpbl_period(report, day) or any(report[k] != period[k] for k in ("id", "starts_on", "ends_on", "season_id")):
        raise ValueError("TPBL report period mismatch")
    teams = report.get("teams")
    if not isinstance(teams, list) or len(teams) != 7:
        raise ValueError("Incomplete TPBL team coverage")
    groups, ids = [], set()
    for team in teams:
        team_id, name, entries = team.get("id"), team.get("name"), team.get("injuries")
        if type(team_id) is not int or team_id in ids or not isinstance(name, str) or not name.strip() or not isinstance(entries, list):
            raise ValueError("Invalid TPBL team")
        ids.add(team_id)
        group = {"team": {"id": "tpbl-" + str(team_id), "displayName": name}, "injuries": []}
        logo = (team.get("meta") or {}).get("logo")
        if isinstance(logo, str) and logo.startswith("https://assets.tpbl.basketball/"):
            group["team"]["logo"] = logo
        for injury in entries:
            player = injury.get("player") or {}
            status = TPBL_STATUSES.get(str(injury.get("status", "")).upper())
            player_name = player.get("name")
            reasons = [injury.get("reason_category_label"), injury.get("reason_note")]
            if not status or not isinstance(player_name, str) or not player_name.strip() or type(injury.get("id")) is not int or type(player.get("id")) is not int:
                raise ValueError("Unrecognized TPBL injury record")
            group["injuries"].append({"id": str(injury["id"]), "athlete": {"id": str(player["id"]), "displayName": player_name}, "status": status, "shortComment": "｜".join(x for x in reasons if isinstance(x, str) and x.strip())})
        groups.append(group)
    result = {"provider": "tpbl", "report_name": report.get("name", ""), "valid_from": report["starts_on"], "valid_through": report["ends_on"], "injuries": groups}
    valid_report(result)
    return result


def tpbl_json(url):
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "HzSportsInjuryRefresh/1.0"})
    with urlopen(req, timeout=15) as response:
        if response.status != 200:
            raise ValueError("Unexpected TPBL HTTP status")
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("TPBL response too large")
    return json.loads(body)


def fetch_tpbl():
    day = datetime.now(TPBL_ZONE).date()
    # No historical report is downloaded or exposed as today's injury list.
    period = tpbl_select(tpbl_json(TPBL_REPORTS), day)
    return tpbl_normalize(tpbl_json(TPBL_REPORTS + "/" + str(period["id"])), period, day)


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
    url = TPBL_SOURCE if league == "basketball/tpbl" else BASE + league + "/injuries"
    try:
        if league == "basketball/tpbl":
            return league, {"state": "ok", "captured_at": now(), "source_url": url, "data": fetch_tpbl()}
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
                if league == "basketball/tpbl":
                    prior = old["data"]
                    day = datetime.now(TPBL_ZONE).date().isoformat()
                    if entry.get("error") == "NoCurrentTPBLReport" or prior.get("provider") != "tpbl" or not prior.get("valid_from", "9999") <= day <= prior.get("valid_through", ""):
                        raise ValueError("Expired TPBL week")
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
