"""Scores, schedule, betting lines and box scores from ESPN's public feeds.

The scoreboard lists a day's games; each game's summary adds its opening and closing
lines, referees, box score, and (before tip-off only) the injury report and ESPN's own
prediction. The feeds are unofficial and undocumented, so parsing is defensive: anything
unexpected is skipped and logged rather than guessed at.
"""
import json
import logging
import sys
import time
from datetime import date, datetime, timezone

import requests

from patSite.clock import ET
from patSite.pipeline.odds import parse_american
from patSite.teams import canonical_team

log = logging.getLogger(__name__)

SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
PRESEASON = 1
ATTEMPTS = 4


class FeedError(RuntimeError):
    pass


class NotFound(FeedError):
    """ESPN has no such resource (HTTP 404); retrying won't help."""


def fetch_scoreboard(day, session=None, attempts=ATTEMPTS, backoff=2.0):
    """The scoreboard JSON for one US Eastern date: schedule, scores, and moneylines
    for games that haven't finished."""
    return _get_json(SCOREBOARD_URL, {"dates": day.strftime("%Y%m%d")}, f"scoreboard for {day}",
                     session, attempts, backoff)


def fetch_summary(event_id, session=None, attempts=ATTEMPTS, backoff=2.0):
    """One game's summary JSON. Unlike the scoreboard, it keeps moneylines after the game."""
    return _get_json(SUMMARY_URL, {"event": event_id}, f"summary for game {event_id}",
                     session, attempts, backoff)


def _get_json(url, params, label, session, attempts, backoff):
    """GET JSON, retrying errors, throttling and non-JSON replies with exponential backoff."""
    http = session or requests
    problem = None
    for attempt in range(1, attempts + 1):
        try:
            resp = http.get(url, params=params, timeout=30, headers={"User-Agent": "nbagamblingsite/1.0"})
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    problem = (f"non-JSON reply ({resp.headers.get('Content-Type')}, "
                               f"{len(resp.content)} bytes): {resp.text[:200]!r}")
            elif resp.status_code == 404:
                raise NotFound(f"ESPN {label}: HTTP 404")
            else:
                problem = f"HTTP {resp.status_code}: {resp.text[:200]!r}"
        except requests.RequestException as exc:
            problem = repr(exc)
        log.warning("ESPN %s, attempt %d of %d: %s", label, attempt, attempts, problem)
        if attempt < attempts:
            time.sleep(backoff * 2 ** (attempt - 1))
    raise FeedError(f"ESPN {label} failed after {attempts} attempts: {problem}")


def parse_scoreboard(data):
    games = []
    for event in data.get("events") or []:
        try:
            game = parse_event(event)
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("Skipping unparseable event %s: %r", event.get("id"), exc)
            continue
        if game:
            games.append(game)
    return games


def parse_event(event):
    comp = (event.get("competitions") or [{}])[0]
    sides = {c.get("homeAway"): c for c in comp.get("competitors") or []}
    if "home" not in sides or "away" not in sides:
        return None
    home_name = sides["home"]["team"].get("displayName", "")
    away_name = sides["away"]["team"].get("displayName", "")
    home_team, away_team = canonical_team(home_name), canonical_team(away_name)
    if not home_team or not away_team:
        log.info("Skipping non-NBA matchup %s vs %s", away_name, home_name)
        return None

    season = event.get("season") or {}
    if season.get("type") == PRESEASON:
        return None

    start = _parse_time(event.get("date") or comp["date"])
    status = ((comp.get("status") or event.get("status") or {}).get("type")) or {}
    completed = bool(status.get("completed"))
    home_ml, away_ml = parse_moneylines(comp.get("odds") or [])
    home_wins, home_losses = _record(sides["home"])
    away_wins, away_losses = _record(sides["away"])
    details = {
        "national_tv": any(b.get("market") == "national" for b in comp.get("broadcasts") or []),
        "periods": (comp.get("status") or {}).get("period") if completed else None,
        "venue_city": ((comp.get("venue") or {}).get("address") or {}).get("city"),
        "home_wins": home_wins, "home_losses": home_losses,
        "away_wins": away_wins, "away_losses": away_losses,
        **parse_lines(comp.get("odds") or []),
    }
    return {
        "id": str(event["id"]),
        "season": int(season.get("year") or _season_for(start)),
        "season_type": season.get("type"),
        "start_time": start.replace(tzinfo=None),
        "game_date": start.astimezone(ET).date(),
        "home_team": home_team,
        "away_team": away_team,
        "neutral_site": bool(comp.get("neutralSite")),
        "state": status.get("state") or "pre",
        "completed": completed,
        "home_score": _score(sides["home"]) if completed else None,
        "away_score": _score(sides["away"]) if completed else None,
        "home_ml": home_ml,
        "away_ml": away_ml,
        "details": details,
    }


