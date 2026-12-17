"""Strict chronological (walk-forward) backtesting engine with zero data leakage."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from config import DEFAULT_MODEL_WEIGHTS
from risk_controls import calc_risk_adjusted_kelly_from_ev
from models import (
    DixonColesPoisson,
    EloRatingSystem,
    MultinomialLogReg,
    TeamStateTracker,
    ah_settle_profit,
    calc_kelly,
    devig_odds,
    eval_asian_handicap,
)


def run_walkforward_backtest(
    df: pd.DataFrame,
    market: str = "1X2",
    min_ev: float = 0.04,
    min_odds: float = 1.40,
    max_odds: float = 4.50,
    staking: str = "flat",
    kelly_fraction: float = 0.25,
    initial_bankroll: float = 100.0,
    warmup_matches: int = 120,
    refit_every: int = 25,
    weights: dict[str, float] | None = None,
    season_filter: str = "ALL",
) -> dict[str, Any]:
    """Run strictly causal walk-forward backtest against real historical bookmaker odds."""
    eff_warmup = min(warmup_matches, max(30, len(df) // 4))
    if df.empty or len(df) <= eff_warmup + 10:
        return {
            "ok": False,
            "error": f"歷史比賽場數不足（目前 {len(df)} 場，至少需要 {eff_warmup + 10} 場）",
        }
    warmup_matches = eff_warmup

    df = df.sort_values(["Date", "HomeTeam"]).reset_index(drop=True)
    w = weights or dict(DEFAULT_MODEL_WEIGHTS)

    elo = EloRatingSystem()
    tracker = TeamStateTracker()
    poisson = DixonColesPoisson()
    ml = MultinomialLogReg(l2_reg=0.35, epochs=220)

    X_hist: list[np.ndarray] = []
    y_hist: list[int] = []
    label_map = {"H": 0, "D": 1, "A": 2}

    bankroll = float(initial_bankroll)
    peak_bankroll = bankroll
    max_drawdown_pct = 0.0
    total_staked = 0.0
    total_profit = 0.0

    bets: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = []

    # Calibration trackers (1X2)
    eval_n = 0
    model_brier_sum = 0.0
    book_brier_sum = 0.0
    model_logloss_sum = 0.0
    book_logloss_sum = 0.0
    model_correct = 0
    book_correct = 0

    last_refit_idx = -999

    for idx, row in enumerate(df.itertuples(index=False)):
        season_str = str(getattr(row, "Season", ""))
        elo_h = elo.get(row.HomeTeam)
        elo_a = elo.get(row.AwayTeam)
        feat = tracker.extract_features(row.HomeTeam, row.AwayTeam, elo_h, elo_a, row.Date)

        # Periodically refit Poisson & ML strictly on past matches (0..idx-1)
        if idx >= warmup_matches and (idx - last_refit_idx) >= refit_every:
            past_df = df.iloc[:idx]
            poisson.fit(past_df, ref_date=row.Date)
            if len(X_hist) >= 60:
                ml.fit(np.vstack(X_hist), np.array(y_hist, dtype=int))
            last_refit_idx = idx

        # Evaluate prediction if past warmup & matches season filter
        in_scope = idx >= warmup_matches and (season_filter == "ALL" or season_str == season_filter)
        if in_scope:
            p_elo = elo.predict_1x2(row.HomeTeam, row.AwayTeam)
            h_sum = tracker.get_team_summary(row.HomeTeam)
            a_sum = tracker.get_team_summary(row.AwayTeam)
            poi_res = poisson.predict(row.HomeTeam, row.AwayTeam, home_recent=h_sum, away_recent=a_sum)
            p_poi = poi_res["probs"]
            p_ml = ml.predict_1x2(feat)

            w_p = w.get("poisson", 0.45)
            w_e = w.get("elo", 0.25)
            w_m = w.get("ml", 0.30) if ml.is_fitted else 0.0
            w_tot = max(1e-6, w_p + w_e + w_m)
            ens = {
                k: (w_p * p_poi[k] + w_e * p_elo[k] + w_m * p_ml[k]) / w_tot
                for k in ("H", "D", "A")
            }

            oh = getattr(row, "OddsH", np.nan)
            od = getattr(row, "OddsD", np.nan)
            oa = getattr(row, "OddsA", np.nan)
            oo25 = getattr(row, "OddsO25", np.nan)
            ou25 = getattr(row, "OddsU25", np.nan)
            ahl = getattr(row, "AHLine", np.nan)
            oahh = getattr(row, "OddsAHH", np.nan)
            oaha = getattr(row, "OddsAHA", np.nan)

            oh_v = float(oh) if pd.notna(oh) and oh > 1.0 else None
            od_v = float(od) if pd.notna(od) and od > 1.0 else None
            oa_v = float(oa) if pd.notna(oa) and oa > 1.0 else None
            oo25_v = float(oo25) if pd.notna(oo25) and oo25 > 1.0 else None
            ou25_v = float(ou25) if pd.notna(ou25) and ou25 > 1.0 else None
            ahl_v = float(ahl) if pd.notna(ahl) and -5.0 <= float(ahl) <= 5.0 else None
            oahh_v = float(oahh) if pd.notna(oahh) and oahh > 1.0 else None
            oaha_v = float(oaha) if pd.notna(oaha) and oaha > 1.0 else None

            # Calibration benchmark vs de-vigged bookmaker odds
            if oh_v and od_v and oa_v and row.FTR in ("H", "D", "A"):
                fair_b = devig_odds([oh_v, od_v, oa_v])
                if fair_b[0] is not None:
                    actual_vec = [
                        1.0 if row.FTR == "H" else 0.0,
                        1.0 if row.FTR == "D" else 0.0,
                        1.0 if row.FTR == "A" else 0.0,
                    ]
                    m_vec = [ens["H"], ens["D"], ens["A"]]
                    b_vec = [fair_b[0], fair_b[1], fair_b[2]]

                    model_brier_sum += sum((m_vec[k] - actual_vec[k]) ** 2 for k in range(3))
                    book_brier_sum += sum((b_vec[k] - actual_vec[k]) ** 2 for k in range(3))

                    act_i = label_map[row.FTR]
                    model_logloss_sum += -math.log(max(1e-6, m_vec[act_i]))
                    book_logloss_sum += -math.log(max(1e-6, b_vec[act_i]))

                    if int(np.argmax(m_vec)) == act_i:
                        model_correct += 1
                    if int(np.argmax(b_vec)) == act_i:
                        book_correct += 1
                    eval_n += 1

            # Build candidate bets for this match: (mtype, sel, prob, odd, ev, profit_per_1u, outcome_code)
            candidates: list[tuple[str, str, float, float, float, float, str]] = []
            hg_i, ag_i = int(row.FTHG), int(row.FTAG)
            tot_goals = hg_i + ag_i

            if market in ("1X2", "ALL"):
                for sel, prob, odd, won in [
                    ("H", ens["H"], oh_v, row.FTR == "H"),
                    ("D", ens["D"], od_v, row.FTR == "D"),
                    ("A", ens["A"], oa_v, row.FTR == "A"),
                ]:
                    if odd is not None and min_odds <= odd <= max_odds:
                        ev = prob * odd - 1.0
                        prof_1u = (odd - 1.0) if won else -1.0
                        candidates.append(("1X2", sel, prob, odd, ev, prof_1u, "W" if won else "L"))

            if market in ("OU25", "ALL"):
                fair_ou = devig_odds([oo25_v, ou25_v])
                for sel, raw_prob, fair_mkt, odd, won in [
                    ("O25", poi_res["over_25"], fair_ou[0], oo25_v, tot_goals >= 3),
                    ("U25", poi_res["under_25"], fair_ou[1], ou25_v, tot_goals <= 2),
                ]:
                    if odd is not None and min_odds <= odd <= max_odds:
                        # 50% Model + 50% Market De-Vigged Implied Probability Blending
                        prob = (0.50 * raw_prob + 0.50 * fair_mkt) if fair_mkt is not None else raw_prob
                        ev = prob * odd - 1.0
                        prof_1u = (odd - 1.0) if won else -1.0
                        candidates.append(("OU25", sel, prob, odd, ev, prof_1u, "W" if won else "L"))

            if market in ("AH", "ALL") and ahl_v is not None:
                raw_mat = poi_res["raw_matrix"]
                for side, sel_lbl, odd, gd_val, eff_ln in [
                    ("H", f"主 {ahl_v:+g}", oahh_v, hg_i - ag_i, ahl_v),
                    ("A", f"客 {-ahl_v:+g}", oaha_v, ag_i - hg_i, -ahl_v),
                ]:
                    if odd is not None and min_odds <= odd <= max_odds:
                        ah_ev = eval_asian_handicap(raw_mat, ahl_v, side=side, odds=odd)
                        ev = ah_ev["ev"]
                        if ev is not None:
                            prof_1u, out_code = ah_settle_profit(gd_val, eff_ln, odd)
                            candidates.append(("AH", sel_lbl, ah_ev["eff_prob"], odd, ev, prof_1u, out_code))

            # Take at most the single best EV selection per match to avoid correlated bets
            best_cand = None
            best_ev = min_ev
            for cand in candidates:
                if cand[4] >= best_ev:
                    best_ev = cand[4]
                    best_cand = cand

            if best_cand is not None and bankroll > 0.5:
                mtype, sel, prob, odd, ev, prof_1u, out_code = best_cand
                if staking == "kelly":
                    frac, _, _ = calc_risk_adjusted_kelly_from_ev(
                        ev=ev,
                        odds=odd,
                        fraction=kelly_fraction,
                    )
                    stake = max(0.0, bankroll * frac)
                else:
                    stake = 1.0  # flat 1 unit

                if stake > 0:
                    profit = stake * prof_1u
                    won_bool = profit > 0
                    bankroll += profit
                    total_staked += stake
                    total_profit += profit

                    if bankroll > peak_bankroll:
                        peak_bankroll = bankroll
                    dd = ((peak_bankroll - bankroll) / peak_bankroll) * 100.0 if peak_bankroll > 0 else 0.0
                    if dd > max_drawdown_pct:
                        max_drawdown_pct = dd

                    dt_str = row.Date.strftime("%Y-%m-%d") if pd.notna(row.Date) else ""
                    bets.append(
                        {
                            "date": dt_str,
                            "season": season_str,
                            "home": row.HomeTeam,
                            "away": row.AwayTeam,
                            "score": f"{hg_i}-{ag_i}",
                            "market": mtype,
                            "selection": sel,
                            "model_prob": round(prob, 4),
                            "odds": round(odd, 2),
                            "ev": round(ev, 4),
                            "stake": round(stake, 2),
                            "won": won_bool,
                            "outcome": out_code,
                            "profit": round(profit, 2),
                            "bankroll": round(bankroll, 2),
                        }
                    )
                    equity_curve.append(
                        {
                            "bet_no": len(bets),
                            "date": dt_str,
                            "bankroll": round(bankroll, 2),
                            "cum_profit": round(total_profit, 2),
                        }
                    )

        # Update causal state AFTER match outcome is observed
        if idx >= 30 and row.FTR in label_map:
            X_hist.append(feat)
            y_hist.append(label_map[row.FTR])

        dt_str = row.Date.strftime("%Y-%m-%d") if pd.notna(row.Date) else ""
        elo.update(
            row.HomeTeam,
            row.AwayTeam,
            int(row.FTHG),
            int(row.FTAG),
            date_str=dt_str,
            season=season_str,
        )
        tracker.record_match(row)

    total_bets = len(bets)
    wins = sum(1 for b in bets if b["won"])
    win_rate = (wins / total_bets * 100.0) if total_bets > 0 else 0.0
    roi = (total_profit / total_staked * 100.0) if total_staked > 0 else 0.0
    avg_odds = (sum(b["odds"] for b in bets) / total_bets) if total_bets > 0 else 0.0

    # Downsample equity curve if very long so frontend renders smoothly
    if len(equity_curve) > 240:
        step = max(1, len(equity_curve) // 240)
        sampled_curve = equity_curve[::step]
        if sampled_curve[-1] != equity_curve[-1]:
            sampled_curve.append(equity_curve[-1])
    else:
        sampled_curve = equity_curve

    return {
        "ok": True,
        "summary": {
            "evaluated_matches": eval_n,
            "total_bets": total_bets,
            "wins": wins,
            "losses": total_bets - wins,
            "win_rate_pct": round(win_rate, 2),
            "avg_odds": round(avg_odds, 2),
            "total_staked": round(total_staked, 2),
            "net_profit": round(total_profit, 2),
            "roi_pct": round(roi, 2),
            "initial_bankroll": round(initial_bankroll, 2),
            "final_bankroll": round(bankroll, 2),
            "max_drawdown_pct": round(max_drawdown_pct, 2),
            "model_brier": round(model_brier_sum / eval_n, 4) if eval_n > 0 else None,
            "book_brier": round(book_brier_sum / eval_n, 4) if eval_n > 0 else None,
            "model_logloss": round(model_logloss_sum / eval_n, 4) if eval_n > 0 else None,
            "book_logloss": round(book_logloss_sum / eval_n, 4) if eval_n > 0 else None,
            "model_acc_pct": round(model_correct / eval_n * 100.0, 2) if eval_n > 0 else None,
            "book_acc_pct": round(book_correct / eval_n * 100.0, 2) if eval_n > 0 else None,
        },
        "equity_curve": sampled_curve,
        "recent_bets": list(reversed(bets[-150:])),
    }
