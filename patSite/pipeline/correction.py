"""Line-correction model: start from the betting line and learn where it is off.

The model's log-odds are the market's log-odds plus a correction: an intercept and a
weighted sum of standardized inputs (patSite.pipeline.signals). The weights carry a ridge
penalty, so with nothing to learn the model simply reproduces the market.

There are two models, "open" and "close", one per betting moment; see signals.py.

Evaluation is walk-forward (each day's games are predicted by a model fitted only on
earlier games) and split into three fixed periods:

- development: everything before HOLDOUT_START. The only games used to choose settings.
- holdout: HOLDOUT_START up to FORWARD_START. Looked at once, after settings were frozen.
- forward: FORWARD_START on. Games played after the design was approved.
"""
from collections import namedtuple
from datetime import date, timedelta

import numpy as np

from patSite.pipeline import signals
from patSite.pipeline.model import MIN_EV, choose_bet
from patSite.pipeline.odds import no_vig_probability, profit

HOLDOUT_START = date(2026, 7, 1)      # first game of the 2026-27 season is in October
FORWARD_START = date(2026, 11, 25)
PERIODS = ("development", "holdout", "forward")

PENALTY_GRID = (10, 30, 100, 300, 1000, 3000)
# Chosen on development games only (lowest walk-forward log loss; see tune() and
# `flask tune-correction`) on 2026-12-04, then frozen before the holdout was run.
# Do not retune on later games: that would spend the holdout.
PENALTY = {"open": 1000, "close": 300}

MIN_TRAIN = 200         # games needed before the first out-of-sample prediction
GATE_GAMES = 200        # bets are flagged only while the model beat the line over this many
BOOTSTRAP_DRAWS = 2000
SEED = 20261125

Fitted = namedtuple("Fitted", "names mean scale weights")   # weights[0] is the intercept


def _arrays(rows, names):
    X = np.array([[row["x"][name] for name in names] for row in rows], dtype=float).reshape(len(rows), len(names))
    offset = np.array([signals.logit(row["market_prob"]) for row in rows])
    return X, offset


def _fit(X, y, offset, penalty, start=None):
    """Ridge-penalized logistic regression with a fixed offset, by Newton's method."""
    mean, scale = X.mean(axis=0), X.std(axis=0)
    scale[scale < 1e-9] = 1.0
    Z = np.hstack([np.ones((len(y), 1)), (X - mean) / scale])
    w = np.zeros(Z.shape[1]) if start is None else start.copy()
    ridge = 2.0 * penalty * np.eye(Z.shape[1])
    for _ in range(50):
        p = 1.0 / (1.0 + np.exp(-(offset + Z @ w)))
        step = np.linalg.solve((Z * (p * (1 - p))[:, None]).T @ Z + ridge, Z.T @ (p - y) + ridge @ w)
        w -= step
        if np.abs(step).max() < 1e-9:
            break
    return mean, scale, w


def fit(rows, anchor, penalty, names=None):
    """Fit on rows that have inputs and a result."""
    names = tuple(names or signals.feature_names(anchor))
    X, offset = _arrays(rows, names)
    y = np.array([row["label"] for row in rows], dtype=float)
    return Fitted(names, *_fit(X, y, offset, penalty))


def predict(fitted, rows):
    """Home win probabilities for rows that have inputs."""
    if not rows:
        return []
    X, offset = _arrays(rows, fitted.names)
    z = offset + fitted.weights[0] + ((X - fitted.mean) / fitted.scale) @ fitted.weights[1:]
    return (1.0 / (1.0 + np.exp(-z))).tolist()


def usable(rows):
    """Finished games with a line at this anchor, oldest first."""
    return sorted((row for row in rows if row["x"] is not None and row["label"] is not None),
                  key=lambda row: row["game_date"])


