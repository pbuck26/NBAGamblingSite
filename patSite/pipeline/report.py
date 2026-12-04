"""Plain-text (markdown) backtest report for the command line and GitHub job summaries."""

ANCHOR_TITLES = {"open": "Early model: against the opening line",
                 "close": "Late model: against the closing line"}


def format_report(metrics):
    lines = []
    base = metrics.get("base") or {}
    if base.get("games"):
        lines += [f"### Team-strength model: {base['start']} to {base['end']}",
                  f"{base['games']} games; home teams won {base['home_win_rate']:.1%}.", "",
                  "| | Accuracy | Log loss | Brier |", "|---|---|---|---|"]
        rows = [("Team-strength model", base["model"]), ("Elo only", base["elo_only"])]
        if base.get("vs_market"):
            rows.append((f"Market, on {base['vs_market']['games']} games with lines", base["vs_market"]["market"]))
        lines += [f"| {name} | {s['accuracy']:.1%} | {s['log_loss']:.4f} | {s['brier']:.4f} |" for name, s in rows]
    else:
        lines.append("Not enough games since the data start date to backtest yet.")

    for anchor, model in (metrics.get("correction") or {}).items():
        lines += ["", f"### {ANCHOR_TITLES[anchor]}",
                  f"{model['inputs']} inputs, penalty {model['penalty']}, {model['trained_on']} games with lines."]
        if not model["periods"]:
            lines.append("Not enough games with lines for out-of-sample predictions yet.")
            continue
        lines += ["", "| Period | Games | Market log loss | Model log loss | Gain (90% range) | Chance model is better |",
                  "|---|---|---|---|---|---|"]
        for name, p in model["periods"].items():
            lines.append(f"| {name} | {p['games']} | {p['market']['log_loss']:.4f} | {p['model']['log_loss']:.4f} "
                         f"| {p['gain']:+.4f} ({p['gain_low']:+.4f} to {p['gain_high']:+.4f}) | {p['chance_better']:.0%} |")
        lines += ["", f"Bets at {model['min_ev']:.0%}+ expected return, 1 unit each "
                      "(gated = only while the model had beaten the line over its previous 200 games):", "",
                  "| Period | Rule | Bets | Won | Units | Return | Return at close | Line value | Beat close |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for name, p in model["periods"].items():
            for label, b in (("all", p["bets"]), ("gated", p["gated_bets"])):
                lines.append(f"| {name} | {label} | {b['bets']} | {b['wins']} | {b['units']:+.2f} | {_pct(b['roi'])} "
                             f"| {_pct(b['roi_at_close'])} | {_pct(b['clv'], 2)} | {_pct(b['beat_close'], 0, False)} |")
        gate = model["gate"]
        if "model_log_loss" in gate:
            lines += ["", f"Betting gate: {'OPEN' if gate['open'] else 'closed'} (last {gate['games']} games: "
                          f"model {gate['model_log_loss']:.4f}, market {gate['market_log_loss']:.4f})."]
        else:
            lines += ["", f"Betting gate: closed ({gate['games']} of {gate['needed']} games needed)."]
        if model["groups"]:
            lines += ["", "Input groups on their own, development games (gain over the market, 90% range): "
                      + "; ".join(f"{g['group']} {g['gain']:+.4f} ({g['gain_low']:+.4f} to {g['gain_high']:+.4f})"
                                  for g in model["groups"])]
        if model["weights"]:
            lines += ["", "Largest weights: " + ", ".join(f"{w['input']} {w['weight']:+.3f}" for w in model["weights"][:9])]
    return "\n".join(lines)


def _pct(value, digits=1, signed=True):
    if value is None:
        return "–"
    return f"{value:+.{digits}%}" if signed else f"{value:.{digits}%}"
