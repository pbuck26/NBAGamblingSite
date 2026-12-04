from datetime import date, datetime

import pytest

from patSite import db
from patSite.Models import Game, GameDetail, ModelRun, Prediction
from patSite.pipeline import correction, jobs, model, report, signals
from patSite.pipeline.odds import expected_value, payout
from tests.conftest import TODAY, finish_games
from tests.factories import espn_summary, fake_fetch, synthetic_season


def test_sync_keeps_only_2026_games(season):
    assert Game.query.count() == 6 * 80
    assert db.session.get(Game, "1") is None   # the Dec 31 game
    assert db.session.query(db.func.min(Game.game_date)).scalar() == date(2026, 1, 1)


def test_sync_is_idempotent_and_keeps_known_odds(season, app):
    day = date(2026, 2, 1)
    stripped = {day: []}
    for event in season[day]:
        event = {**event, "competitions": [{**event["competitions"][0], "odds": []}]}
        stripped[day].append(event)
    jobs.sync_games(start=day, end=day, fetch=fake_fetch(stripped), pause=0)
    assert Game.query.count() == 6 * 80
    assert Game.query.filter(Game.game_date == day, Game.home_ml.is_(None)).count() == 0


def test_sync_stores_schedule_details_and_live_lines(season):
    upcoming = Game.query.filter(Game.completed.is_(False)).first()
    detail = db.session.get(GameDetail, upcoming.id)
    assert (detail.close_home_ml, detail.close_away_ml) == (upcoming.home_ml, upcoming.away_ml)
    assert detail.national_tv is False and detail.summary_checked is False
    finished = Game.query.filter(Game.completed.is_(True)).first()
    assert db.session.get(GameDetail, finished.id).periods == 4


def test_sync_details_records_each_finished_game_once(season):
    first, second = Game.query.filter(Game.completed.is_(True)).order_by(Game.start_time).limit(2).all()
    first.home_ml = first.away_ml = None
    db.session.commit()
    calls = []

    def fake_summary(event_id, session=None):
        calls.append(event_id)
        return espn_summary(first.id) if event_id == first.id else {}

    finished = Game.query.filter(Game.completed.is_(True)).count()
    assert jobs.sync_details(fetch=fake_summary, pause=0) == finished
    detail = db.session.get(GameDetail, first.id)
    assert (detail.open_home_ml, detail.close_home_ml, detail.close_spread, detail.open_total) == (-340, -380, -8.5, 225.5)
    assert detail.referees == ["Sean Corbin", "Kevin Scott", "John Butler"]
    assert [p["name"] for p in detail.players["away"] if p["min"]] == ["Julius Randle"]
    assert detail.injuries is None and detail.bpi_home_prob is None   # only meaningful before tip-off
    assert (first.home_ml, first.away_ml) == (-380, 300)             # fills a missing moneyline
    assert db.session.get(GameDetail, second.id).summary_checked     # an empty summary is still final

    # Later runs only refresh games that are about to be played.
    calls.clear()
    assert jobs.sync_details(fetch=fake_summary, pause=0) == 0
    upcoming = {g.id for g in Game.query.filter(Game.completed.is_(False))}
    assert set(calls) == upcoming


def test_sync_details_takes_a_pregame_snapshot(season):
    upcoming = Game.query.filter(Game.completed.is_(False)).order_by(Game.start_time).first()
    jobs.sync_details(fetch=lambda event_id, session=None: espn_summary(event_id, pregame=True), pause=0)
    detail = db.session.get(GameDetail, upcoming.id)
    assert detail.injuries["home"] == [{"id": "4432166", "name": "Cade Cunningham", "status": "Out"}]
    assert detail.bpi_home_prob == 0.66 and detail.pregame_at is not None
    assert detail.players is None and not detail.summary_checked

    # Once final, the summary's injury list describes today, not the game: keep the snapshot.
    upcoming.completed, upcoming.state, upcoming.home_score, upcoming.away_score = True, "post", 110, 100
    db.session.commit()
    jobs.sync_details(fetch=lambda event_id, session=None: espn_summary(event_id), pause=0)
    assert detail.injuries["home"][0]["name"] == "Cade Cunningham" and detail.bpi_home_prob == 0.66
    assert detail.players is not None and detail.summary_checked