def walk_forward(rows, anchor, penalty, names=None, min_train=MIN_TRAIN):
    """Out-of-sample predictions. Each day's games are predicted by a model fitted only on
    games whose results were known when that day's line was set (for the opening line,
    that excludes the day before)."""
    rows = usable(rows)
    if not rows:
        return []
    names = tuple(names or signals.feature_names(anchor))
    X, offset = _arrays(rows, names)
    y = np.array([row["label"] for row in rows], dtype=float)
    days = np.array([row["game_date"].toordinal() for row in rows])
    lag = signals.LAG_DAYS[anchor]
    results, weights = [], None
    for day in np.unique(days):
        known = int(np.searchsorted(days, day - lag))     # rows dated before (day - lag)
        if known < min_train:
            continue
        mean, scale, weights = _fit(X[:known], y[:known], offset[:known], penalty, weights)
        today = np.flatnonzero(days == day)
        z = offset[today] + weights[0] + ((X[today] - mean) / scale) @ weights[1:]
        for i, prob in zip(today, 1.0 / (1.0 + np.exp(-z))):
            results.append({**rows[i], "prob": float(prob)})
    return results


def period_of(day):
    if day < HOLDOUT_START:
        return "development"
    return "holdout" if day < FORWARD_START else "forward"


def _log_loss(prob, label):
    return -np.log(np.clip(np.where(label == 1, prob, 1 - prob), 1e-6, 1.0))


def score(results):
    """How the model's probabilities compare with the market's on out-of-sample games.

    gain is the market's log loss minus the model's, so positive means the model was more
    accurate. Its 90% range comes from resampling whole game days."""
    if not results:
        return {"games": 0}
    label = np.array([r["label"] for r in results])
    model = np.array([r["prob"] for r in results])
    market = np.array([r["market_prob"] for r in results])
    model_loss, market_loss = _log_loss(model, label), _log_loss(market, label)

    days = np.array([r["game_date"].toordinal() for r in results])
    _, day_index = np.unique(days, return_inverse=True)
    day_gain = np.bincount(day_index, weights=market_loss - model_loss)
    day_games = np.bincount(day_index)
    draws = np.random.default_rng(SEED).integers(0, len(day_gain), size=(BOOTSTRAP_DRAWS, len(day_gain)))
    gains = day_gain[draws].sum(axis=1) / day_games[draws].sum(axis=1)

    def summary(prob, loss):
        return {"log_loss": float(loss.mean()), "brier": float(((prob - label) ** 2).mean()),
                "accuracy": float(((prob >= 0.5) == (label == 1)).mean())}

    return {
        "games": len(results),
        "start": results[0]["game_date"].isoformat(), "end": results[-1]["game_date"].isoformat(),
        "model": summary(model, model_loss), "market": summary(market, market_loss),
        "gain": float((market_loss - model_loss).mean()),
        "gain_low": float(np.percentile(gains, 5)), "gain_high": float(np.percentile(gains, 95)),
        "chance_better": float((gains > 0).mean()),
    }


def gate_flags(results):
    """For each result, whether bets were allowed that day: the model must have beaten the
    market's log loss over the GATE_GAMES out-of-sample games before that day."""
    if not results:
        return []
    label = np.array([r["label"] for r in results])
    gain = (_log_loss(np.array([r["market_prob"] for r in results]), label)
            - _log_loss(np.array([r["prob"] for r in results]), label))
    days = [r["game_date"] for r in results]
    flags = []
    for i, day in enumerate(days):
        before = i
        while before > 0 and days[before - 1] == day:
            before -= 1
        flags.append(before >= GATE_GAMES and float(gain[before - GATE_GAMES:before].sum()) > 0)
    return flags


def gate_status(results):
    """Whether the site may flag bets right now, with the numbers behind it."""
    recent = results[-GATE_GAMES:]
    if len(recent) < GATE_GAMES:
        return {"open": False, "games": len(recent), "needed": GATE_GAMES}
    scored = score(recent)
    return {"open": scored["gain"] > 0, "games": len(recent), "needed": GATE_GAMES,
            "model_log_loss": scored["model"]["log_loss"], "market_log_loss": scored["market"]["log_loss"],
            "start": scored["start"], "end": scored["end"]}


