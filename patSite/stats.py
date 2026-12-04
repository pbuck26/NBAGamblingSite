"""Live track record from graded picks. Pure Python so the web app stays light."""
from statistics import mean

PERIOD_LABELS = {
    "development": "Development (games used to build the model)",
    "holdout": "Holdout (first test on unseen games)",
    "forward": "Newest games (since Nov 25, 2026)",
}
GROUP_LABELS = {
    "strength": "Team strength vs the line",
    "market": "Shape of the line",
    "schedule": "Schedule and travel",
    "motivation": "Motivation",
    "public": "Public money",
    "line_errors": "The line's recent misses",
    "movement": "Line movement",
    "referees": "Referees",
    "availability": "Missing players",
}
INPUT_LABELS = {
    "home_bias": "Home team, every game",
    "elo_gap": "Elo rating vs the line",
    "form_diff": "Scoring margin, last 10 games",
    "season_margin_diff": "Scoring margin, season",
    "mkt_logit": "How heavily the line favors the home team",
    "spread_gap": "Point spread and moneyline disagree",
    "total_slope": "Favorite in a high-scoring game",
    "rest_diff": "Days of rest",
    "b2b_diff": "Second night of a back-to-back",
    "games_last4_diff": "Games in the last 4 nights",
    "games_last7_diff": "Games in the last 7 nights",
    "travel_diff": "Distance traveled since the last game",
    "tz_east_diff": "Time zones crossed going east",
    "altitude_visit": "Visitor arriving at altitude (Denver, Utah)",
    "away_road_trip": "Length of the visitor's road trip",
    "home_first_back": "Home team's first game back from a long trip",
    "ot_prev_diff": "Overtime in the previous game",
    "tank_diff": "Losing team late in the season",
    "stakes_diff": "Nothing left to play for",
    "playoff_slope": "Favorite in a playoff game",
    "natl_tv_fav": "Favorite on national TV",
    "tv_rate_diff": "How often the team is on national TV",
    "resid10_diff": "Wins vs the line, last 10 games",
    "cover10_diff": "Margin vs the spread, last 10 games",
    "cover_season_diff": "Margin vs the spread, season",
    "line_move": "Line movement since it opened",
    "ref_home": "Referee crew's history with home teams",
    "ref_fav": "Referee crew's history with favorites",
    "missing_diff": "Share of production missing",
    "fresh_missing_diff": "Share of production newly missing",
    "star_out_diff": "A top-two player missing",
    "prev_missing_diff": "Share of production missing last game",
}


def track_record(graded):
    """Summary of graded predictions (each with .game loaded), or None if there are none."""
    if not graded:
        return None
    correct = sum(1 for p in graded if p.correct)
    bets = [p for p in graded if p.bet_side]
    units = sum(p.profit for p in bets)
    priced = [p for p in graded if p.market_home_prob is not None]

    def home_won(p):
        return 1.0 if p.game.home_score > p.game.away_score else 0.0

    return {
        "since": min(p.game.game_date for p in graded),
        "picks": len(graded),
        "correct": correct,
        "accuracy": correct / len(graded),
        "bets": len(bets),
        "bet_wins": sum(1 for p in bets if p.profit > 0),
        "units": units,
        "roi": units / len(bets) if bets else None,
        "priced": len(priced),
        "brier_model": mean((p.home_prob - home_won(p)) ** 2 for p in priced) if priced else None,
        "brier_market": mean((p.market_home_prob - home_won(p)) ** 2 for p in priced) if priced else None,
    }
