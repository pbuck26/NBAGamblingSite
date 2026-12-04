"""Team-strength model: a logistic regression on Elo, form and rest.

On its own it can't beat the betting line (see the performance page), so it isn't used
to pick bets. It gives the probability shown for a game that has no line yet, and its
inputs feed the line-correction model in correction.py.
"""
import math
from statistics import mean

import numpy as np
from sklearn.linear_model import LogisticRegression

from patSite.pipeline.odds import expected_value, no_vig_probability

FEATURES = ("home_court", "elo_diff", "form_diff", "season_margin_diff",
            "rest_diff", "home_b2b", "away_b2b")
MIN_TEAM_GAMES = 10     # skip games until both teams have this much history
MIN_TRAIN_GAMES = 200   # don't fit a model on fewer games than this
MIN_EV = 0.03           # flag a bet only if expected return at the posted odds is +3% or better
MAX_ODDS = 400          # skip longshots, where small errors swamp the edge
CALIBRATION_BUCKETS = ((0.5, 0.55), (0.55, 0.6), (0.6, 0.65), (0.65, 0.7), (0.7, 0.8), (0.8, 1.01))


def eligible(row):
    return row["min_games"] >= MIN_TEAM_GAMES


def has_odds(row):
    return row["home_ml"] is not None and row["away_ml"] is not None


def _matrix(rows):
    return np.array([[row[f] for f in FEATURES] for row in rows], dtype=float)


def fit(rows):
    # home_court acts as the intercept, so neutral-site games get no home edge.
    clf = LogisticRegression(C=1.0, fit_intercept=False, max_iter=1000)
    return clf.fit(_matrix(rows), np.array([row["label"] for row in rows]))


def predict(clf, rows):
    return clf.predict_proba(_matrix(rows))[:, 1].tolist()


def coefficients(clf):
    return {name: round(float(c), 4) for name, c in zip(FEATURES, clf.coef_[0])}


def choose_bet(home_prob, home_ml, away_ml, min_ev=MIN_EV):
    """(side, odds, ev) for the side worth betting at these odds, or None."""
    if home_ml is None or away_ml is None:
        return None
    best = None
    for side, prob, odds in (("home", home_prob, home_ml), ("away", 1 - home_prob, away_ml)):
        if odds > MAX_ODDS:
            continue
        ev = expected_value(prob, odds)
        if ev >= min_ev and (best is None or ev > best[2]):
            best = (side, odds, ev)
    return best


def backtest(rows):
    """Predict each day's games using only earlier days, then score the predictions.

    rows: completed, eligible feature rows."""
    rows = sorted(rows, key=lambda r: r["game_date"])
    results = []
    for day in sorted({r["game_date"] for r in rows}):
        train = [r for r in rows if r["game_date"] < day]
        if len(train) < MIN_TRAIN_GAMES:
            continue
        todays = [r for r in rows if r["game_date"] == day]
        for row, prob in zip(todays, predict(fit(train), todays)):
            results.append({**row, "prob": prob})
    return summarize(results)


def _log_loss(probs, labels):
    return mean(-math.log(min(max(p if y else 1 - p, 1e-6), 1.0)) for p, y in zip(probs, labels))


def _scores(probs, labels):
    return {"accuracy": mean(int((p >= 0.5) == bool(y)) for p, y in zip(probs, labels)),
            "log_loss": _log_loss(probs, labels),
            "brier": mean((p - y) ** 2 for p, y in zip(probs, labels))}


def summarize(results):
    if not results:
        return {"games": 0}
    labels = [r["label"] for r in results]
    model_probs = [r["prob"] for r in results]
    summary = {
        "start": results[0]["game_date"].isoformat(),
        "end": results[-1]["game_date"].isoformat(),
        "games": len(results),
        "home_win_rate": mean(labels),
        "model": _scores(model_probs, labels),
        "elo_only": _scores([r["elo_prob"] for r in results], labels),
    }
    priced = [r for r in results if has_odds(r)]
    if priced:
        y = [r["label"] for r in priced]
        summary["vs_market"] = {
            "games": len(priced),
            "model": _scores([r["prob"] for r in priced], y),
            "market": _scores([no_vig_probability(r["home_ml"], r["away_ml"]) for r in priced], y),
        }
    summary["calibration"] = []
    for low, high in CALIBRATION_BUCKETS:
        bucket = [(max(p, 1 - p), int((p >= 0.5) == bool(y))) for p, y in zip(model_probs, labels)
                  if low <= max(p, 1 - p) < high]
        if bucket:
            summary["calibration"].append({
                "range": f"{round(low * 100)}–{min(round(high * 100), 100)}%",
                "games": len(bucket),
                "predicted": mean(b[0] for b in bucket),
                "actual": mean(b[1] for b in bucket),
            })
    return summary
