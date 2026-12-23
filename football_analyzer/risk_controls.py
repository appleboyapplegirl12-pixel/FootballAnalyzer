"""Centralized EV Risk Controls, Parlay Anchor Filter, Cup/Mismatch Warnings & Conservative Kelly."""

from __future__ import annotations

from typing import Any

from config import DEFAULT_SETTINGS, LEAGUES

DOMESTIC_CUP_CODES = frozenset({"FA", "EFL", "COPPA", "CDR", "DFB"})
EUROPEAN_CUP_CODES = frozenset({"UCL", "UEL"})


def get_risk_settings(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return effective risk-control parameters merged with optional overrides."""
    cfg = dict(DEFAULT_SETTINGS)
    if overrides:
        for k, v in overrides.items():
            if v is not None:
                cfg[k] = v
    return cfg


def calc_risk_adjusted_kelly_from_ev(
    ev: float | None,
    odds: float | None,
    fraction: float | None = None,
    max_pct: float | None = None,
    high_odds_warning: bool = False,
    settings: dict[str, Any] | None = None,
) -> tuple[float, bool, str]:
    """
    Compute fractional Kelly stake (as decimal fraction of bankroll, e.g. 0.015 = 1.5%)
    with conservative high-odds longshot discounting and strict single-bet cap.

    Rules:
    - Base: 1/4 Kelly (`kelly_fraction=0.25`), capped at `max_stake_pct` (5.0%).
    - When `odds >= high_odds_kelly_threshold` (default 5.00):
      apply additional `high_odds_kelly_discount` (default 0.50x -> 1/8 Kelly)
      and cap single bet at `high_odds_max_stake_pct` (default 1.5%).
    - When `high_odds_warning` (e.g. extreme EV > +50% on draw/longshot) is active:
      also apply conservative 0.50x discount and stricter cap `extreme_warn_max_stake_pct` (1.0%).
    """
    cfg = get_risk_settings(settings)
    if ev is None or odds is None or odds <= 1.0 or ev <= 0.0:
        return 0.0, False, ""

    base_frac = float(fraction if fraction is not None else cfg["kelly_fraction"])
    base_cap = float(max_pct if max_pct is not None else cfg["max_stake_pct"])
    hi_odds_th = float(cfg["high_odds_kelly_threshold"])
    hi_discount = float(cfg["high_odds_kelly_discount"])
    hi_cap = float(cfg["high_odds_max_stake_pct"])
    warn_cap = float(cfg["extreme_warn_max_stake_pct"])

    full_k = float(ev) / (float(odds) - 1.0)
    if full_k <= 0.0:
        return 0.0, False, ""

    discounted = False
    eff_frac = base_frac
    eff_cap = base_cap
    note = ""

    if float(odds) >= hi_odds_th:
        discounted = True
        eff_frac = base_frac * hi_discount
        eff_cap = min(base_cap, hi_cap)
        note = f"高賠(@{float(odds):.2f}≥{hi_odds_th:.1f}) {hi_discount:g}x 折減·上限 {eff_cap*100:.1f}%"

    if high_odds_warning:
        discounted = True
        eff_frac = min(eff_frac, base_frac * hi_discount)
        eff_cap = min(eff_cap, warn_cap)
        note = f"高波幅警示 {hi_discount:g}x 折減·上限 {eff_cap*100:.1f}%"

    stake = min(eff_cap, max(0.0, full_k * eff_frac))
    return stake, discounted, note


def assess_match_risk(
    league: str,
    elo_h: float,
    elo_a: float,
    xg_home: float,
    xg_away: float,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Evaluate cup rotation / squad-depth uncertainty and Elo/xG mismatch risk.
    Prevents blindly overestimating weak-team draw probability in mismatched or cup games.
    """
    cfg = get_risk_settings(settings)
    lg_info = LEAGUES.get(league, {})
    is_cup = bool(lg_info.get("is_cup", False)) or league in DOMESTIC_CUP_CODES or league in EUROPEAN_CUP_CODES
    is_domestic_cup = league in DOMESTIC_CUP_CODES
    is_european_cup = league in EUROPEAN_CUP_CODES

    elo_gap = abs(float(elo_h) - float(elo_a))
    xg_gap = abs(float(xg_home) - float(xg_away))
    elo_th = float(cfg["mismatch_elo_gap"])
    xg_th = float(cfg["mismatch_xg_gap"])
    is_mismatch = bool(elo_gap >= elo_th or xg_gap >= xg_th)

    reasons: list[str] = []
    if is_domestic_cup:
        reasons.append("國內盃賽存在大幅輪換與陣容深度不確定性，慎防聯賽常規模型高估弱隊守和")
    elif is_european_cup:
        reasons.append("歐洲盃賽受雙線輪換與賽制節奏影響，建議結合臨場正選陣容覆核")
    elif is_cup:
        reasons.append("盃賽輪換與戰意不確定性較高，建議覆核正選陣容")

    if is_mismatch:
        gap_parts = []
        if elo_gap >= elo_th:
            gap_parts.append(f"Elo 差 {elo_gap:.0f}")
        if xg_gap >= xg_th:
            gap_parts.append(f"xG 差 {xg_gap:.2f}")
        reasons.append(
            f"強弱懸殊場次（{'／'.join(gap_parts)}），單靠聯賽常規節奏易高估弱隊守和與冷門機率"
        )

    cup_or_mismatch_warning = bool(is_cup or is_mismatch)
    return {
        "is_cup": is_cup,
        "is_domestic_cup": is_domestic_cup,
        "is_mismatch": is_mismatch,
        "elo_gap": round(elo_gap, 1),
        "xg_gap": round(xg_gap, 2),
        "cup_or_mismatch_warning": cup_or_mismatch_warning,
        "reasons": reasons,
        "note": "；".join(reasons),
    }


def enrich_market_risk(
    market_item: dict[str, Any],
    match_risk: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Enrich a single market option with:
    1. High-odds draw / longshot EV inflation guardrails (`high_odds_draw_or_longshot_warning`)
    2. Draw reasonable odds interval check (`draw_out_of_range`, default 2.60–4.50)
    3. Conservative high-odds Kelly discounting (0.5x on 1/4 Kelly + strict cap when odds >= 5.00)
    """
    cfg = get_risk_settings(settings)
    m = dict(market_item)

    mtype = str(m.get("market") or "")
    sel = str(m.get("selection") or "")
    is_draw = mtype == "1X2" and sel == "D"
    odd = m.get("book_odds")
    ev = m.get("ev")
    prob = m.get("model_prob")
    imp = m.get("implied_prob")

    draw_min = float(cfg["draw_odds_min"])
    draw_max = float(cfg["draw_odds_max"])
    longshot_th = float(cfg["longshot_odds_threshold"])
    gap_th = float(cfg["prob_gap_warning_threshold"])
    extreme_ev_th = float(cfg["extreme_ev_warning_threshold"])

    prob_gap = abs(float(prob) - float(imp)) if (prob is not None and imp is not None) else 0.0
    is_draw_out_of_range = bool(is_draw and odd is not None and (float(odd) < draw_min or float(odd) > draw_max))
    is_high_odds_longshot = bool(odd is not None and float(odd) >= longshot_th)
    is_prob_gap_large = bool(prob_gap >= gap_th)
    is_extreme_ev = bool(ev is not None and float(ev) > extreme_ev_th)

    # Core rule: Draw or Longshot (odds >= 6.00 or |model - market| >= 8%) with extreme EV (> +50%),
    # OR out-of-range high-odds draw with positive EV, OR cup/mismatch high-odds draw.
    is_target_draw_or_longshot = is_draw or is_high_odds_longshot or is_prob_gap_large
    cup_mismatch_draw_risk = bool(
        is_draw
        and odd is not None
        and float(odd) > draw_max
        and match_risk
        and match_risk.get("cup_or_mismatch_warning")
    )
    high_odds_draw_or_longshot_warning = bool(
        (is_target_draw_or_longshot and is_extreme_ev)
        or (is_draw_out_of_range and ev is not None and float(ev) > 0.0)
        or cup_mismatch_draw_risk
    )
    high_volatility_warning = bool(
        high_odds_draw_or_longshot_warning or is_draw_out_of_range or is_high_odds_longshot
    )

    warnings: list[str] = []
    if is_target_draw_or_longshot and is_extreme_ev:
        warnings.append(
            f"極端高 EV (+{float(ev)*100:.1f}%) 警示：請人工覆核賠率來源及模型對和局／冷門之非線性高估，切勿當作高勝率訊號"
        )
    if is_draw_out_of_range:
        warnings.append(
            f"和局賠率 @{float(odd):.2f} 超出合理區間 ({draw_min:.2f}–{draw_max:.2f})，屬高波幅冷門訊號"
        )
    if is_high_odds_longshot:
        warnings.append(f"高賠冷門 (@{float(odd):.2f} ≥ {longshot_th:.2f}) 命中率偏低，波幅極高")
    if is_prob_gap_large and imp is not None and prob is not None:
        warnings.append(
            f"模型與市場去水機率差距達 {prob_gap*100:.1f}% (≥ {gap_th*100:.0f}%)，留意傷停或臨場異動"
        )
    if cup_mismatch_draw_risk:
        warnings.append("盃賽／強弱懸殊場次之高賠和局，模型易高估弱隊守和機率")

    # Apply conservative high-odds Kelly discounting (0.5x on 1/4 Kelly + single-bet cap)
    stake_frac, kelly_discounted, kelly_note = calc_risk_adjusted_kelly_from_ev(
        ev=ev,
        odds=odd,
        high_odds_warning=high_odds_draw_or_longshot_warning,
        settings=cfg,
    )

    m["prob_gap"] = round(prob_gap, 4) if (prob is not None and imp is not None) else None
    m["is_draw_out_of_range"] = is_draw_out_of_range
    m["is_high_odds_longshot"] = is_high_odds_longshot
    m["high_odds_draw_or_longshot_warning"] = high_odds_draw_or_longshot_warning
    m["high_volatility_warning"] = high_volatility_warning
    m["risk_warnings"] = warnings
    m["kelly_pct"] = round(stake_frac * 100.0, 2)
    m["kelly_discounted"] = kelly_discounted
    m["kelly_note"] = kelly_note
    return m


def select_best_value_bet(markets: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """
    Pick `best_value_bet` from positive-EV markets while preventing extreme-EV inflated
    high-odds draws/longshots from overshadowing clean realistic value bets.

    Returns (best_value_bet, flagged_longshot_bet).
    """
    positive = [m for m in markets if m.get("ev") is not None and float(m["ev"]) > 0.0]
    if not positive:
        return None, None

    positive.sort(key=lambda x: float(x["ev"]), reverse=True)
    flagged = [m for m in positive if m.get("high_odds_draw_or_longshot_warning")]
    clean = [
        m
        for m in positive
        if not m.get("high_odds_draw_or_longshot_warning") and not m.get("is_draw_out_of_range")
    ]

    flagged_top = flagged[0] if flagged else None
    if clean and float(clean[0]["ev"]) >= 0.02:
        return clean[0], flagged_top
    return positive[0], flagged_top


def evaluate_parlay_anchor(
    best_bet: dict[str, Any] | None,
    contrarian_info: dict[str, Any] | None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Strictly evaluate whether the recommended pick qualifies as '🛡️ 過關穩膽' (is_parlay_anchor).

    Must satisfy ALL conditions simultaneously:
    1. Model / blended win probability >= parlay_anchor_min_prob (default 55%),
       OR low-risk AH/OU line with non-loss probability >= 65% and eff_prob >= 54% (odds <= 2.30).
    2. Does NOT trigger Contrarian High-Volatility Filter (`is_volatile == False`).
    3. Strictly NOT a Draw (1X2 D), NOT a high-odds longshot (odds >= 5.00 or > parlay_anchor_max_odds),
       and does NOT trigger `high_odds_draw_or_longshot_warning` or `high_volatility_warning`.
    4. Meets HKJC practical minimum EV threshold (`ev >= parlay_anchor_min_ev`, default +6%).
    """
    cfg = get_risk_settings(settings)
    min_prob = float(cfg["parlay_anchor_min_prob"])
    min_ev = float(cfg["parlay_anchor_min_ev"])
    max_odds = float(cfg["parlay_anchor_max_odds"])

    if not best_bet:
        return {
            "is_parlay_anchor": False,
            "reject_reasons": ["暫無正期望值盤口"],
        }

    reasons: list[str] = []
    mtype = str(best_bet.get("market") or "")
    sel = str(best_bet.get("selection") or "")
    odd = best_bet.get("book_odds")
    ev = best_bet.get("ev")
    prob = best_bet.get("model_prob")

    # Rule A: Strictly forbid Half-Time markets, Draws, and high-odds longshots / warned signals
    if mtype in ("HT_1X2", "HT_OU"):
        reasons.append("半場盤口（45分鐘方差較高）僅宜單場，不作過關穩膽")
    if mtype == "1X2" and sel == "D":
        reasons.append("和局不作過關穩膽")
    if best_bet.get("high_odds_draw_or_longshot_warning") or best_bet.get("high_volatility_warning"):
        reasons.append("觸發高賠和局／高波幅冷門警示")
    if odd is None or float(odd) > max_odds:
        odd_str = f"@{float(odd):.2f}" if odd is not None else "無賠率"
        reasons.append(f"賠率 {odd_str} 高於穩膽上限 ({max_odds:.2f})")

    # Rule B: High certainty / win probability threshold
    ah_detail = best_bet.get("ah_detail") if isinstance(best_bet.get("ah_detail"), dict) else None
    low_risk_line_ok = False
    if mtype in ("AH", "OU") and odd is not None and float(odd) <= 2.30 and prob is not None:
        if ah_detail is not None:
            non_loss_p = float(ah_detail.get("p_win", 0.0)) + float(ah_detail.get("p_half_win", 0.0)) + float(ah_detail.get("p_push", 0.0))
            if non_loss_p >= 0.65 and float(prob) >= 0.54:
                low_risk_line_ok = True
        elif float(prob) >= min_prob:
            low_risk_line_ok = True

    if prob is None or (float(prob) < min_prob and not low_risk_line_ok):
        p_str = f"{float(prob)*100:.1f}%" if prob is not None else "-"
        reasons.append(f"命中率 {p_str} 低於穩膽門檻 ({min_prob*100:.0f}%)")

    # Rule C: Must NOT trigger Contrarian High-Volatility Filter
    if contrarian_info and contrarian_info.get("is_volatile"):
        reasons.append("觸發逆向高波動過濾")

    # Rule D: Minimum HKJC practical EV threshold (+6%)
    if ev is None or float(ev) < min_ev:
        ev_str = f"{float(ev)*100:+.1f}%" if ev is not None else "-"
        reasons.append(f"EV {ev_str} 低於穩膽門檻 (+{min_ev*100:.0f}%)")

    return {
        "is_parlay_anchor": len(reasons) == 0,
        "reject_reasons": reasons,
    }