def test_sync_details_survives_missing_and_failing_summaries(season):
    from patSite.pipeline.espn import FeedError, NotFound
    gone, flaky = Game.query.filter(Game.completed.is_(True)).order_by(Game.start_time).limit(2).all()

    def fake_summary(event_id, session=None):
        if event_id == gone.id:
            raise NotFound("404")
        if event_id == flaky.id:
            raise FeedError("timed out")
        return {}

    jobs.sync_details(fetch=fake_summary, pause=0)
    assert db.session.get(GameDetail, gone.id).summary_checked        # a 404 is permanent: don't ask again
    assert not db.session.get(GameDetail, flaky.id).summary_checked   # a transient failure is retried


def test_predictions_only_for_games_that_have_not_started(season):
    assert jobs.make_predictions() == 12   # TODAY and tomorrow
    preds = Prediction.query.all()
    assert len(preds) == 12
    for p in preds:
        assert not p.game.completed and p.game.game_date >= TODAY
        assert p.pick == (p.game.home_team if p.home_prob >= 0.5 else p.game.away_team)
        assert p.market_home_prob is not None
        assert p.home_prob == p.combined_home_prob          # the line-correction model's estimate
        assert abs(p.home_prob - p.market_home_prob) < 0.15  # which starts from the line
        assert p.bet_side is None                            # no backtest yet, so no bets


def test_a_game_without_a_line_falls_back_to_the_team_strength_model(season):
    unpriced = Game.query.filter(Game.completed.is_(False)).order_by(Game.start_time).first()
    unpriced.home_ml = unpriced.away_ml = None
    detail = db.session.get(GameDetail, unpriced.id)
    detail.close_home_ml = detail.close_away_ml = None
    db.session.commit()
    jobs.make_predictions()
    pred = unpriced.prediction
    assert pred.combined_home_prob is None and pred.market_home_prob is None
    assert 0 < pred.home_prob < 1 and pred.bet_side is None


def _save_gate(is_open):
    gate = {"gate": {"open": is_open}}
    db.session.add(ModelRun(created_at=datetime(2026, 3, 20, 12, 0), metrics={
        "version": jobs.METRICS_VERSION, "correction": {"open": gate, "close": gate}}))
    db.session.commit()


def test_bets_are_flagged_only_while_the_gate_is_open(season, monkeypatch):
    # Pretend the model sees every home team 8 points more likely than the line does.
    monkeypatch.setattr(correction, "predict", lambda fitted, rows: [r["market_prob"] + 0.08 for r in rows])
    _save_gate(False)
    jobs.make_predictions()
    assert Prediction.query.filter(Prediction.bet_side.isnot(None)).count() == 0

    _save_gate(True)
    jobs.make_predictions()
    preds = Prediction.query.all()
    assert any(p.bet_side for p in preds)
    for p in preds:
        if p.home_ml <= model.MAX_ODDS:
            assert (p.bet_side, p.bet_odds) == ("home", p.home_ml)
            assert p.bet_ev == pytest.approx(expected_value(p.combined_home_prob, p.home_ml))
            assert p.bet_ev >= model.MIN_EV
        else:
            assert p.bet_side is None                        # no longshots

    # A run saved in the old format never opens the gate.
    db.session.add(ModelRun(created_at=datetime(2026, 3, 20, 13, 0), metrics={"games": 500, "blend": {}}))
    db.session.commit()
    jobs.make_predictions()
    assert Prediction.query.filter(Prediction.bet_side.isnot(None)).count() == 0


def test_picks_are_graded_once_games_finish(season, monkeypatch):
    jobs.make_predictions()
    finish_games(season, TODAY, monkeypatch)
    assert jobs.grade_predictions() == 6
    graded = Prediction.query.filter_by(graded=True).all()
    assert len(graded) == 6
    for p in graded:
        assert p.correct == (p.pick == p.game.home_team)   # every home team won 112-104
        assert p.profit is None   # no bets without a backtest
    assert jobs.grade_predictions() == 0   # nothing graded twice


