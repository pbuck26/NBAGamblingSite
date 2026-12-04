"""Pre-game inputs for the line-correction model.

Each input describes a spot where the betting line may be systematically off. There are
two input sets, one per betting moment, and each uses only what is known at that moment:

- "open": when the opening line is posted, usually the day before. Results from the
  previous day are held back, and nothing from game day (referees, who is out, how the
  line has moved) is used.
- "close": at tip-off. Everything is used.

Inputs are measured as home team minus away team, or signed toward the home team; the
model learns which direction, if any, each one pushes.
"""
import math
from collections import defaultdict, deque, namedtuple
from datetime import date
from statistics import NormalDist

from patSite.pipeline import features
from patSite.pipeline.arenas import ARENAS, CONFERENCE, HIGH_ALTITUDE_FT, distance_km, game_site
from patSite.pipeline.odds import no_vig_probability

_SHARED = {
    # The existing team-strength inputs, as disagreement with the line.
    "strength": ("elo_gap", "form_diff", "season_margin_diff"),
    # The shape of the line itself: favorite-longshot slope, spread vs moneyline, total.
    "market": ("mkt_logit", "spread_gap", "total_slope"),
    "schedule": ("rest_diff", "b2b_diff", "games_last4_diff", "games_last7_diff", "travel_diff",
                 "tz_east_diff", "altitude_visit", "away_road_trip", "home_first_back", "ot_prev_diff"),
    "motivation": ("tank_diff", "stakes_diff", "playoff_slope"),
    "public": ("natl_tv_fav", "tv_rate_diff"),
    # How wrong the line has been about each team lately.
    "line_errors": ("resid10_diff", "cover10_diff", "cover_season_diff"),
}
GROUPS = {
    "open": {**_SHARED, "availability": ("prev_missing_diff",)},
    "close": {**_SHARED,
              "movement": ("line_move",),
              "referees": ("ref_home", "ref_fav"),
              "availability": ("missing_diff", "fresh_missing_diff", "star_out_diff")},
}
LAG_DAYS = {"open": 1, "close": 0}

REGULAR_SEASON = 2
POSTSEASON = (3, 5)          # playoffs and the play-in tournament
SEASON_GAMES = 82
MARGIN_SD = 12.5          # points: typical gap between a final margin and the spread
TYPICAL_TOTAL = 225
ROTATION_MINUTES = 12     # average minutes per team game to count as a rotation player
MIN_BOXES = 5             # box scores needed before judging who is missing
OUT_STATUSES = {"out", "doubtful", "suspension"}

Line = namedtuple("Line", "home_ml away_ml spread total prob")


def feature_names(anchor):
    return tuple(name for names in GROUPS[anchor].values() for name in names)


def logit(p):
    p = min(max(p, 0.01), 0.99)
    return math.log(p / (1 - p))


def _clamp(value, limit):
    return max(-limit, min(limit, value))


class Team:
    """What is known about a team going into a game."""

    def __init__(self):
        self.season = None
        self.reset()

    def reset(self):
        # Schedule: known in advance, updated as soon as a game is listed.
        self.dates = deque(maxlen=8)
        self.site = None              # where the last game was played
        self.road_run = 0             # consecutive games away from home
        self.listed = 0
        self.tv_games = 0
        # Results: updated only once a finished game's result is visible.
        self.record = None            # (wins, losses) this regular season
        self.resid = deque(maxlen=10)
        self.cover = deque(maxlen=10)
        self.cover_total = 0.0
        self.cover_games = 0
        self.last_result = None       # (date, periods)
        self.boxes = deque(maxlen=10)  # per game: {player id: (minutes, production)}
        self.last_missing = 0.0

    def start_season(self, season):
        if self.season is not None and season != self.season:
            self.reset()
        self.season = season

    def tv_rate(self):
        return self.tv_games / (self.listed + 10)

    # Averages are shrunk toward zero so a few games can't dominate.
    def resid10(self):
        return sum(self.resid) / (len(self.resid) + 3)

    def cover10(self):
        return sum(self.cover) / (len(self.cover) + 3) / 10

    def cover_season(self):
        return self.cover_total / (self.cover_games + 8) / 10

    def shares(self):
        """Each rotation player's share of the team's recent points, rebounds and assists."""
        if len(self.boxes) < MIN_BOXES:
            return {}
        minutes, production = defaultdict(float), defaultdict(float)
        for box in self.boxes:
            for player, (mins, prod) in box.items():
                minutes[player] += mins
                production[player] += prod
        total = sum(production.values())
        if total <= 0:
            return {}
        return {player: production[player] / total for player in minutes
                if minutes[player] / len(self.boxes) >= ROTATION_MINUTES}

    def absences(self, absent):
        """(share of production missing, share newly missing, a top-two player is missing)
        for the rotation players that absent(player id) says are out."""
        shares = self.shares()
        out = [player for player in shares if absent(player)]
        if not out:
            return 0.0, 0.0, 0
        last_box = self.boxes[-1]
        stars = sorted(shares, key=shares.get, reverse=True)[:2]
        return (sum(shares[p] for p in out),
                sum(shares[p] for p in out if p in last_box),
                int(any(p in stars for p in out)))


