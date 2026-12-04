from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from patSite.pipeline import signals
from patSite.pipeline.arenas import ARENAS, CONFERENCE, distance_km

DETAIL_FIELDS = ("national_tv periods venue_city home_wins home_losses away_wins away_losses "
                 "open_home_ml open_away_ml close_home_ml close_away_ml open_spread close_spread "
                 "open_total close_total referees players injuries").split()
D = date(2026, 1, 5)
BOS, MIA, LAL, DEN, CHI = "Boston Celtics", "Miami Heat", "Los Angeles Lakers", "Denver Nuggets", "Chicago Bulls"


def detail(**values):
    return SimpleNamespace(**{**dict.fromkeys(DETAIL_FIELDS), **values})


def game(i, day, home, away, home_score=None, away_score=None, season=2026, season_type=2,
         neutral=False, ml=(-150, 130)):
    completed = home_score is not None
    return SimpleNamespace(
        id=str(i), season=season, season_type=season_type, start_time=datetime(day.year, day.month, day.day, 23, 0),
        game_date=day, home_team=home, away_team=away, neutral_site=neutral,
        state="post" if completed else "pre", completed=completed,
        home_score=home_score, away_score=away_score, home_ml=ml[0], away_ml=ml[1])


def line(pid, minutes=30, production=30, **extra):
    return {"id": pid, "name": pid, "min": minutes, "pts": production, "reb": 0, "ast": 0, **extra}


def x_by_id(games, details, anchor):
    return {row["game_id"]: row["x"] for row in signals.compute(games, details, anchor)}


def test_feature_sets_differ_by_what_is_known_at_each_moment():
    open_names, close_names = set(signals.feature_names("open")), set(signals.feature_names("close"))
    game_day_only = {"line_move", "ref_home", "ref_fav", "missing_diff", "fresh_missing_diff", "star_out_diff"}
    assert game_day_only <= close_names and not game_day_only & open_names
    assert "prev_missing_diff" in open_names
    rows = signals.compute([game(1, D, BOS, MIA, 100, 90)], {}, "close")
    assert set(rows[0]["x"]) == close_names


def test_a_games_inputs_never_use_its_own_or_later_results():
    games = [game(i, D + timedelta(days=2 * i), BOS, MIA, 100 + i, 95) for i in range(6)]
    details = {g.id: detail(close_home_ml=-150, close_away_ml=130, close_spread=-3.5, periods=4,
                            referees=["Ref A"], home_wins=i + 1, home_losses=0, away_wins=0, away_losses=i + 1)
               for i, g in enumerate(games)}
    before = x_by_id(games, details, "close")
    games[3].home_score, games[3].away_score = 90, 99        # flip one result...
    details["3"].periods = 5                                 # ...and send it to overtime
    after = x_by_id(games, details, "close")
    assert all(before[str(i)] == after[str(i)] for i in range(4))
    assert before["4"] != after["4"]


def test_opening_inputs_hold_back_yesterdays_results_and_all_game_day_news():
    games = [game(i, D + timedelta(days=i), BOS, MIA, 100, 95) for i in range(5)]

    def details():
        return {g.id: detail(open_home_ml=-140, open_away_ml=120, close_home_ml=-150, close_away_ml=130,
                             close_spread=-3.5, open_spread=-3.0) for g in games}

    first, base = details(), None
    base = x_by_id(games, first, "open")
    games[2].home_score, games[2].away_score = 80, 99        # game on day 2 goes the other way
    changed = x_by_id(games, first, "open")
    assert changed["3"] == base["3"]                          # day 3: yesterday's result not yet usable
    assert changed["4"] != base["4"]                          # day 4: now it is

    # News that arrives on game day (closing line, referees, who sat out) never reaches the
    # opening inputs for that game.
    noisy = details()
    noisy["3"].close_home_ml, noisy["3"].close_away_ml, noisy["3"].close_spread = 400, -550, 9.5
    noisy["3"].referees = ["Ref Z"]
    noisy["3"].players = {"home": [line("a")], "away": [line("b")]}
    assert x_by_id(games, noisy, "open")["3"] == changed["3"]