LINE_FIELDS = ("open_home_ml", "open_away_ml", "close_home_ml", "close_away_ml",
               "open_spread", "close_spread", "open_total", "close_total")


def parse_lines(odds_list):
    """Opening and latest moneyline, home spread and total from the first provider with a
    moneyline. "close" is the latest line, which is the closing line once a game is final.
    Missing values are None."""
    for odds in odds_list:
        moneyline, spread, total = (odds.get(k) or {} for k in ("moneyline", "pointSpread", "total"))
        lines = {
            "open_home_ml": _american(moneyline.get("home"), "open"),
            "open_away_ml": _american(moneyline.get("away"), "open"),
            "close_home_ml": _american(moneyline.get("home"), "close", "current"),
            "close_away_ml": _american(moneyline.get("away"), "close", "current"),
            "open_spread": _line(spread.get("home"), "open"),
            "close_spread": _line(spread.get("home"), "close", "current"),
            "open_total": _line(total.get("over"), "open"),
            "close_total": _line(total.get("over"), "close", "current"),
        }
        if lines["close_home_ml"] is None or lines["close_away_ml"] is None:
            lines["close_home_ml"] = parse_american((odds.get("homeTeamOdds") or {}).get("moneyLine"))
            lines["close_away_ml"] = parse_american((odds.get("awayTeamOdds") or {}).get("moneyLine"))
        if lines["close_home_ml"] is None or lines["close_away_ml"] is None:
            continue
        if lines["open_home_ml"] is None or lines["open_away_ml"] is None:
            lines["open_home_ml"] = lines["open_away_ml"] = None
        if lines["close_spread"] is None:
            lines["close_spread"] = _number(odds.get("spread"))
        if lines["close_total"] is None:
            lines["close_total"] = _number(odds.get("overUnder"))
        return lines
    return dict.fromkeys(LINE_FIELDS)


def parse_summary(summary):
    """What a game summary adds to the scoreboard: lines, referees, box-score lines, and the
    pre-game injury report and ESPN prediction. Team-keyed parts are under "home"/"away".

    The injury report and prediction describe the moment of the request, so they only mean
    something for a game that hasn't started."""
    comp = ((summary.get("header") or {}).get("competitions") or [{}])[0]
    sides = {str((c.get("team") or {}).get("id") or c.get("id")): c.get("homeAway")
             for c in comp.get("competitors") or []}
    referees = [o.get("displayName") or o.get("fullName")
                for o in (summary.get("gameInfo") or {}).get("officials") or []]
    return {
        **parse_lines(summary.get("pickcenter") or []),
        "referees": [name for name in referees if name] or None,
        "players": _box_lines(summary, sides),
        "injuries": _injury_report(summary, sides),
        "bpi_home_prob": _bpi(summary),
    }


def parse_summary_moneylines(summary):
    """(home, away) moneylines from a game summary's pickcenter, else (None, None)."""
    return parse_moneylines(summary.get("pickcenter") or [])


def _box_lines(summary, sides):
    """{"home": [...], "away": [...]}: one line per listed player, or None before the game."""
    box = {}
    for team in (summary.get("boxscore") or {}).get("players") or []:
        side = sides.get(str((team.get("team") or {}).get("id")))
        block = (team.get("statistics") or [{}])[0]
        keys = block.get("keys") or []
        if side not in ("home", "away") or "minutes" not in keys:
            continue
        lines = []
        for entry in block.get("athletes") or []:
            athlete, stats = entry.get("athlete") or {}, entry.get("stats") or []
            if not athlete.get("id"):
                continue

            def stat(key):
                try:
                    return int(float(str(stats[keys.index(key)]).split(":")[0]))
                except (ValueError, IndexError):
                    return 0

            line = {"id": str(athlete["id"]), "name": athlete.get("displayName"),
                    "min": stat("minutes"), "pts": stat("points"), "reb": stat("rebounds"),
                    "ast": stat("assists"), "starter": bool(entry.get("starter"))}
            reason = entry.get("reason")
            if entry.get("didNotPlay") and reason and reason.upper() != "COACH'S DECISION":
                line["out"] = reason
            lines.append(line)
        box[side] = lines
    return box if len(box) == 2 else None


