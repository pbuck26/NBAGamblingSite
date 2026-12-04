import math
import random
from datetime import date, timedelta

import pytest

from patSite.pipeline import correction, signals
from patSite.pipeline.odds import payout


def american(prob):
    prob = min(max(prob, 0.03), 0.97)
    return round(-100 * prob / (1 - prob)) if prob >= 0.5 else round(100 * (1 - prob) / prob)


def synthetic_rows(days=110, per_day=8, effect=0.0, signal="rest_diff", anchor="close",
                   start=date(2026, 1, 1), seed=3):
    """Games whose true home win chance is the market's, shifted by effect * one input."""
    rng = random.Random(seed)
    names = signals.feature_names(anchor)
    rows = []
    for d in range(days):
        for k in range(per_day):
            m = rng.gauss(0.2, 0.8)
            x = {name: rng.gauss(0, 1) for name in names}
            x["mkt_logit"] = m
            market = 1 / (1 + math.exp(-m))
            truth = 1 / (1 + math.exp(-(m + effect * x[signal])))
            home_ml, away_ml = american(market + 0.02), american(1 - market + 0.02)
            rows.append({
                "game_id": f"{d}-{k}", "game_date": start + timedelta(days=d), "season": 2026,
                "label": int(rng.random() < truth), "home_ml": home_ml, "away_ml": away_ml,
                "market_prob": market, "close_home_ml": home_ml, "close_away_ml": away_ml,
                "close_prob": market, "x": x})
    return rows


def test_with_nothing_to_learn_the_model_stays_at_the_market():
    rows = synthetic_rows()
    fitted = correction.fit(rows, "close", penalty=1000)
    gaps = [abs(p - r["market_prob"]) for p, r in zip(correction.predict(fitted, rows), rows)]
    assert max(gaps) < 0.03
    exact = correction.fit(rows, "close", penalty=1e9)
    assert correction.predict(exact, rows[:5]) == pytest.approx([r["market_prob"] for r in rows[:5]], abs=1e-4)


def test_learns_a_planted_market_blind_spot_out_of_sample():
    rows = synthetic_rows(effect=0.5)
    fitted = correction.fit(rows, "close", penalty=30)
    weights = dict(zip(fitted.names, fitted.weights[1:]))
    assert max(weights, key=weights.get) == "rest_diff" and weights["rest_diff"] > 0.3

    scored = correction.score(correction.walk_forward(rows, "close", penalty=30))
    assert scored["games"] == len(rows) - 200            # first 25 days are training only
    assert scored["gain"] > 0.01 and scored["gain_low"] > 0 and scored["chance_better"] > 0.95
    assert scored["model"]["log_loss"] < scored["market"]["log_loss"]

    groups = {g["group"]: g["gain"] for g in correction.group_table(rows, "close", 30)}
    assert max(groups, key=groups.get) == "schedule"
    table = correction.weights_table(fitted, "close")
    assert table[0]["input"] == "home_bias" and table[1] == {
        "input": "rest_diff", "group": "schedule", "weight": pytest.approx(weights["rest_diff"])}


def test_noise_does_not_look_like_an_edge():
    scored = correction.score(correction.walk_forward(synthetic_rows(), "close", penalty=300))
    assert scored["gain_low"] < 0 < scored["gain_high"] + 0.01
    assert abs(scored["gain"]) < 0.01


@pytest.mark.parametrize("anchor,hidden_days", [("close", 0), ("open", 1)])
def test_walk_forward_never_trains_on_results_it_could_not_know(anchor, hidden_days):
    rows = synthetic_rows(days=60, anchor=anchor, effect=0.4)
    cut = rows[0]["game_date"] + timedelta(days=45)
    before = {r["game_id"]: r["prob"] for r in correction.walk_forward(rows, anchor, 30)}
    for row in rows:                                      # rewrite every result from `cut` on
        if row["game_date"] >= cut:
            row["label"] = 1 - row["label"]
    after = {r["game_id"]: r["prob"] for r in correction.walk_forward(rows, anchor, 30)}
    last_safe = cut + timedelta(days=hidden_days)         # the opening model can't see yesterday
    safe = [r["game_id"] for r in rows if r["game_date"] <= last_safe and r["game_id"] in before]
    assert safe and all(before[g] == after[g] for g in safe)
    assert any(before[g] != after[g] for g in before if g not in safe)