def test_lines_open_for_past_games_latest_for_games_still_to_play():
    played, upcoming, unpriced = game(1, D, BOS, MIA, 100, 90), game(2, D + timedelta(days=2), BOS, MIA), \
        game(3, D + timedelta(days=4), BOS, MIA, ml=(None, None))
    details = {"1": detail(open_home_ml=-120, open_away_ml=100, close_home_ml=-200, close_away_ml=170),
               "2": detail(open_home_ml=-120, open_away_ml=100, close_home_ml=-200, close_away_ml=170)}
    rows = {r["game_id"]: r for r in signals.compute([played, upcoming, unpriced], details, "open")}
    assert (rows["1"]["home_ml"], rows["1"]["close_home_ml"]) == (-120, -200)
    assert rows["2"]["home_ml"] == -200                       # the price a bet would get now
    assert rows["3"]["x"] is None and rows["3"]["market_prob"] is None
    assert rows["1"]["label"] == 1 and rows["2"]["label"] is None
    close = {r["game_id"]: r for r in signals.compute([played, upcoming], details, "close")}
    assert close["1"]["home_ml"] == -200
    assert close["1"]["x"]["line_move"] == pytest.approx(signals.logit(close["1"]["market_prob"])
                                                         - signals.logit(rows["1"]["market_prob"]))


def test_travel_altitude_and_road_trips():
    games = [
        game(1, D, LAL, BOS, 100, 90),                          # Boston starts a trip in Los Angeles
        game(2, D + timedelta(days=1), DEN, BOS, 100, 90),      # next night in Denver
        game(3, D + timedelta(days=3), CHI, BOS, 100, 90),
        game(4, D + timedelta(days=5), BOS, MIA),               # first game back home
    ]
    x = x_by_id(games, {}, "close")
    la_to_denver = distance_km(ARENAS[LAL], ARENAS[DEN]) / 1000
    assert x["1"]["travel_diff"] == pytest.approx(-distance_km(ARENAS[BOS], ARENAS[LAL]) / 1000)
    assert x["1"]["tz_east_diff"] == 3                          # the visitors went three zones west
    assert x["2"]["travel_diff"] == pytest.approx(-la_to_denver)
    assert x["2"]["altitude_visit"] == 1 and x["1"]["altitude_visit"] == 0
    assert x["2"]["b2b_diff"] == -1 and x["2"]["games_last4_diff"] == -1
    assert (x["1"]["away_road_trip"], x["2"]["away_road_trip"], x["3"]["away_road_trip"]) == (0, 1, 2)
    assert x["4"]["home_first_back"] == 1 and x["3"]["home_first_back"] == 0
    # A week off means the team went home: the next trip starts from Boston again.
    later = games[:1] + [game(9, D + timedelta(days=8), DEN, BOS)]
    assert x_by_id(later, {}, "close")["9"]["travel_diff"] == pytest.approx(
        -distance_km(ARENAS[BOS], ARENAS[DEN]) / 1000)


def test_overtime_the_night_before():
    games = [game(1, D, BOS, MIA, 120, 118), game(2, D + timedelta(days=1), BOS, CHI)]
    assert x_by_id(games, {"1": detail(periods=5)}, "close")["2"]["ot_prev_diff"] == 1
    assert x_by_id(games, {"1": detail(periods=4)}, "close")["2"]["ot_prev_diff"] == 0
    assert x_by_id(games, {"1": detail(periods=5)}, "open")["2"]["ot_prev_diff"] == 0   # not known at the open


