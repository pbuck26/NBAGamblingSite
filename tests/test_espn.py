import json
from datetime import date, datetime

import pytest
import requests

from patSite.pipeline.espn import (FeedError, NotFound, fetch_scoreboard, parse_lines, parse_moneylines,
                                   parse_scoreboard, parse_summary, parse_summary_moneylines)
from tests.factories import espn_event, espn_summary


def test_parses_final_game_with_eastern_date_and_team_alias():
    event = espn_event(401, datetime(2026, 1, 16, 0, 30), "LA Clippers", "Boston Celtics",
                       completed=True, home_score=101, away_score=99, home_ml=-150, away_ml=130)
    [game] = parse_scoreboard({"events": [event]})
    assert game["id"] == "401"
    assert game["game_date"] == date(2026, 1, 15)      # 7:30 PM ET on the 15th
    assert game["start_time"] == datetime(2026, 1, 16, 0, 30)
    assert game["home_team"] == "Los Angeles Clippers"
    assert (game["home_score"], game["away_score"]) == (101, 99)
    assert (game["home_ml"], game["away_ml"]) == (-150, 130)
    assert game["completed"] and game["state"] == "post"
    assert game["season"] == 2026


def test_scheduled_game_has_no_scores():
    event = espn_event(402, datetime(2026, 10, 28, 23, 0), "Miami Heat", "Orlando Magic", season=2027)
    [game] = parse_scoreboard({"events": [event]})
    assert game["home_score"] is None and not game["completed"] and game["state"] == "pre"
    assert (game["home_ml"], game["away_ml"]) == (None, None)


def test_skips_preseason_all_star_and_garbage():
    events = [
        espn_event(1, datetime(2026, 10, 10, 23, 0), "Miami Heat", "Orlando Magic", season_type=1),
        espn_event(2, datetime(2026, 2, 16, 1, 0), "Team USA", "Team World"),
        {"id": "3", "competitions": [{"competitors": []}]},
        {"id": "4", "date": "not a date", "competitions": [{"competitors": [
            {"homeAway": "home", "team": {"displayName": "Miami Heat"}},
            {"homeAway": "away", "team": {"displayName": "Orlando Magic"}}]}]},
    ]
    assert parse_scoreboard({"events": events}) == []
    assert parse_scoreboard({}) == []


def test_moneylines_from_older_odds_shape_and_even():
    assert parse_moneylines([{"homeTeamOdds": {"moneyLine": -120}, "awayTeamOdds": {"moneyLine": 100}}]) == (-120, 100)
    assert parse_moneylines([{"moneyline": {"home": {"open": {"odds": "EVEN"}},
                                            "away": {"close": {"odds": "-120"}}}}]) == (100, -120)
    assert parse_moneylines([{"details": "BOS -5.5"}]) == (None, None)


class FakeResponse:
    def __init__(self, status=200, body='{"events": []}', content_type="application/json"):
        self.status_code, self.text = status, body
        self.content = body.encode()
        self.headers = {"Content-Type": content_type}

    def json(self):
        return json.loads(self.text)


class FakeSession:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), 0

    def get(self, *args, **kwargs):
        self.calls += 1
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_fetch_retries_bad_replies_then_succeeds():
    session = FakeSession(FakeResponse(body="", content_type="text/html"),
                          requests.ConnectionError("reset"),
                          FakeResponse(status=503, body="busy"),
                          FakeResponse())
    assert fetch_scoreboard(date(2026, 1, 15), session, backoff=0) == {"events": []}
    assert session.calls == 4


def test_fetch_gives_up_with_a_clear_error():
    session = FakeSession(*[FakeResponse(body="<html>Access Denied</html>", content_type="text/html")] * 4)
    with pytest.raises(FeedError, match=r"2026-01-15 failed after 4 attempts: non-JSON reply \(text/html"):
        fetch_scoreboard(date(2026, 1, 15), session, backoff=0)


# Trimmed from a real summary reply (Timberwolves at Thunder, 2026-03-15) seen in CI.
SUMMARY_PICKCENTER = {"pickcenter": [{
    "provider": {"id": "100", "name": "DraftKings", "priority": 1},
    "details": "OKC -8.5", "overUnder": 227.5, "spread": -8.5,
    "awayTeamOdds": {"favorite": False, "underdog": True, "moneyLine": 300, "spreadOdds": -102.0, "teamId": "16"},
    "homeTeamOdds": {"favorite": True, "underdog": False, "moneyLine": -380, "spreadOdds": -118.0, "teamId": "25"},
}]}


def test_summary_pickcenter_moneylines():
    assert parse_summary_moneylines(SUMMARY_PICKCENTER) == (-380, 300)
    assert parse_summary_moneylines({}) == (None, None)


