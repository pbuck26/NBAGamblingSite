"""Daily jobs: sync games and their details, grade finished picks, backtest, predict."""
import logging
import time
from datetime import timedelta

import requests
from flask import current_app
from sqlalchemy import func

from patSite import db
from patSite.clock import today_et, utc_now
from patSite.Models import Game, GameDetail, ModelRun, Prediction
from patSite.pipeline import correction, espn, features, model, signals
from patSite.pipeline.odds import profit

log = logging.getLogger(__name__)

METRICS_VERSION = 2   # shape of ModelRun.metrics; the site ignores runs saved in an older shape


def sync_games(start=None, end=None, fetch=espn.fetch_scoreboard, pause=0.2):
    """Upsert games from ESPN, one day at a time, from start (default: just before the
    latest finished game, or DATA_START_DATE on an empty database) through tomorrow."""
    data_start = current_app.config["DATA_START_DATE"]
    if start is None:
        latest = db.session.query(func.max(Game.game_date)).filter(Game.completed.is_(True)).scalar()
        start = max(data_start, latest - timedelta(days=2)) if latest else data_start
    end = end or today_et() + timedelta(days=1)

    count = 0
    session = requests.Session()
    day = max(start, data_start)
    while day <= end:
        for data in espn.parse_scoreboard(fetch(day, session)):
            if data["game_date"] < data_start:
                continue
            _upsert_game(data)
            count += 1
        db.session.commit()
        if day.day == 1 or day == end:
            log.info("Synced through %s: %d games so far", day, count)
        day += timedelta(days=1)
        if pause:
            time.sleep(pause)
    for label, done in (("finished", True), ("upcoming", False)):
        synced = Game.query.filter(Game.completed.is_(done), Game.game_date >= start)
        priced = synced.filter(Game.home_ml.isnot(None)).count()
        log.info("%d of %d %s games since %s have moneylines", priced, synced.count(), label, start)
    return count


def sync_details(fetch=espn.fetch_summary, pause=0.2):
    """Fetch game summaries. A finished game is fetched once, for its opening and closing
    lines, referees and box score. Games about to be played are refreshed on every run, for
    the injury report, referees and ESPN's prediction as they stand before tip-off.
    Returns the number of finished games recorded."""
    data_start = current_app.config["DATA_START_DATE"]
    checked = db.session.query(GameDetail.game_id).filter(GameDetail.summary_checked.is_(True))
    finished = (Game.query.filter(Game.completed.is_(True), Game.game_date >= data_start,
                                  Game.id.notin_(checked))
                .order_by(Game.start_time).all())
    now, today = utc_now(), today_et()
    upcoming = (Game.query.filter(Game.completed.is_(False), Game.state == "pre", Game.start_time > now,
                                  Game.game_date >= today, Game.game_date <= today + timedelta(days=1))
                .order_by(Game.start_time).all())

    recorded = 0
    session = requests.Session()
    for i, game in enumerate(finished + upcoming, 1):
        final = game.completed
        try:
            summary = espn.parse_summary(fetch(game.id, session))
        except espn.NotFound:
            log.warning("No ESPN summary for %s (%s at %s)", game.id, game.away_team, game.home_team)
            summary = None
        except espn.FeedError as exc:
            log.warning("%s; will retry on the next run", exc)
            continue
        detail = _detail(game.id)
        if summary:
            _set(detail, {key: summary[key] for key in espn.LINE_FIELDS + ("referees",)})
            if final:
                _set(detail, {"players": summary["players"]})
                if game.home_ml is None and detail.close_home_ml is not None:
                    game.home_ml, game.away_ml = detail.close_home_ml, detail.close_away_ml
            else:
                _set(detail, {"injuries": summary["injuries"], "bpi_home_prob": summary["bpi_home_prob"],
                              "pregame_at": now})
        if final:
            detail.summary_checked = True
            game.odds_checked = True
            recorded += 1
        if i % 50 == 0:
            db.session.commit()
            log.info("Game details: %d of %d summaries fetched", i, len(finished) + len(upcoming))
        if pause:
            time.sleep(pause)
    db.session.commit()
    if finished or upcoming:
        with_lines = GameDetail.query.filter(GameDetail.close_home_ml.isnot(None)).count()
        log.info("Game details done: %d finished games recorded, %d upcoming refreshed; "
                 "%d games have lines", recorded, len(upcoming), with_lines)
    return recorded


def _upsert_game(data):
    game = db.session.get(Game, data["id"]) or Game(id=data["id"])
    for key, value in data.items():
        # Keep the last known odds if the feed drops them after the game.
        if key == "details" or (key in ("home_ml", "away_ml") and value is None):
            continue
        setattr(game, key, value)
    db.session.add(game)
    if data.get("details"):
        _set(_detail(game.id), data["details"])