def test_tanking_and_nothing_to_play_for():
    march = date(2026, 3, 10)
    games = [game(1, march, BOS, MIA, 100, 90), game(2, march + timedelta(days=2), BOS, MIA)]
    details = {"1": detail(home_wins=50, home_losses=14, away_wins=15, away_losses=49)}
    assert x_by_id(games, details, "close")["2"]["tank_diff"] == -1     # the visitors, Miami, are 15-49 in March
    january = [game(1, D, BOS, MIA, 100, 90), game(2, D + timedelta(days=2), BOS, MIA)]
    assert x_by_id(january, details, "close")["2"]["tank_diff"] == 0

    east = sorted(team for team in CONFERENCE if CONFERENCE[team] == "East")
    teams = {}
    for rank, name in enumerate(east):                # 70-5 down to 14-61, 7 games left each
        teams[name] = signals.Team()
        teams[name].record = (70 - 4 * rank, 5 + 4 * rank)
    assert signals._nothing_to_play_for(east[0], teams) == 0    # 2nd place could still catch them
    assert signals._nothing_to_play_for(east[14], teams) == 1   # can't reach the play-in
    teams[east[0]].record = (74, 1)
    assert signals._nothing_to_play_for(east[0], teams) == 1    # 2nd place tops out at 73: seed locked


def test_national_tv_follows_the_favorite_and_tv_rate_builds_up():
    games = [game(1, D, BOS, MIA, 100, 90, ml=(-200, 170)), game(2, D + timedelta(days=2), CHI, BOS, ml=(150, -180))]
    details = {"1": detail(national_tv=True), "2": detail(national_tv=True)}
    x = x_by_id(games, details, "close")
    assert x["1"]["natl_tv_fav"] == 1 and x["2"]["natl_tv_fav"] == -1
    assert x["1"]["tv_rate_diff"] == 0 and x["2"]["tv_rate_diff"] < 0      # Boston has been on TV, Chicago hasn't
    assert x_by_id(games, {}, "close")["1"]["natl_tv_fav"] == 0


def test_line_errors_follow_teams_that_beat_the_line():
    games = [game(i, D + timedelta(days=2 * i), BOS, MIA, 110, 100, ml=(120, -140)) for i in range(3)]
    details = {g.id: detail(close_spread=2.5) for g in games}             # Boston keeps winning as an underdog
    x = x_by_id(games, details, "close")
    assert x["0"]["resid10_diff"] == 0 and x["0"]["cover10_diff"] == 0
    assert x["2"]["resid10_diff"] > x["1"]["resid10_diff"] > 0
    assert x["2"]["cover10_diff"] > 0 and x["2"]["cover_season_diff"] > 0


def test_spread_and_total_inputs():
    even = [game(1, D, BOS, MIA, ml=(-110, -110))]
    assert x_by_id(even, {"1": detail(close_spread=-4.0, close_total=225)}, "close")["1"]["spread_gap"] > 0
    assert x_by_id(even, {"1": detail(close_total=245)}, "close")["1"]["total_slope"] == 0   # no favorite
    fav = [game(1, D, BOS, MIA, ml=(-300, 250))]
    assert x_by_id(fav, {"1": detail(close_total=245)}, "close")["1"]["total_slope"] > 0
    assert x_by_id(fav, {}, "close")["1"]["spread_gap"] == 0
    for postseason in (3, 5):                                  # playoffs and play-in
        x = x_by_id([game(1, D, BOS, MIA, ml=(-300, 250), season_type=postseason)], {}, "close")["1"]
        assert x["playoff_slope"] == x["mkt_logit"] and x["tank_diff"] == 0
    assert x_by_id(fav, {}, "close")["1"]["playoff_slope"] == 0


def test_referee_history_only_counts_earlier_games():
    games = [game(i, D + timedelta(days=i), BOS if i % 2 else MIA, CHI if i % 2 else LAL, 110, 100, ml=(150, -180))
             for i in range(4)]
    games.append(game(9, D + timedelta(days=6), DEN, BOS, ml=(-150, 130)))
    details = {g.id: detail(referees=["Home Whistle"]) for g in games}
    x = x_by_id(games, details, "close")
    assert x["0"]["ref_home"] == 0                            # no history yet
    assert x["9"]["ref_home"] > x["1"]["ref_home"] > 0        # home underdogs keep winning for this referee
    assert x["9"]["ref_fav"] < 0                              # ...so favorites have done badly; home is favored
    details["9"].referees = None                              # crew not announced yet
    assert x_by_id(games, details, "close")["9"]["ref_home"] == 0


