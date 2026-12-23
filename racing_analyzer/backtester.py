"""Strict Chronological (Walk-Forward) Backtester for HKJC Racing Quant Model."""

from __future__ import annotations

import argparse
import math
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from data_fetcher import load_recent_results
from models import (
    DEFAULT_BETA,
    analyze_race,
    blend_with_market_odds,
    build_history_stats,
)


def _parse_iso_date(date_str: str) -> datetime | None:
    try:
        return datetime.strptime(date_str[:10], "%Y-%m-%d")
    except Exception:
        return None


def _reconstruct_pre_race_runners(
    race_rows: list[dict[str, Any]],
    race_date_dt: datetime | None,
    horse_history: dict[str, list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], dict[int, float], dict[int, int]]:
    """
    Build pre-race runner dicts using ONLY information available strictly before race day.
    Returns (runners, win_odds_map, actual_place_map).
    """
    runners: list[dict[str, Any]] = []
    odds_map: dict[int, float] = {}
    place_map: dict[int, int] = {}

    for idx, row in enumerate(race_rows, start=1):
        hno = int(row.get("horse_no") or idx)
        b_no = row.get("brand_no") or ""
        h_name = row.get("horse_name") or f"Horse_{idx}"
        hist = horse_history.get(b_no) or horse_history.get(h_name) or []

        # Build last6 strictly from prior starts (most recent first)
        last6 = [str(x["place"]) for x in reversed(hist[-6:]) if x.get("place")]
        days_since: int | None = None
        if hist and race_date_dt:
            last_dt = _parse_iso_date(hist[-1].get("date", ""))
            if last_dt:
                days_since = max(1, (race_date_dt - last_dt).days)

        eff_w = row.get("actual_weight") or 125
        runners.append(
            {
                "horse_no": hno,
                "horse_name": h_name,
                "brand_no": b_no,
                "draw": int(row.get("draw") or idx),
                "weight": eff_w,
                "effective_weight": eff_w,
                "jockey": row.get("jockey") or "",
                "jockey_raw": row.get("jockey") or "",
                "claim": 0,
                "trainer": row.get("trainer") or "",
                "rating": None,
                "rating_change": 0,
                "body_weight": row.get("body_weight"),
                "body_weight_change": 0,
                "last6_raw": "/".join(last6),
                "last6": last6,
                "best_time": None,
                "best_time_sec": None,
                "age": None,
                "season_stakes": 0,
                "days_since_last": days_since,
                "gear": "",
                "import_type": "",
            }
        )
        if row.get("win_odds") and float(row["win_odds"]) > 1.0:
            odds_map[hno] = float(row["win_odds"])
        place_map[hno] = int(row.get("place") or 99)

    return runners, odds_map, place_map