def compute(games, details, anchor):
    """One row per game, in chronological order. details maps game id to its GameDetail.

    A row's "x" holds the inputs, or None when the game has no line at this anchor.
    For a game that hasn't been played, the line is the latest one in both input sets,
    because that is the price a bet would get."""
    lag = LAG_DAYS[anchor]
    names = feature_names(anchor)
    base = {row["game_id"]: row for row in features.compute(games, lag_days=lag)}
    teams, referees, pending, rows = defaultdict(Team), defaultdict(lambda: [0, 0.0, 0.0]), deque(), []
    for game in sorted(games, key=lambda g: (g.start_time, g.id)):
        detail = details.get(game.id)
        for done in features.results_visible(pending, game.game_date, lag):
            _apply_result(done, details.get(done.id), teams, referees)
        home, away = teams[game.home_team], teams[game.away_team]
        home.start_season(game.season)
        away.start_season(game.season)

        site = game_site(game.home_team, game.neutral_site, detail.venue_city if detail else None)
        home_trip = _schedule(home, game.home_team, game, site)
        away_trip = _schedule(away, game.away_team, game, site)
        at_home = not game.neutral_site

        line = _line(game, detail, "close" if anchor == "close" or not game.completed else "open")
        close = _line(game, detail, "close")
        x = None
        if line.prob is not None:
            x = _inputs(game, detail, base[game.id], line, home, away, home_trip, away_trip,
                        at_home, teams, referees)
            x = {name: float(x[name]) for name in names}
        rows.append({
            "game_id": game.id, "game_date": game.game_date, "season": game.season,
            "label": int(game.home_score > game.away_score) if game.completed else None,
            "home_ml": line.home_ml, "away_ml": line.away_ml, "market_prob": line.prob,
            "close_home_ml": close.home_ml, "close_away_ml": close.away_ml, "close_prob": close.prob,
            "x": x,
        })

        if game.completed or game.state in ("pre", "in"):
            tv = bool(detail and detail.national_tv)
            for team, trip, playing_at_home in ((home, home_trip, at_home), (away, away_trip, False)):
                team.road_run = 0 if playing_at_home else trip["road_run"] + 1
                team.dates.append(game.game_date)
                team.site = site
                team.listed += 1
                team.tv_games += int(tv)
        if game.completed:
            pending.append(game)
    return rows


def _line(game, detail, which):
    """The opening or latest line for a game, with the bookmaker's margin removed."""
    if which == "open":
        home_ml, away_ml = (detail.open_home_ml, detail.open_away_ml) if detail else (None, None)
        spread, total = (detail.open_spread, detail.open_total) if detail else (None, None)
    else:
        home_ml, away_ml = game.home_ml, game.away_ml
        if detail and detail.close_home_ml is not None and detail.close_away_ml is not None:
            home_ml, away_ml = detail.close_home_ml, detail.close_away_ml
        spread, total = (detail.close_spread, detail.close_total) if detail else (None, None)
    prob = no_vig_probability(home_ml, away_ml) if home_ml is not None and away_ml is not None else None
    return Line(home_ml, away_ml, spread, total, prob)