def _team_with_history(star_minutes=34):
    """Six Boston home games with a star and two role players, then game 7 to inspect."""
    games, details = [], {}
    for i in range(6):
        g = game(i, D + timedelta(days=2 * i), BOS, MIA, 110, 100)
        games.append(g)
        details[g.id] = detail(players={
            "home": [line("star", star_minutes, 45), line("role", 25, 20), line("bench", 8, 5)],
            "away": [line("opp", 30, 30)]})
    return games, details


def test_missing_players_from_the_box_score():
    games, details = _team_with_history()
    seventh = game(7, D + timedelta(days=14), BOS, MIA, 100, 99)
    games.append(seventh)
    star_share = 45 / 70

    details["7"] = detail(players={"home": [line("role", 25, 20)], "away": [line("opp", 30, 30)]})
    x = x_by_id(games, details, "close")["7"]                # star left off the box score entirely
    assert x["missing_diff"] == pytest.approx(star_share)
    assert x["fresh_missing_diff"] == pytest.approx(star_share) and x["star_out_diff"] == 1

    details["7"].players["home"].append(line("star", 0, 0, out="LEFT KNEE SORENESS"))
    assert x_by_id(games, details, "close")["7"]["missing_diff"] == pytest.approx(star_share)

    details["7"].players["home"][-1] = line("star", 0, 0)    # dressed but not used: nobody knew beforehand
    assert x_by_id(games, details, "close")["7"]["missing_diff"] == 0

    # "bench" averages 8 minutes: not a rotation player, so his absence doesn't count.
    details["7"].players["home"] = [line("star", 34, 45), line("role", 25, 20)]
    assert x_by_id(games, details, "close")["7"]["missing_diff"] == 0


def test_missing_players_from_the_injury_report_before_the_game():
    games, details = _team_with_history()
    games.append(game(7, D + timedelta(days=14), BOS, MIA))
    details["7"] = detail(injuries={"home": [{"id": "star", "name": "Star", "status": "Out"}], "away": []})
    assert x_by_id(games, details, "close")["7"]["star_out_diff"] == 1
    details["7"].injuries["home"][0]["status"] = "Day-To-Day"
    assert x_by_id(games, details, "close")["7"]["missing_diff"] == 0
    details["7"].injuries = None
    assert x_by_id(games, details, "close")["7"]["missing_diff"] == 0


def test_opening_inputs_use_the_previous_games_absences():
    games, details = _team_with_history()
    games.append(game(7, D + timedelta(days=14), BOS, MIA, 100, 99))
    details["7"] = detail(open_home_ml=-150, open_away_ml=130,
                          players={"home": [line("role", 25, 20)], "away": [line("opp", 30, 30)]})
    games.append(game(8, D + timedelta(days=15), BOS, CHI))
    games.append(game(9, D + timedelta(days=17), BOS, CHI))
    x = x_by_id(games, details, "open")
    assert x["7"]["prev_missing_diff"] == 0
    assert x["8"]["prev_missing_diff"] == 0                  # game 7 was only yesterday
    assert x["9"]["prev_missing_diff"] == pytest.approx(45 / 70)


def test_a_new_season_starts_from_scratch():
    games = [game(i, D + timedelta(days=2 * i), BOS, MIA, 110, 100, ml=(120, -140)) for i in range(3)]
    games.append(game(9, date(2026, 10, 25), BOS, MIA, season=2027))
    x = x_by_id(games, {g.id: detail(national_tv=True, close_spread=2.5) for g in games}, "close")["9"]
    assert x["resid10_diff"] == 0 and x["cover_season_diff"] == 0 and x["tv_rate_diff"] == 0