def test_periods_are_fixed_by_date():
    assert correction.period_of(date(2026, 6, 20)) == "development"
    assert correction.period_of(date(2026, 10, 21)) == "holdout"
    assert correction.period_of(date(2026, 11, 24)) == "holdout"
    assert correction.period_of(date(2026, 11, 25)) == "forward"


def test_settings_are_chosen_on_development_games_only():
    rows = synthetic_rows(days=60, effect=0.4) + synthetic_rows(days=30, start=date(2026, 10, 21), seed=9)
    table = correction.tune(rows, "close")
    assert [t["penalty"] for t in table] == list(correction.PENALTY_GRID)
    for row in rows:
        if row["game_date"] >= correction.HOLDOUT_START:
            row["label"] = 1 - row["label"]
    assert correction.tune(rows, "close") == table
    assert correction.group_table(rows, "close", 30) == correction.group_table(
        [r for r in rows if r["game_date"] < correction.HOLDOUT_START], "close", 30)


def test_best_penalty_prefers_lower_loss_then_the_stronger_penalty():
    table = [{"penalty": 10, "model_log_loss": 0.61}, {"penalty": 100, "model_log_loss": 0.60},
             {"penalty": 1000, "model_log_loss": 0.60}]
    assert correction.best_penalty(table) == 1000


def result(day, prob, market, label, home_ml=-110, away_ml=-110, close=(-110, -110)):
    return {"game_date": day, "prob": prob, "market_prob": market, "label": label, "home_ml": home_ml,
            "away_ml": away_ml, "close_home_ml": close[0], "close_away_ml": close[1]}


def test_gate_opens_only_after_enough_games_where_the_model_beat_the_line(monkeypatch):
    monkeypatch.setattr(correction, "GATE_GAMES", 4)
    day = date(2026, 3, 1)
    good = [result(day + timedelta(days=i // 2), 0.7, 0.6, 1) for i in range(6)]     # model closer each time
    assert correction.gate_flags(good) == [False, False, False, False, True, True]  # needs 4 earlier games
    assert correction.gate_status(good)["open"] is True
    assert correction.gate_status(good[:3]) == {"open": False, "games": 3, "needed": 4}
    bad = [result(day + timedelta(days=i // 2), 0.7, 0.6, 0) for i in range(6)]
    assert not any(correction.gate_flags(bad)) and correction.gate_status(bad)["open"] is False


def test_betting_settles_at_the_bet_price_and_at_the_close():
    day = date(2026, 3, 1)
    results = [
        result(day, 0.60, 0.50, 1, home_ml=100, away_ml=-120, close=(-130, 110)),   # home bet wins; line moved our way
        result(day, 0.30, 0.50, 1, home_ml=-120, away_ml=100, close=(-110, -110)),  # away bet loses
        result(day, 0.50, 0.50, 1),                                                 # no value: no bet
        result(day, 0.60, 0.50, 0, home_ml=100, away_ml=-120, close=(None, None)),  # home bet loses, no close
    ]
    summary = correction.betting(results)
    assert (summary["bets"], summary["wins"]) == (3, 1)
    assert summary["units"] == pytest.approx(1.0 - 1.0 - 1.0)
    assert summary["units_at_close"] == pytest.approx(payout(-130) - 1.0)
    assert summary["beat_close"] == 0.5 and summary["clv"] > 0
    assert correction.betting(results, allowed=[False, True, True, True])["bets"] == 2
    assert correction.betting([])["roi"] is None


def test_evaluate_reports_each_period_and_the_gate():
    rows = (synthetic_rows(days=60, effect=0.5)
            + synthetic_rows(days=25, effect=0.5, start=date(2026, 10, 21), seed=5)
            + synthetic_rows(days=8, effect=0.5, start=date(2026, 11, 25), seed=6))
    report = correction.evaluate(rows, "close", penalty=30)
    assert list(report["periods"]) == ["development", "holdout", "forward"]
    assert report["periods"]["holdout"]["games"] == 25 * 8 and report["periods"]["forward"]["games"] == 8 * 8
    assert report["gate"]["open"] is True and report["gate"]["games"] == 200
    assert report["periods"]["forward"]["gated_bets"]["bets"] == report["periods"]["forward"]["bets"]["bets"] > 0
    assert report["periods"]["development"]["gated_bets"]["bets"] < report["periods"]["development"]["bets"]["bets"]
    assert report["weights"][1]["input"] == "rest_diff" and report["trained_on"] == len(rows)
    assert {g["group"] for g in report["groups"]} == set(signals.GROUPS["close"])