def _schedule(team, name, game, site):
    """One team's travel and workload going into a game."""
    day = game.game_date
    last = team.dates[-1] if team.dates else None
    been_home = last is None or (day - last).days > 3   # enough time off to have gone home
    start = ARENAS[name] if been_home or team.site is None else team.site
    days_ago = [(day - played).days for played in team.dates]
    return {
        "travel": distance_km(start, site) / 1000 if site else 0.0,
        "tz_east": _clamp(site.utc - start.utc, 3) if site else 0,
        "altitude": int(site is not None and site.elevation >= HIGH_ALTITUDE_FT
                        and ARENAS[name].elevation < HIGH_ALTITUDE_FT and start.elevation < HIGH_ALTITUDE_FT),
        "last4": sum(1 for n in days_ago if 1 <= n <= 3),
        "last7": sum(1 for n in days_ago if 1 <= n <= 6),
        "road_run": 0 if been_home else team.road_run,
        "ot_prev": int(team.last_result is not None and (day - team.last_result[0]).days <= 2
                       and team.last_result[1] > 4),
    }


def _inputs(game, detail, base, line, home, away, home_trip, away_trip, at_home, teams, referees):
    m = logit(line.prob)
    favorite = (m > 0) - (m < 0)   # +1 when the home team is favored, -1 when the away team is

    spread_gap = total_slope = 0.0
    if line.spread is not None:
        sd = MARGIN_SD * math.sqrt((line.total or TYPICAL_TOTAL) / TYPICAL_TOTAL)
        spread_gap = _clamp(logit(NormalDist().cdf(-line.spread / sd)) - m, 1.5)
    if line.total is not None:
        total_slope = (line.total - TYPICAL_TOTAL) / 10 * m

    open_line = _line(game, detail, "open")
    crew = [referees[name] for name in (detail.referees if detail and detail.referees else [])
            if name in referees]
    ref_home = sum(home_sum / (n + 30) for n, home_sum, _ in crew) / len(crew) if crew else 0.0
    ref_fav = sum(fav_sum / (n + 30) for n, _, fav_sum in crew) / len(crew) if crew else 0.0

    home_out = home.absences(_absent_test(game, detail, "home"))
    away_out = away.absences(_absent_test(game, detail, "away"))
    regular = game.season_type == REGULAR_SEASON

    return {
        "elo_gap": _clamp(logit(base["elo_prob"]) - m, 2),
        "form_diff": base["form_diff"],
        "season_margin_diff": base["season_margin_diff"],
        "mkt_logit": m,
        "spread_gap": spread_gap,
        "total_slope": total_slope,
        "rest_diff": base["rest_diff"],
        "b2b_diff": base["home_b2b"] - base["away_b2b"],
        "games_last4_diff": home_trip["last4"] - away_trip["last4"],
        "games_last7_diff": home_trip["last7"] - away_trip["last7"],
        "travel_diff": home_trip["travel"] - away_trip["travel"],
        "tz_east_diff": home_trip["tz_east"] - away_trip["tz_east"],
        "altitude_visit": away_trip["altitude"] - home_trip["altitude"],
        "away_road_trip": min(away_trip["road_run"], 5),
        "home_first_back": int(at_home and home_trip["road_run"] >= 3),
        "ot_prev_diff": home_trip["ot_prev"] - away_trip["ot_prev"],
        "tank_diff": (_tanking(home, game) - _tanking(away, game)) if regular else 0,
        "stakes_diff": (_nothing_to_play_for(game.home_team, teams)
                        - _nothing_to_play_for(game.away_team, teams)) if regular else 0,
        "playoff_slope": m if game.season_type in POSTSEASON else 0.0,
        "natl_tv_fav": favorite if detail and detail.national_tv else 0,
        "tv_rate_diff": home.tv_rate() - away.tv_rate(),
        "resid10_diff": home.resid10() - away.resid10(),
        "cover10_diff": home.cover10() - away.cover10(),
        "cover_season_diff": home.cover_season() - away.cover_season(),
        "line_move": _clamp(m - logit(open_line.prob), 1) if open_line.prob is not None else 0.0,
        "ref_home": ref_home,
        "ref_fav": ref_fav * favorite,
        "missing_diff": home_out[0] - away_out[0],
        "fresh_missing_diff": home_out[1] - away_out[1],
        "star_out_diff": home_out[2] - away_out[2],
        "prev_missing_diff": home.last_missing - away.last_missing,
    }