def betting(results, allowed=None):
    """Flat 1-unit bets under the site's rule, settled at the line the model was anchored on
    and, for comparison, at the closing line. allowed optionally says which results may bet.

    clv is the closing line value: how much the market's probability for the side bet rose
    between the bet and the close (positive means the bet got a better price than the close)."""
    units, at_close, clv = [], [], []
    for i, r in enumerate(results):
        bet = choose_bet(r["prob"], r["home_ml"], r["away_ml"]) if allowed is None or allowed[i] else None
        if not bet:
            continue
        side, odds, _ = bet
        won = (side == "home") == bool(r["label"])
        units.append(profit(odds, won))
        if r["close_home_ml"] is not None and r["close_away_ml"] is not None:
            at_close.append(profit(r["close_home_ml"] if side == "home" else r["close_away_ml"], won))
            then = r["market_prob"] if side == "home" else 1 - r["market_prob"]
            closing = no_vig_probability(r["close_home_ml"], r["close_away_ml"])
            clv.append((closing if side == "home" else 1 - closing) - then)
    return {
        "bets": len(units), "wins": sum(1 for u in units if u > 0),
        "units": float(sum(units)), "roi": float(sum(units) / len(units)) if units else None,
        "units_at_close": float(sum(at_close)), "roi_at_close": float(sum(at_close) / len(at_close)) if at_close else None,
        "clv": float(np.mean(clv)) if clv else None,
        "beat_close": float(np.mean([c > 0 for c in clv])) if clv else None,
    }


def development(rows):
    return [row for row in rows if row["game_date"] < HOLDOUT_START]


def tune(rows, anchor):
    """Walk-forward results on development games for each penalty in the grid."""
    table = []
    for penalty in PENALTY_GRID:
        scored = score(walk_forward(development(rows), anchor, penalty))
        if scored["games"]:
            table.append({"penalty": penalty, "games": scored["games"], "gain": scored["gain"],
                          "model_log_loss": scored["model"]["log_loss"],
                          "market_log_loss": scored["market"]["log_loss"]})
    return table


def best_penalty(table):
    """Lowest development log loss; on a tie, the stronger penalty (closer to the market)."""
    return min(table, key=lambda row: (round(row["model_log_loss"], 6), -row["penalty"]))["penalty"]


def group_table(rows, anchor, penalty):
    """What each group of inputs adds on its own, on development games: the market plus
    only that group, compared with the market."""
    table = []
    for group, names in signals.GROUPS[anchor].items():
        scored = score(walk_forward(development(rows), anchor, penalty, names=names))
        if scored["games"]:
            table.append({"group": group, "inputs": len(names), "games": scored["games"],
                          "gain": scored["gain"], "gain_low": scored["gain_low"],
                          "gain_high": scored["gain_high"]})
    return table


def weights_table(fitted, anchor):
    """Fitted weights: the change in log-odds for a one-standard-deviation change in an input."""
    group_of = {name: group for group, names in signals.GROUPS[anchor].items() for name in names}
    table = [{"input": name, "group": group_of.get(name), "weight": float(weight)}
             for name, weight in zip(fitted.names, fitted.weights[1:])]
    table.sort(key=lambda row: -abs(row["weight"]))
    return [{"input": "home_bias", "group": "market", "weight": float(fitted.weights[0])}] + table


def evaluate(rows, anchor, penalty=None):
    """Everything the site shows about one model: per-period accuracy against the market,
    simulated bets, the betting gate, and what the inputs contribute."""
    penalty = penalty if penalty is not None else PENALTY[anchor]
    results = walk_forward(rows, anchor, penalty)
    flags = gate_flags(results)
    periods = {}
    for name in PERIODS:
        index = [i for i, r in enumerate(results) if period_of(r["game_date"]) == name]
        part = [results[i] for i in index]
        if part:
            periods[name] = {**score(part), "bets": betting(part),
                             "gated_bets": betting(part, [flags[i] for i in index])}
    finished = usable(rows)
    return {
        "anchor": anchor, "penalty": penalty, "inputs": len(signals.feature_names(anchor)),
        "trained_on": len(finished), "periods": periods, "gate": gate_status(results),
        "groups": group_table(rows, anchor, penalty),
        "weights": weights_table(fit(finished, anchor, penalty), anchor) if len(finished) >= MIN_TRAIN else [],
        "min_ev": MIN_EV,
    }