def test_backtest_runs_both_models_and_is_saved(app, client, monkeypatch):
    # A bigger synthetic season than the shared fixture, so the result isn't noise.
    today = date(2026, 5, 29)   # season runs Jan 1 - May 30
    by_day = synthetic_season(date(2026, 1, 1), days=150, today=today, games_per_day=12)
    monkeypatch.setattr(jobs, "today_et", lambda: today)
    monkeypatch.setattr(jobs, "utc_now", lambda: datetime(2026, 5, 29, 16, 0))
    jobs.sync_games(fetch=fake_fetch(by_day), pause=0)

    metrics = jobs.run_backtest()
    assert metrics["version"] == jobs.METRICS_VERSION and metrics["live_anchor"] == "close"
    # Team strength drives these results, so the team-strength model must beat a coin flip
    # in both picks and probabilities, and weight team strength positively.
    base = metrics["base"]
    assert base["games"] > 1000 and base["vs_market"]["games"] == base["games"]
    assert base["model"]["accuracy"] > 0.58 and base["model"]["log_loss"] < 0.68
    coefs = base["coefficients"]
    assert coefs["elo_diff"] + coefs["form_diff"] + coefs["season_margin_diff"] > 0
    assert ModelRun.query.one().metrics["base"]["games"] == base["games"]

    # These synthetic lines are built from the true probabilities, so there is nothing for
    # the line-correction model to find: it should land close to the market either way.
    for anchor in ("open", "close"):
        dev = metrics["correction"][anchor]["periods"]["development"]
        assert dev["games"] > 1000 and abs(dev["gain"]) < 0.01
        assert dev["gain_low"] < dev["gain"] < dev["gain_high"]
        assert metrics["correction"][anchor]["gate"]["games"] == correction.GATE_GAMES
        assert {g["group"] for g in metrics["correction"][anchor]["groups"]} == set(signals.GROUPS[anchor])
    assert list(metrics["correction"]["close"]["periods"]) == ["development"]   # nothing after June here

    assert jobs.make_predictions() == 24
    gate_open = metrics["correction"]["close"]["gate"]["open"]
    for p in Prediction.query.all():
        assert p.combined_home_prob is not None
        assert gate_open or p.bet_side is None

    html = client.get("/performance").get_data(as_text=True)
    assert "Late model: against the closing line" in html and "used for the site's picks" in html
    assert ("Bets are being flagged." if gate_open else "No bets are being flagged.") in html
    assert "Schedule and travel" in html and "Team-strength model on its own" in html

    # The report for the command line covers the same ground.
    text = report.format_report(metrics)
    assert "Late model: against the closing line" in text and "| development |" in text
    assert "Betting gate:" in text and "Largest weights:" in text


def test_backtest_through_a_date_ignores_later_games_and_is_not_saved(season):
    cutoff = date(2026, 3, 15)
    metrics = jobs.run_backtest(through=cutoff, save=False)
    assert ModelRun.query.count() == 0
    assert metrics["base"]["end"] <= cutoff.isoformat()
    assert metrics["correction"]["close"]["periods"]["development"]["end"] <= cutoff.isoformat()


def test_backtest_only_trains_on_earlier_days(season, monkeypatch):
    trained_through, predicted = [], []
    real_fit, real_predict = model.fit, model.predict

    def spy_fit(rows):
        trained_through.append(max(r["game_date"] for r in rows))
        return real_fit(rows)

    def spy_predict(clf, rows):
        predicted.append({r["game_date"] for r in rows})
        return real_predict(clf, rows)

    monkeypatch.setattr(model, "fit", spy_fit)
    monkeypatch.setattr(model, "predict", spy_predict)
    jobs.run_backtest()
    assert predicted
    for last_train_day, days in zip(trained_through, predicted):
        assert all(last_train_day < d for d in days)


def test_choose_bet_rules():
    assert model.choose_bet(0.6, None, None) is None
    assert model.choose_bet(0.5, -110, -110) is None              # no edge after the vig
    side, odds, ev = model.choose_bet(0.45, -200, 170)            # model likes the underdog
    assert (side, odds) == ("away", 170) and ev > model.MIN_EV
    assert model.choose_bet(0.6, -700, 500) is None               # away is a longshot, home has no edge