def run_walkforward_backtest(
    recent_results: list[dict[str, Any]],
    warmup_meetings: int | None = None,
    beta: float = DEFAULT_BETA,
    model_weight: float = 0.35,
    min_ev: float = 0.05,
    min_odds: float = 2.0,
    max_odds: float = 20.0,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    Run strictly causal Walk-Forward backtest across chronological HKJC meetings.
    All history stats (jockey, trainer, horse form/style/odds) are built ONLY from
    meetings strictly prior to each race day.
    """
    if not recent_results:
        return {"ok": False, "error": "沒有歷史賽果數據可供回測。"}

    # Group records chronologically by meeting date -> race_no
    by_date: dict[str, dict[int, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for rec in recent_results:
        d = rec.get("date")
        rno = rec.get("race_no")
        if d and rno:
            by_date[d][int(rno)].append(rec)

    dates = sorted(by_date.keys())
    eff_warmup = warmup_meetings if warmup_meetings is not None else max(1, min(3, len(dates) // 3))
    if len(dates) <= eff_warmup:
        return {
            "ok": False,
            "error": f"歷史賽馬日不足（目前 {len(dates)} 個賽日，至少需要 {eff_warmup + 1} 個賽日）。",
        }

    past_results: list[dict[str, Any]] = []
    horse_history: dict[str, list[dict[str, Any]]] = defaultdict(list)

    races_evaluated = 0
    runners_evaluated = 0
    top1_wins = 0
    top1_places = 0
    top3_winner_hits = 0
    banker_3legs_q_hits = 0
    banker_3legs_qp_hits = 0

    # Calibration accumulators (per-race winner log-loss & per-runner Brier score)
    uniform_ll = 0.0
    model_ll = 0.0
    market_ll = 0.0
    blended_ll = 0.0

    uniform_brier = 0.0
    model_brier = 0.0
    market_brier = 0.0
    blended_brier = 0.0

    # Calibration buckets for pure model win probabilities
    cal_buckets = [
        {"label": "< 5%", "lo": 0.0, "hi": 0.05, "n": 0, "pred_sum": 0.0, "win_sum": 0},
        {"label": "5% - 10%", "lo": 0.05, "hi": 0.10, "n": 0, "pred_sum": 0.0, "win_sum": 0},
        {"label": "10% - 15%", "lo": 0.10, "hi": 0.15, "n": 0, "pred_sum": 0.0, "win_sum": 0},
        {"label": "15% - 22%", "lo": 0.15, "hi": 0.22, "n": 0, "pred_sum": 0.0, "win_sum": 0},
        {"label": ">= 22%", "lo": 0.22, "hi": 1.01, "n": 0, "pred_sum": 0.0, "win_sum": 0},
    ]

    # Simulated flat-stake & 1/4-Kelly betting on positive-EV blended picks
    bets: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = []
    flat_staked = 0.0
    flat_profit = 0.0
    flat_wins = 0
    kelly_bankroll = 100.0
    kelly_peak = 100.0
    kelly_max_dd = 0.0

    for d_idx, date_str in enumerate(dates):
        day_races = by_date[date_str]

        if d_idx >= eff_warmup:
            hist_stats = build_history_stats(past_results)
            race_dt = _parse_iso_date(date_str)

            for rno in sorted(day_races.keys()):
                rows = day_races[rno]
                if len(rows) < 5:
                    continue
                sample = rows[0]
                runners, odds_map, place_map = _reconstruct_pre_race_runners(rows, race_dt, horse_history)

                pseudo_race = {
                    "race_no": rno,
                    "race_name": f"{date_str} R{rno}",
                    "date": date_str,
                    "venue": "跑馬地" if sample.get("venue_code") == "HV" else ("沙田" if sample.get("venue_code") == "ST" else "香港"),
                    "venue_code": sample.get("venue_code") or "HK",
                    "surface": sample.get("surface") or "草地",
                    "track": sample.get("track") or "草地",
                    "going": sample.get("going") or "",
                    "distance": int(sample.get("distance") or 1200),
                    "race_class": sample.get("race_class") or "",
                    "rating_band": sample.get("rating_band") or "",
                    "runners": runners,
                }
                analyzed = analyze_race(pseudo_race, hist_stats, weights=weights, beta=beta)
                ranked = analyzed.get("runners", [])
                if not ranked:
                    continue

                n = len(ranked)
                place_spots = 3 if n >= 8 else 2
                winners = {hno for hno, p in place_map.items() if p == 1}
                top2_set = {hno for hno, p in place_map.items() if p <= 2}
                top3_set = {hno for hno, p in place_map.items() if p <= place_spots}
                if not winners:
                    continue

                races_evaluated += 1
                runners_evaluated += n

                # Pure model hit rates
                top1_hno = ranked[0]["horse_no"]
                top3_hnos = {r["horse_no"] for r in ranked[:3]}
                legs3_hnos = {r["horse_no"] for r in ranked[1:4]}

                if top1_hno in winners:
                    top1_wins += 1
                if top1_hno in top3_set:
                    top1_places += 1
                if winners & top3_hnos:
                    top3_winner_hits += 1
                if top1_hno in top2_set and (legs3_hnos & top2_set):
                    banker_3legs_q_hits += 1
                if top1_hno in top3_set and (legs3_hnos & top3_set):
                    banker_3legs_qp_hits += 1

                # Blend with official market odds (simulating pre-post live odds check)
                blended_map = blend_with_market_odds(ranked, odds_map, model_weight=model_weight)
                # Normalize market & blended probs across the field for proper scoring rules
                raw_mkt = {r["horse_no"]: blended_map[r["horse_no"]]["mkt_prob"] if r["horse_no"] in blended_map else (1.0 / n) for r in ranked}
                sum_mkt = sum(raw_mkt.values()) or 1.0
                mkt_probs = {k: v / sum_mkt for k, v in raw_mkt.items()}

                raw_bld = {r["horse_no"]: blended_map[r["horse_no"]]["blended_prob"] if r["horse_no"] in blended_map else r["win_prob"] for r in ranked}
                sum_bld = sum(raw_bld.values()) or 1.0
                bld_probs = {k: v / sum_bld for k, v in raw_bld.items()}

                for r in ranked:
                    hno = r["horse_no"]
                    y = 1.0 if hno in winners else 0.0
                    p_uni = 1.0 / n
                    p_mod = max(1e-6, float(r["win_prob"]))
                    p_mkt = max(1e-6, mkt_probs[hno])
                    p_bld = max(1e-6, bld_probs[hno])

                    uniform_brier += (p_uni - y) ** 2
                    model_brier += (p_mod - y) ** 2
                    market_brier += (p_mkt - y) ** 2
                    blended_brier += (p_bld - y) ** 2

                    if y > 0.5:
                        uniform_ll += -math.log(p_uni)
                        model_ll += -math.log(p_mod)
                        market_ll += -math.log(p_mkt)
                        blended_ll += -math.log(p_bld)

                    for bkt in cal_buckets:
                        if bkt["lo"] <= p_mod < bkt["hi"]:
                            bkt["n"] += 1
                            bkt["pred_sum"] += p_mod
                            bkt["win_sum"] += int(y)
                            break

                    # Simulated Value Bet (Blended EV >= min_ev within odds guardrails)
                    bm = blended_map.get(hno)
                    if bm and bm["ev"] >= min_ev and min_odds <= bm["odd"] <= max_odds:
                        odd = bm["odd"]
                        won = hno in winners
                        pnl = (odd - 1.0) if won else -1.0
                        flat_staked += 1.0
                        flat_profit += pnl
                        if won:
                            flat_wins += 1

                        # 1/4 Kelly staking (capped at 4% of bankroll)
                        k_frac = min(0.04, max(0.0, (bm["ev"] / max(0.1, odd - 1.0)) * 0.25))
                        k_stake = kelly_bankroll * k_frac
                        kelly_bankroll += k_stake * pnl
                        kelly_peak = max(kelly_peak, kelly_bankroll)
                        dd = (kelly_peak - kelly_bankroll) / max(1e-9, kelly_peak) * 100.0
                        kelly_max_dd = max(kelly_max_dd, dd)

                        bets.append(
                            {
                                "date": date_str,
                                "race_no": rno,
                                "horse_name": r["horse_name"],
                                "odd": odd,
                                "model_prob": round(p_mod, 4),
                                "blended_prob": bm["blended_prob"],
                                "ev": bm["ev"],
                                "place": place_map.get(hno),
                                "won": won,
                                "profit": round(pnl, 2),
                            }
                        )

            equity_curve.append(
                {
                    "date": date_str,
                    "flat_profit": round(flat_profit, 2),
                    "kelly_bankroll": round(kelly_bankroll, 2),
                    "bets_cum": len(bets),
                }
            )

        # Strictly AFTER evaluating date_str, append its results to history buffers
        for rno in sorted(day_races.keys()):
            for rec in day_races[rno]:
                past_results.append(rec)
                seen_k: set[str] = set()
                for key in (rec.get("brand_no"), rec.get("horse_name")):
                    if key and key not in seen_k:
                        seen_k.add(key)
                        horse_history[key].append(rec)

    if races_evaluated == 0:
        return {"ok": False, "error": "回測區間內沒有有效場次。"}

    cal_table = []
    for bkt in cal_buckets:
        if bkt["n"] > 0:
            cal_table.append(
                {
                    "bucket": bkt["label"],
                    "starts": bkt["n"],
                    "pred_win_pct": round((bkt["pred_sum"] / bkt["n"]) * 100.0, 2),
                    "actual_win_pct": round((bkt["win_sum"] / bkt["n"]) * 100.0, 2),
                }
            )

    flat_roi = (flat_profit / flat_staked * 100.0) if flat_staked > 0 else 0.0
    kelly_roi = kelly_bankroll - 100.0

    return {
        "ok": True,
        "config": {
            "total_meetings": len(dates),
            "warmup_meetings": eff_warmup,
            "eval_meetings": len(dates) - eff_warmup,
            "eval_dates": dates[eff_warmup:],
            "beta": beta,
            "model_weight": model_weight,
            "min_ev": min_ev,
            "odds_range": [min_odds, max_odds],
        },
        "summary": {
            "races_evaluated": races_evaluated,
            "runners_evaluated": runners_evaluated,
            "top1_win_rate": round(top1_wins / races_evaluated, 4),
            "top1_place_rate": round(top1_places / races_evaluated, 4),
            "top3_winner_rate": round(top3_winner_hits / races_evaluated, 4),
            "banker_3legs_q_rate": round(banker_3legs_q_hits / races_evaluated, 4),
            "banker_3legs_qp_rate": round(banker_3legs_qp_hits / races_evaluated, 4),
        },
        "calibration": {
            "uniform_logloss": round(uniform_ll / races_evaluated, 4),
            "model_logloss": round(model_ll / races_evaluated, 4),
            "market_logloss": round(market_ll / races_evaluated, 4),
            "blended_logloss": round(blended_ll / races_evaluated, 4),
            "uniform_brier": round(uniform_brier / runners_evaluated, 5),
            "model_brier": round(model_brier / runners_evaluated, 5),
            "market_brier": round(market_brier / runners_evaluated, 5),
            "blended_brier": round(blended_brier / runners_evaluated, 5),
            "buckets": cal_table,
        },
        "value_betting": {
            "total_bets": len(bets),
            "wins": flat_wins,
            "win_rate": round(flat_wins / len(bets), 4) if bets else 0.0,
            "flat_profit": round(flat_profit, 2),
            "flat_roi_pct": round(flat_roi, 2),
            "kelly_final_bankroll": round(kelly_bankroll, 2),
            "kelly_roi_pct": round(kelly_roi, 2),
            "kelly_max_drawdown_pct": round(kelly_max_dd, 2),
            "equity_curve": equity_curve,
            "recent_bets": bets[-15:],
        },
    }


def calibrate_beta_walkforward(
    recent_results: list[dict[str, Any]],
    betas: tuple[float, ...] = (0.04, 0.06, 0.075, 0.085, 0.095, 0.11, 0.13),
) -> list[dict[str, Any]]:
    """Sweep Softmax temperature beta strictly out-of-sample to inspect calibration."""
    out = []
    for b in betas:
        res = run_walkforward_backtest(recent_results, beta=b)
        if res.get("ok"):
            cal = res["calibration"]
            vb = res["value_betting"]
            out.append(
                {
                    "beta": b,
                    "model_logloss": cal["model_logloss"],
                    "model_brier": cal["model_brier"],
                    "blended_logloss": cal["blended_logloss"],
                    "flat_roi_pct": vb["flat_roi_pct"],
                    "total_bets": vb["total_bets"],
                }
            )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-Forward Backtester for HKJC Racing Quant")
    parser.add_argument("--beta", type=float, default=DEFAULT_BETA, help="Softmax temperature beta")
    parser.add_argument("--model-weight", type=float, default=0.35, help="Model weight in market blend")
    parser.add_argument("--min-ev", type=float, default=0.05, help="Minimum EV threshold for simulated bets")
    parser.add_argument("--calibrate-beta", action="store_true", help="Sweep beta values out-of-sample")
    args = parser.parse_args()

    results = load_recent_results()
    if args.calibrate_beta:
        print("=== Walk-Forward Softmax Beta 校準掃描 ===")
        for row in calibrate_beta_walkforward(results):
            print(
                f"beta={row['beta']:.3f} | Model LL={row['model_logloss']:.4f} | "
                f"Brier={row['model_brier']:.5f} | Blended LL={row['blended_logloss']:.4f} | "
                f"Bets={row['total_bets']} | Flat ROI={row['flat_roi_pct']:+.2f}%"
            )
        return

    rep = run_walkforward_backtest(
        results,
        beta=args.beta,
        model_weight=args.model_weight,
        min_ev=args.min_ev,
    )
    if not rep.get("ok"):
        print("回測失敗：", rep.get("error"))
        sys.exit(1)

    cfg = rep["config"]
    s = rep["summary"]
    c = rep["calibration"]
    v = rep["value_betting"]
    print(f"=== HKJC Racing Walk-Forward 回測報告 ({cfg['eval_meetings']} 個賽日 / {s['races_evaluated']} 場) ===")
    print(f"重心膽獨贏命中率 (Top-1 Win):    {s['top1_win_rate']*100:.1f}%")
    print(f"重心膽位置上名率 (Top-1 Place):  {s['top1_place_rate']*100:.1f}%")
    print(f"前三心水含頭馬率 (Top-3 Winner): {s['top3_winner_rate']*100:.1f}%")
    print(f"膽拖3腳中連贏率 (Q Hit):         {s['banker_3legs_q_rate']*100:.1f}%")
    print(f"膽拖3腳中位置Q率 (QP Hit):       {s['banker_3legs_qp_rate']*100:.1f}%")
    print("--- 機率校準 (越低越準) ---")
    print(f"Log-Loss: 均勻基準 {c['uniform_logloss']:.4f} | 純模型 {c['model_logloss']:.4f} | 市場賠率 {c['market_logloss']:.4f} | 融合 {c['blended_logloss']:.4f}")
    print(f"Brier:    均勻基準 {c['uniform_brier']:.5f} | 純模型 {c['model_brier']:.5f} | 市場賠率 {c['market_brier']:.5f} | 融合 {c['blended_brier']:.5f}")
    print(f"--- 模擬價值投注 (EV >= {cfg['min_ev']*100:.0f}%, 賠率 {cfg['odds_range'][0]}-{cfg['odds_range'][1]}) ---")
    print(f"總注數: {v['total_bets']} | 勝出: {v['wins']} ({v['win_rate']*100:.1f}%) | 平注盈虧: {v['flat_profit']:+.2f}u (ROI {v['flat_roi_pct']:+.2f}%)")
    print(f"1/4 凱利期末資金: {v['kelly_final_bankroll']:.2f} (ROI {v['kelly_roi_pct']:+.2f}%, 最大回撤 {v['kelly_max_drawdown_pct']:.2f}%)")


if __name__ == "__main__":
    main()