def test_fetch_does_not_retry_not_found():
    session = FakeSession(FakeResponse(status=404, body='{"code":404}'))
    with pytest.raises(NotFound):
        fetch_scoreboard(date(2026, 1, 15), session, backoff=0)
    assert session.calls == 1


def test_scoreboard_details_national_tv_records_overtime_and_live_lines():
    event = espn_event(7, datetime(2026, 12, 5, 0, 30), "Atlanta Hawks", "Philadelphia 76ers")
    comp = event["competitions"][0]
    comp["broadcasts"] = [{"market": "national", "names": ["Prime Video"]}]
    comp["venue"] = {"fullName": "State Farm Arena", "address": {"city": "Atlanta", "state": "GA"}}
    comp["competitors"][0]["records"] = [{"name": "overall", "summary": "13-8"}, {"name": "Home", "summary": "5-4"}]
    comp["competitors"][1]["records"] = [{"name": "overall", "summary": "18-5"}]
    comp["odds"] = [{"provider": {"name": "DraftKings"}, "spread": 1.5, "overUnder": 227.5,
                     "moneyline": {"home": {"open": {"odds": "+133"}, "close": {"odds": "-101"}},
                                   "away": {"open": {"odds": "-158"}, "close": {"odds": "-117"}}},
                     "pointSpread": {"home": {"open": {"line": "+3.5"}, "close": {"line": "+1.5"}}},
                     "total": {"over": {"open": {"line": "o227.5"}, "close": {"line": "o226.5"}}}}]
    [game] = parse_scoreboard({"events": [event]})
    assert game["details"] == {
        "national_tv": True, "periods": None, "venue_city": "Atlanta",
        "home_wins": 13, "home_losses": 8, "away_wins": 18, "away_losses": 5,
        "open_home_ml": 133, "open_away_ml": -158, "close_home_ml": -101, "close_away_ml": -117,
        "open_spread": 3.5, "close_spread": 1.5, "open_total": 227.5, "close_total": 226.5}

    final = espn_event(8, datetime(2026, 1, 16, 0, 30), "Miami Heat", "Orlando Magic", True, 120, 118)
    final["competitions"][0]["status"]["period"] = 5
    details = parse_scoreboard({"events": [final]})[0]["details"]
    assert details["periods"] == 5 and details["national_tv"] is False
    assert details["close_home_ml"] is None and details["home_wins"] is None


def test_parse_lines_needs_a_two_sided_moneyline_and_falls_back_to_flat_fields():
    assert parse_lines([{"spread": -3.5, "overUnder": 220}]) == dict.fromkeys(parse_lines([]))
    flat = parse_lines([{"spread": -3.5, "overUnder": 220.5,
                         "homeTeamOdds": {"moneyLine": -160}, "awayTeamOdds": {"moneyLine": 135}}])
    assert (flat["close_home_ml"], flat["close_spread"], flat["close_total"]) == (-160, -3.5, 220.5)
    assert flat["open_home_ml"] is None and flat["open_spread"] is None
    one_sided_open = parse_lines([{"moneyline": {"home": {"open": {"odds": "-150"}, "close": {"odds": "-160"}},
                                                 "away": {"close": {"odds": "+135"}}}}])
    assert one_sided_open["open_home_ml"] is None and one_sided_open["close_away_ml"] == 135


def test_parse_summary_of_a_finished_game():
    parsed = parse_summary(espn_summary("401810831"))
    assert (parsed["open_home_ml"], parsed["open_away_ml"], parsed["close_home_ml"], parsed["close_away_ml"]) == (-340, 270, -380, 300)
    assert (parsed["open_spread"], parsed["close_spread"], parsed["open_total"], parsed["close_total"]) == (-8.5, -8.5, 225.5, 227.5)
    assert parsed["referees"] == ["Sean Corbin", "Kevin Scott", "John Butler"]
    away = {p["name"]: p for p in parsed["players"]["away"]}
    assert away["Julius Randle"] == {"id": "3064514", "name": "Julius Randle", "min": 35, "pts": 32,
                                     "reb": 8, "ast": 5, "starter": True}
    assert away["Mike Conley"]["min"] == 0 and "out" not in away["Mike Conley"]   # coach's decision
    assert away["Dennis Schroder"]["out"] == "LEFT HAMSTRING STRAIN"
    assert parsed["players"]["home"][0]["min"] == 34                               # "34:12"
    assert parsed["bpi_home_prob"] is None


def test_parse_summary_before_the_game():
    parsed = parse_summary(espn_summary("401810831", pregame=True))
    assert parsed["players"] is None and parsed["referees"] is None
    assert parsed["bpi_home_prob"] == 0.66
    assert parsed["injuries"] == {"home": [{"id": "4432166", "name": "Cade Cunningham", "status": "Out"}], "away": []}
    assert parse_summary({})["injuries"] == {"home": [], "away": []}