def _detail(game_id):
    detail = db.session.get(GameDetail, game_id)
    if detail is None:
        detail = GameDetail(game_id=game_id)
        db.session.add(detail)
        db.session.flush()  # so a second lookup in this transaction finds it
    return detail


def _set(detail, values):
    """Copy known values onto a detail row; a missing value never erases a stored one."""
    for key, value in values.items():
        if value is not None:
            setattr(detail, key, value)


def grade_predictions():
    pending = (Prediction.query.join(Game)
               .filter(Prediction.graded.is_(False), Game.completed.is_(True)).all())
    for pred in pending:
        home_won = pred.game.home_score > pred.game.away_score
        pred.correct = pred.pick == pred.game.winner
        if pred.bet_side:
            pred.profit = profit(pred.bet_odds, (pred.bet_side == "home") == home_won)
        pred.graded = True
    db.session.commit()
    return len(pending)


def _load(through=None):
    """Games since DATA_START_DATE (optionally only through a date) and their details."""
    query = Game.query.filter(Game.game_date >= current_app.config["DATA_START_DATE"])
    if through is not None:
        query = query.filter(Game.game_date <= through)
    games = query.order_by(Game.start_time, Game.id).all()
    return games, {detail.game_id: detail for detail in GameDetail.query.all()}


def make_predictions():
    """Create or refresh picks for games that haven't started. Picks lock at tip-off.

    A game with a line gets the line-correction model's probability; one without gets the
    team-strength model's. A value bet is flagged only from the correction model, and only
    while the latest backtest (run_backtest) says it has been beating the line."""
    anchor = current_app.config["LIVE_ANCHOR"]
    run = ModelRun.query.order_by(ModelRun.created_at.desc(), ModelRun.id.desc()).first()
    gate_open = bool(run and run.metrics.get("version") == METRICS_VERSION
                     and run.metrics["correction"][anchor]["gate"]["open"])

    games, details = _load()
    base_rows = {row["game_id"]: row for row in features.compute(games)}
    train = [base_rows[g.id] for g in games if g.completed and model.eligible(base_rows[g.id])]
    if len(train) < model.MIN_TRAIN_GAMES:
        log.warning("Only %d training games; need %d before making picks", len(train), model.MIN_TRAIN_GAMES)
        return 0
    base_model = model.fit(train)

    rows = {row["game_id"]: row for row in signals.compute(games, details, anchor)}
    finished = correction.usable(rows.values())
    fitted = (correction.fit(finished, anchor, correction.PENALTY[anchor])
              if len(finished) >= correction.MIN_TRAIN else None)

    now, today = utc_now(), today_et()
    upcoming = [g for g in games
                if not g.completed and g.state == "pre" and g.game_date >= today and g.start_time > now
                and model.eligible(base_rows[g.id])]  # same burn-in rule as the backtest
    if not upcoming:
        return 0
    for game, base_prob in zip(upcoming, model.predict(base_model, [base_rows[g.id] for g in upcoming])):
        row = rows[game.id]
        corrected = correction.predict(fitted, [row])[0] if fitted and row["x"] is not None else None
        pred = game.prediction or Prediction(game=game)
        pred.updated_at = now
        pred.home_prob = corrected if corrected is not None else base_prob
        pred.combined_home_prob = corrected
        pred.pick = game.home_team if pred.home_prob >= 0.5 else game.away_team
        pred.home_ml, pred.away_ml = row["home_ml"], row["away_ml"]
        pred.market_home_prob = row["market_prob"]
        bet = (model.choose_bet(corrected, row["home_ml"], row["away_ml"])
               if corrected is not None and gate_open else None)
        pred.bet_side, pred.bet_odds, pred.bet_ev = bet if bet else (None, None, None)
        db.session.add(pred)
    db.session.commit()
    return len(upcoming)


def run_backtest(through=None, save=True):
    """Walk-forward backtest of both models over finished games since DATA_START_DATE.

    Saved for the site unless save is False. through limits it to games up to a date, for
    working on development games without reading later ones."""
    games, details = _load(through)
    base_rows = {row["game_id"]: row for row in features.compute(games)}
    finished = [base_rows[g.id] for g in games if g.completed and model.eligible(base_rows[g.id])]
    base = model.backtest(finished)
    if len(finished) >= model.MIN_TRAIN_GAMES:
        base["coefficients"] = model.coefficients(model.fit(finished))
    metrics = {
        "version": METRICS_VERSION,
        "data_start": current_app.config["DATA_START_DATE"].isoformat(),
        "live_anchor": current_app.config["LIVE_ANCHOR"],
        "min_ev": model.MIN_EV,
        "base": base,
        "correction": {anchor: correction.evaluate(signals.compute(games, details, anchor), anchor)
                       for anchor in ("open", "close")},
    }
    if save:
        db.session.add(ModelRun(created_at=utc_now(), metrics=metrics))
        db.session.commit()
    return metrics
