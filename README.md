# Pat's Gambling Site

Daily NBA moneyline picks from a machine-learning model, with a public track record.

- **Today's picks** (`/`): each game's moneylines, the model's and the market's win
  probabilities, and any value bet.
- **Performance** (`/performance`): every pick graded after the game (record, units,
  ROI, Brier score against the market) plus a walk-forward backtest against the line.

For entertainment only. Picks are model estimates, not guarantees.

## How the model works

Data: schedules, scores, betting lines, referees and box scores from ESPN's public feeds,
**only for games on or after `DATA_START_DATE` (default 2026-01-01)**. Nothing earlier is
stored or used.

The betting line already prices in ordinary team statistics, so the model doesn't try to
out-predict it from scratch. It **starts from the line and learns corrections** from spots
the line might underweight:

- schedule and travel: rest, back-to-backs, games in the last 4 and 7 nights, distance
  flown, time zones crossed, altitude, road-trip length, overtime the night before
- motivation: tanking, nothing left to play for, playoff games
- public money: national-TV games and teams
- the line's own recent misses on each team
- how the spread, total and moneyline disagree, and how the line has moved
- referee crews' history, and missing players (box scores for past games, the injury
  report for upcoming ones)
- the older team-strength model's inputs (Elo, form, season margin)

There are two versions, each limited to what is known at its moment: an **early** one
against the opening line (no game-day news, and the previous day's results held back) and
a **late** one against the closing line (everything). `LIVE_ANCHOR` picks which one makes
the site's picks; the default is the late one.

**Value bets** are flagged only when the model expects at least +3% return at the posted
odds, the odds are no longer than +400, and the model has been more accurate than the
line over its previous 200 test games. Otherwise the site flags nothing.

### Does it beat the line?

Not so far. Tested walk-forward (each day predicted by a model trained only on earlier
days), with the one tuned setting chosen on January to June games and then frozen before
the later games were looked at:

| Model | Jan–Jun 2026 (development) | Oct 21–Nov 24 (holdout, run once) | Nov 25–Dec 3 |
|---|---|---|---|
| Late, vs closing line | +0.0012 (−0.0021 to +0.0044) | −0.0014 (−0.0059 to +0.0028) | −0.0014 (−0.0108 to +0.0052) |
| Early, vs opening line | +0.0003 (−0.0006 to +0.0011) | +0.0008 (−0.0009 to +0.0026) | −0.0016 (−0.0054 to +0.0023) |

Figures are the gain in log loss over the line, with a 90% range; positive would mean the
model was more accurate. Every range includes zero, so there is no evidence of an edge,
and the betting gate is closed. The performance page keeps these numbers current. The
design and its reasoning are in `docs/superpowers/specs/`.

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # then set SECRET_KEY
flask --app wsgi sync-games   # fetch 2026 games and their details (first run takes ~10 minutes)
flask --app wsgi daily        # grade, backtest and make today's picks
flask --app wsgi backtest     # re-run the backtest on what is already stored
flask --app wsgi run          # http://127.0.0.1:5000
pytest
```

Without `DATABASE_URL` the app uses a local SQLite file (`nba.db`). To use the Neon
database instead, run `neon login` then `neon env pull`, which writes `DATABASE_URL` and
`DATABASE_URL_UNPOOLED` to `.env.local` (or `.env` if it exists); the app reads both files.

## Deploy for free

| Piece | Service | Free plan notes |
|---|---|---|
| Web app | [Render](https://render.com) web service | Sleeps after 15 minutes idle; first visit after that takes about a minute |
| Database | [Neon](https://neon.com) Postgres | Doesn't expire (Render's free Postgres is deleted after 30 days) |
| Daily job | GitHub Actions | Free for public repos |

1. **Neon**: this repo is linked to a Neon project (`neon.ts`, plus a local `.neon` file
   that `neon init` writes). Run `npm install`, `neon login`, then `neon deploy`, which
   applies `neon.ts` and pulls the connection strings: `DATABASE_URL` (pooled, for the
   app's queries) and `DATABASE_URL_UNPOOLED` (direct, which the app uses only to create
   its tables, as Neon recommends for schema changes).
2. **GitHub**: add both as repository secrets with the same names
   (Settings → Secrets and variables → Actions). Run the *Daily picks* workflow once by
   hand from the Actions tab to load the 2026 games.
3. **Render**: New → Blueprint, pick this repo. `render.yaml` sets everything up; paste
   the same two values when asked for `DATABASE_URL` and `DATABASE_URL_UNPOOLED`.

The daily workflow runs twice a day (morning and late afternoon Eastern). GitHub pauses
scheduled workflows in public repos after 60 days with no commits; re-enable it from the
Actions tab if that happens.

## Security note

Before October 2026 this repo tracked a `.env` file containing the secret key and database
URL. It is no longer tracked, but it remains in git history, so treat those values as
public: use a new `SECRET_KEY` and a new database password.
