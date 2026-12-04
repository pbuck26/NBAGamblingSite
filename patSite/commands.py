import click
import logging
from datetime import date
from .Models import db
from flask import Blueprint

commands_bp= Blueprint('commands', __name__, cli_group=None)

# Pipeline modules import numpy/scikit-learn, so they're imported inside the
# commands to keep them out of the web workers.

def show_pipeline_logs():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')

@commands_bp.cli.command('create_db')
def create_db():
    """Creates database"""
    db.create_all()

@commands_bp.cli.command('drop_db')
def drop_db():
    """Drop / Clean database - DANGER ACTION"""
    db.drop_all()

@commands_bp.cli.command('sync-games')
@click.option('--start', type=date.fromisoformat, help='First date to fetch (YYYY-MM-DD).')
def sync_games(start):
    """Fetch games and odds from ESPN into the database."""
    show_pipeline_logs()
    from patSite.pipeline import jobs
    click.echo(f"Synced {jobs.sync_games(start=start)} games")
    click.echo(f"Recorded details for {jobs.sync_details()} finished games")

@commands_bp.cli.command('daily')
def daily():
    """Sync games, grade finished picks, update the backtest, and make upcoming picks."""
    show_pipeline_logs()
    from patSite.pipeline import jobs, report
    click.echo(f"Synced {jobs.sync_games()} games")
    click.echo(f"Recorded details for {jobs.sync_details()} finished games")
    click.echo(f"Graded {jobs.grade_predictions()} picks")
    metrics = jobs.run_backtest()  # before predicting: picks use its market-blend weights
    click.echo(f"Predicted {jobs.make_predictions()} upcoming games")
    click.echo(report.format_report(metrics))

@commands_bp.cli.command('backtest')
@click.option('--report', 'report_path', type=click.Path(dir_okay=False), help='Also append the report to this file.')
@click.option('--through', type=date.fromisoformat,
              help='Only use games up to this date, and do not save the result for the site.')
def backtest(report_path, through):
    """Re-run the walk-forward backtest on games already in the database."""
    from patSite.pipeline import jobs, report
    metrics = jobs.run_backtest(through=through, save=through is None)
    text = report.format_report(metrics)
    click.echo(text)
    if report_path:
        with open(report_path, 'a') as f:
            f.write(text + '\n')

@commands_bp.cli.command('tune-correction')
def tune_correction():
    """Show how each ridge penalty does on development games (later games are never loaded)."""
    from datetime import timedelta
    from patSite.pipeline import correction, jobs, signals
    games, details = jobs._load(through=correction.HOLDOUT_START - timedelta(days=1))
    for anchor in ('open', 'close'):
        table = correction.tune(signals.compute(games, details, anchor), anchor)
        click.echo(f"{anchor}: best penalty {correction.best_penalty(table) if table else None}")
        for row in table:
            click.echo(f"  penalty {row['penalty']:>5}: {row['games']} games, model {row['model_log_loss']:.5f}, "
                       f"market {row['market_log_loss']:.5f}, gain {row['gain']:+.5f}")