def _injury_report(summary, sides):
    report = {"home": [], "away": []}
    for team in summary.get("injuries") or []:
        side = sides.get(str((team.get("team") or {}).get("id")))
        if side not in report:
            continue
        for injury in team.get("injuries") or []:
            athlete = injury.get("athlete") or {}
            if athlete.get("id"):
                report[side].append({"id": str(athlete["id"]), "name": athlete.get("displayName"),
                                     "status": injury.get("status")})
    return report


def _bpi(summary):
    projection = _number(((summary.get("predictor") or {}).get("homeTeam") or {}).get("gameProjection"))
    return projection / 100 if projection is not None and 0 <= projection <= 100 else None


def _american(side, *keys):
    for key in keys:
        odds = parse_american(((side or {}).get(key) or {}).get("odds"))
        if odds is not None:
            return odds
    return None


def _line(side, *keys):
    """A spread or total such as "-7.5", "+1.5" or "o221.5" as a number."""
    for key in keys:
        value = _number(str(((side or {}).get(key) or {}).get("line") or "").lstrip("ouOU"))
        if value is not None:
            return value
    return None


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _record(competitor):
    """(wins, losses) from a competitor's overall record such as "23-18", else (None, None)."""
    for record in competitor.get("records") or []:
        if record.get("name") == "overall" or record.get("type") == "total":
            wins, _, losses = str(record.get("summary") or "").partition("-")
            if wins.isdigit() and losses.isdigit():
                return int(wins), int(losses)
    return None, None


def parse_moneylines(odds_list):
    """(home, away) American moneylines from the first provider that has both, else (None, None)."""
    for odds in odds_list:
        moneyline = odds.get("moneyline") or {}
        home, away = _latest_line(moneyline.get("home")), _latest_line(moneyline.get("away"))
        if home is None or away is None:
            home = parse_american((odds.get("homeTeamOdds") or {}).get("moneyLine"))
            away = parse_american((odds.get("awayTeamOdds") or {}).get("moneyLine"))
        if home is not None and away is not None:
            return home, away
    return None, None


def _latest_line(side):
    if not side:
        return None
    for key in ("close", "current", "open"):
        odds = parse_american((side.get(key) or {}).get("odds"))
        if odds is not None:
            return odds
    return None


def _score(competitor):
    score = competitor.get("score")
    if isinstance(score, dict):
        score = score.get("value")
    return int(float(score))


def _parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _season_for(start):
    # ESPN names seasons by the year they end: games from August on belong to next year's season.
    return start.year + 1 if start.month >= 8 else start.year


def _show_raw_odds(data):
    """Print where odds appear in the feed for the first game, to debug parse_moneylines."""
    events = data.get("events") or []
    if not events:
        print("No events on this date.")
        return
    event = events[0]
    comp = (event.get("competitions") or [{}])[0]
    print(f"{event.get('name')}: scoreboard competitions[0].odds =")
    print(json.dumps(comp.get("odds"), indent=1)[:2500])
    summary = fetch_summary(event["id"])
    print(f"summary endpoint keys: {sorted(summary)}")
    for key in ("pickcenter", "odds"):
        if summary.get(key):
            print(f"summary[{key!r}][0] =")
            print(json.dumps(summary[key][0], indent=1)[:2500])


if __name__ == "__main__":
    # Debug helper: python -m patSite.pipeline.espn 2026-01-15 [--raw]
    logging.basicConfig(level=logging.INFO)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    day = date.fromisoformat(args[0]) if args else datetime.now(ET).date()
    data = fetch_scoreboard(day)
    if "--raw" in sys.argv:
        _show_raw_odds(data)
    for g in parse_scoreboard(data):
        print(g)