def _absent_test(game, detail, side):
    """A function saying whether a player is known to be out of this game.

    For a finished game that is anyone left off the box score or listed with an injury or
    rest reason; both are settled before tip-off. (A healthy player who simply wasn't used
    doesn't count: nobody knew that beforehand.) For a game still to be played it is the
    injury report: players listed Out or Doubtful."""
    if detail is not None and game.completed and detail.players:
        lines = detail.players.get(side) or []
        listed = {p["id"] for p in lines}
        ruled_out = {p["id"] for p in lines if p.get("out")}
        return lambda player: player not in listed or player in ruled_out
    if detail is not None and not game.completed and detail.injuries:
        out = {p["id"] for p in detail.injuries.get(side) or []
               if str(p.get("status") or "").lower() in OUT_STATUSES}
        return lambda player: player in out
    return lambda player: False


def _tanking(team, game):
    """A poor team late in the regular season, with more to gain from losing."""
    if not team.record:
        return 0
    wins, losses = team.record
    played = wins + losses
    return int(game.game_date >= date(game.season, 3, 1) and played >= 50 and wins / played < 0.36)


def _nothing_to_play_for(name, teams):
    """Late in the regular season: out of reach of the play-in, or locked into a seed."""
    record = teams[name].record
    conference = {other: teams[other].record for other in CONFERENCE
                  if CONFERENCE[other] == CONFERENCE.get(name) and other != name and teams[other].record}
    if not record or len(conference) < 14:
        return 0
    wins, losses = record
    left = SEASON_GAMES - wins - losses
    if not 0 < left <= 15:
        return 0
    most = wins + left
    eliminated = sum(1 for w, _ in conference.values() if w > most) >= 10
    locked = all(w > most or w + (SEASON_GAMES - w - l) < wins for w, l in conference.values())
    return int(eliminated or locked)


def _apply_result(game, detail, teams, referees):
    """Fold a finished game into what is known about its teams and referees."""
    home, away = teams[game.home_team], teams[game.away_team]
    home_won = game.home_score > game.away_score
    margin = game.home_score - game.away_score
    periods = (detail.periods if detail else None) or 4
    home.last_result = away.last_result = (game.game_date, periods)

    if game.season_type == REGULAR_SEASON:
        shown = ((detail.home_wins, detail.home_losses), (detail.away_wins, detail.away_losses)) \
            if detail else ((None, None), (None, None))
        for team, (wins, losses), won in ((home, shown[0], home_won), (away, shown[1], not home_won)):
            if wins is not None and losses is not None:
                team.record = (wins, losses)          # ESPN shows the record after the game
            elif team.record:
                team.record = (team.record[0] + int(won), team.record[1] + int(not won))

    close = _line(game, detail, "close")
    if close.prob is not None:
        miss = (1.0 if home_won else 0.0) - close.prob
        home.resid.append(miss)
        away.resid.append(-miss)
        for name in (detail.referees if detail and detail.referees else []):
            record = referees[name]
            record[0] += 1
            record[1] += miss
            record[2] += miss if close.prob >= 0.5 else -miss
    if close.spread is not None:
        cover = _clamp(margin + close.spread, 20)
        for team, value in ((home, cover), (away, -cover)):
            team.cover.append(value)
            team.cover_total += value
            team.cover_games += 1

    if detail and detail.players:
        for team, side in ((home, "home"), (away, "away")):
            played = {p["id"]: (p["min"], p["pts"] + p["reb"] + p["ast"])
                      for p in detail.players.get(side) or [] if p.get("min", 0) > 0}
            if played:
                team.last_missing = team.absences(_absent_test(game, detail, side))[0]
                team.boxes.append(played)
