"""10-Factor HKJC Horse Racing Quantitative Model (Conditional Logit + Discounted Harville)."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any

from data_fetcher import (
    build_cache_key,
    compute_scratched_hash,
    filterScratchedRunners,
    filter_scratched_runners,
    is_runner_scratched,
    is_scratched_marker,
    parse_running_style_and_kick,
)
from weather_track import (
    classify_going_condition,
    compile_weather_track_summary,
    get_course_spec,
    is_affected_going_label,
)

DEFAULT_WEIGHTS: dict[str, float] = {
    "form": 0.22,
    "market_class": 0.14,
    "jockey": 0.15,
    "trainer": 0.11,
    "draw": 0.11,
    "pace": 0.09,
    "weight": 0.07,
    "speed_cd": 0.05,
    "gear": 0.04,
    "consistency": 0.02,
}

DEFAULT_BETA = 0.095
# Lo & Bacon-Shone (1994) Discounted Harville exponents validated on HKJC racing
HARVILLE_GAMMA_2 = 0.84
HARVILLE_GAMMA_3 = 0.74

# Anti-Overbet Banker Gate thresholds (防熱膽倒灶門檻)
MIN_BANKER_WIN_ODDS = 1.8
OVERBET_FAIR_ODDS_RATIO = 0.78
OVERBET_MAX_NEGATIVE_EV = -0.12
GATE_TIER_LADDER = ("S", "A", "B", "C", "SKIP")

DOWNGRADE_CONDITION_LABELS: dict[str, str] = {
    "WEIGHT_TAX": "負重／升班加磅",
    "PACE_LOCK": "慢步速／走位受困",
    "CHAOS_FIELD": "新馬／混戰變數",
    "SCRATCHING_PACE_SHIFT": "退出馬影響步速",
}


def evaluate_banker_overbet_gate(
    banker_runner: dict[str, Any] | None,
    race: dict[str, Any],
    *,
    live_win_odds: float | None = None,
    live_ev: float | None = None,
    base_is_safe_anchor: bool = False,
    margin_over_2nd: float = 0.0,
    blended_margin: float | None = None,
    banker_invalidated: bool = False,
    avg_eff_weight: float | None = None,
    min_banker_odds: float = MIN_BANKER_WIN_ODDS,
    overbet_fair_ratio: float = OVERBET_FAIR_ODDS_RATIO,
    overbet_neg_ev: float = OVERBET_MAX_NEGATIVE_EV,
) -> dict[str, Any]:
    """
    Evaluate Anti-Overbet Banker Gate (防熱膽倒灶閘門) before emitting Win/Quinella banker picks.

    1. Odds & Edge Check:
       Flags `OVERBET_NO_EDGE` when live Win odds < `min_banker_odds` (default 1.8), or live Win odds
       is significantly below system fair Win odds (`< model_fair_odds * overbet_fair_ratio` with negative EV),
       or short-priced banker carries severe negative blended EV (`<= -12%` at `<= 4.5` odds).
       When triggered, blocks Win/Q banker recommendation and routes to `PQ_BANKER_ONLY` or `SKIP_RACE`.
    2. Multi-Factor Hot-Banker Downgrade Conditions:
       Tallies structured risks across WEIGHT_TAX, PACE_LOCK, CHAOS_FIELD, and SCRATCHING_PACE_SHIFT;
       matching >=2 conditions automatically steps down confidence tier and disables Win/Q banker status.
    """
    if not banker_runner:
        return {
            "gate_status": "SKIP_NO_BANKER",
            "is_overbet_no_edge": False,
            "overbet_reasons": [],
            "allow_win_q_banker": False,
            "is_safe_anchor": False,
            "recommended_action": "SKIP_RACE",
            "recommended_play": "暫無合適重心膽",
            "base_confidence_tier": "C",
            "confidence_tier": "SKIP",
            "downgrade_conditions": [],
            "downgrade_codes": [],
            "downgrade_count": 0,
            "downgrade_steps": 0,
            "confidence_penalty": 0.0,
            "model_fair_win_odds": None,
            "blended_fair_win_odds": None,
            "odds_vs_fair_ratio": None,
            "model_ev": None,
            "blended_ev": None,
            "min_banker_odds": min_banker_odds,
        }

    model_wp = float(banker_runner.get("win_prob") or 0.0)
    model_pp = float(banker_runner.get("place_prob") or 0.0)
    eff_wp = (
        float(banker_runner["blended_win_prob_norm"])
        if banker_runner.get("blended_win_prob_norm") is not None
        else (
            float(banker_runner["blended_win_prob"])
            if banker_runner.get("blended_win_prob") is not None
            else model_wp
        )
    )
    eff_pp = (
        float(banker_runner["blended_place_prob"])
        if banker_runner.get("blended_place_prob") is not None
        else model_pp
    )
    model_fair_odds = round(1.0 / max(model_wp, 0.005), 2)
    blended_fair_odds = round(1.0 / max(eff_wp, 0.005), 2)

    if avg_eff_weight is None:
        act_weights = [
            float(r.get("effective_weight") or r.get("weight") or 125.0)
            for r in (race.get("runners") or [])
            if not r.get("scratched")
        ]
        avg_eff_weight = (sum(act_weights) / len(act_weights)) if act_weights else 125.0

    # --- 1. Collect structured hot-banker downgrade conditions ---
    downgrade_conditions: list[dict[str, str]] = []
    eff_w = float(banker_runner.get("effective_weight") or banker_runner.get("weight") or 125.0)
    rc_val = int(banker_runner.get("rating_change") or 0)
    tags_txt = " ".join(
        (t.get("text", "") if isinstance(t, dict) else str(t))
        for t in (banker_runner.get("tags") or [])
    )

    # Condition A: WEIGHT_TAX (負重 / 升班加磅)
    weight_reasons: list[str] = []
    if banker_runner.get("post_win_heavy_weight"):
        weight_reasons.append("上仗贏馬後負重磅／加分")
    elif eff_w >= max(130.0, avg_eff_weight + 5.0) or eff_w >= 133.0:
        weight_reasons.append(f"實負重磅 {int(round(eff_w))}磅（高於場均 +{eff_w - avg_eff_weight:.0f}磅）")
    if rc_val >= 6 and not banker_runner.get("post_win_heavy_weight"):
        weight_reasons.append(f"評分大加 {rc_val:+d}分")
    if "升班" in tags_txt:
        weight_reasons.append("升班作戰")
    if weight_reasons:
        downgrade_conditions.append(
            {
                "code": "WEIGHT_TAX",
                "label": DOWNGRADE_CONDITION_LABELS["WEIGHT_TAX"],
                "detail": "；".join(weight_reasons),
            }
        )

    # Condition B: PACE_LOCK (慢步速不利走位 / 步速受困)
    pace_type = str((race.get("pace") or {}).get("type") or "")
    style = str(banker_runner.get("style") or "未知")
    draw = int(banker_runner.get("draw") or 0)
    pace_factor = (banker_runner.get("factors") or {}).get("pace")
    pace_detail = ""
    if pace_type == "偏慢步速" and style in ("後上", "居中"):
        pace_detail = f"偏慢步速下屬「{style}」跑法，末段易受困難追"
    elif pace_type == "偏快步速" and style == "領放" and draw >= 8:
        pace_detail = f"偏快步速下由外檔({draw}檔)領放，前段耗力過大"
    elif pace_factor is not None and float(pace_factor) <= 42.0:
        pace_detail = f"步速契合度偏低（{float(pace_factor):.0f}分）"
    if pace_detail:
        downgrade_conditions.append(
            {
                "code": "PACE_LOCK",
                "label": DOWNGRADE_CONDITION_LABELS["PACE_LOCK"],
                "detail": pace_detail,
            }
        )

    # Condition C: CHAOS_FIELD (同場多匹未露底新馬 / 混戰)
    debutants_cnt = int(race.get("debutants_count") or 0)
    bk_starts = int(banker_runner.get("starts_count") or 0)
    comp = str(race.get("competitiveness") or "")
    eff_ent = float(race.get("live_entropy") if race.get("live_entropy") is not None else (race.get("entropy") or 0.0))
    chaos_parts: list[str] = []
    if debutants_cnt >= 3:
        chaos_parts.append(f"同場{debutants_cnt}匹初出新馬")
    if bk_starts < 3:
        chaos_parts.append(f"熱膽僅跑{bk_starts}仗")
    if comp in ("新馬混戰", "混戰場次") or eff_ent >= 0.945:
        chaos_parts.append(comp if comp in ("新馬混戰", "混戰場次") else "實盤高熵混戰")
    if chaos_parts:
        downgrade_conditions.append(
            {
                "code": "CHAOS_FIELD",
                "label": DOWNGRADE_CONDITION_LABELS["CHAOS_FIELD"],
                "detail": "／".join(chaos_parts),
            }
        )

    # Condition D: SCRATCHING_PACE_SHIFT (退出馬影響步速)
    scr_cnt = int(race.get("scratched_count") or len(race.get("scratched_nos") or []))
    scr_front = int(race.get("scratched_front_runners_count") or 0)
    if scr_front == 0 and scr_cnt > 0:
        scr_front = sum(
            1
            for r in (race.get("runners") or [])
            if r.get("scratched") and str(r.get("style") or "") in ("領放", "跟前")
        )
    if scr_front >= 1 or scr_cnt >= 2 or banker_invalidated:
        scr_detail = (
            f"退出{scr_cnt}匹（含{scr_front}匹前領／跟前馬），步速形勢重塑"
            if scr_front >= 1
            else (f"同場退出{scr_cnt}匹馬，排位與步速結構改變" if scr_cnt >= 2 else "原膽退出致形勢重算")
        )
        downgrade_conditions.append(
            {
                "code": "SCRATCHING_PACE_SHIFT",
                "label": DOWNGRADE_CONDITION_LABELS["SCRATCHING_PACE_SHIFT"],
                "detail": scr_detail,
            }
        )

    downgrade_codes = [c["code"] for c in downgrade_conditions]
    downgrade_count = len(downgrade_conditions)

    # --- 2. Live Odds & Edge Gate (OVERBET_NO_EDGE) ---
    overbet_reasons: list[str] = []
    odds_vs_fair_ratio: float | None = None
    model_ev: float | None = None
    blended_ev: float | None = None
    is_overbet_no_edge = False

    if live_win_odds is not None and float(live_win_odds) > 1.0:
        odd = float(live_win_odds)
        odds_vs_fair_ratio = round(odd / max(model_fair_odds, 0.1), 3)
        model_ev = round(model_wp * odd - 1.0, 4)
        blended_ev = round(float(live_ev), 4) if live_ev is not None else round(eff_wp * odd - 1.0, 4)

        if odd < min_banker_odds:
            overbet_reasons.append(f"實盤獨贏 {odd:.2f}倍低於門檻 {min_banker_odds:.1f}倍")
        if odd < model_fair_odds * overbet_fair_ratio and blended_ev < 0.0:
            overbet_reasons.append(
                f"實盤 {odd:.2f}倍明顯低於模型公平 {model_fair_odds:.1f}倍（折讓 {odds_vs_fair_ratio:.2f}x）"
            )
        if blended_ev <= overbet_neg_ev and odd <= 4.5:
            overbet_reasons.append(f"35/65 融合 EV {blended_ev*100:+.1f}% 明顯偏負")
        is_overbet_no_edge = len(overbet_reasons) > 0

    # --- 3. Determine base tier & apply automatic downgrade ---
    if base_is_safe_anchor:
        if eff_wp >= 0.25 or (blended_margin is not None and blended_margin >= 0.08) or margin_over_2nd >= 5.0:
            base_idx = 0  # S
        else:
            base_idx = 1  # A
    elif eff_wp >= 0.18 and not banker_invalidated:
        base_idx = 2  # B
    else:
        base_idx = 3  # C

    base_tier = GATE_TIER_LADDER[base_idx]
    downgrade_steps = 0

    if is_overbet_no_edge:
        gate_status = "OVERBET_NO_EDGE"
        allow_win_q_banker = False
        is_safe_after = False
        downgrade_steps = max(2, downgrade_count + 1)
        if eff_pp >= 0.58 and downgrade_count <= 1 and not banker_invalidated:
            recommended_action = "PQ_BANKER_ONLY"
            recommended_play = "OVERBET_NO_EDGE｜建議轉作位置Q膽（勿作獨贏／連贏膽）"
            tier_idx = min(3, max(base_idx + downgrade_steps, 3))
        else:
            recommended_action = "SKIP_RACE"
            recommended_play = "OVERBET_NO_EDGE｜低水無值博且具倒灶風險，建議跳過"
            tier_idx = 4  # SKIP
        conf_penalty = 18.0 + downgrade_count * 7.0
    elif downgrade_count >= 2:
        gate_status = "DOWNGRADED_MULTI_RISK"
        allow_win_q_banker = False
        is_safe_after = False
        downgrade_steps = 2
        if eff_pp >= 0.56 and downgrade_count == 2 and not banker_invalidated:
            recommended_action = "PQ_BANKER_ONLY"
            recommended_play = f"觸發{downgrade_count}項熱膽降級條件｜建議降級轉作位置Q膽"
            tier_idx = 3  # C
        else:
            recommended_action = "SKIP_RACE"
            recommended_play = f"觸發{downgrade_count}項熱膽降級條件｜建議輕注或跳過"
            tier_idx = 4  # SKIP
        conf_penalty = downgrade_count * 8.5
    elif downgrade_count == 1:
        gate_status = "CAUTION"
        allow_win_q_banker = not banker_invalidated
        is_safe_after = base_is_safe_anchor
        downgrade_steps = 1
        tier_idx = min(3, base_idx + 1)
        recommended_action = "WIN_Q_BANKER_CAUTION"
        recommended_play = f"留意1項熱膽風險（{downgrade_conditions[0]['label']}），宜控注"
        conf_penalty = 5.0
    else:
        gate_status = "PASS"
        allow_win_q_banker = not banker_invalidated
        is_safe_after = base_is_safe_anchor
        tier_idx = base_idx
        recommended_action = "WIN_Q_BANKER"
        recommended_play = "可作獨贏／連贏膽"
        conf_penalty = 0.0

    return {
        "gate_status": gate_status,
        "is_overbet_no_edge": is_overbet_no_edge,
        "overbet_reasons": overbet_reasons,
        "allow_win_q_banker": allow_win_q_banker,
        "is_safe_anchor": is_safe_after,
        "recommended_action": recommended_action,
        "recommended_play": recommended_play,
        "base_confidence_tier": base_tier,
        "confidence_tier": GATE_TIER_LADDER[tier_idx],
        "downgrade_conditions": downgrade_conditions,
        "downgrade_codes": downgrade_codes,
        "downgrade_count": downgrade_count,
        "downgrade_steps": downgrade_steps,
        "confidence_penalty": round(conf_penalty, 1),
        "model_fair_win_odds": model_fair_odds,
        "blended_fair_win_odds": blended_fair_odds,
        "odds_vs_fair_ratio": odds_vs_fair_ratio,
        "model_ev": model_ev,
        "blended_ev": blended_ev,
        "min_banker_odds": min_banker_odds,
    }


def format_banker_legs_str(
    banker_no: int,
    banker_name: str,
    legs_labels: list[str],
    gate_info: dict[str, Any] | None = None,
    banker_invalidated: bool = False,
) -> str:
    """Format banker-legs recommendation text respecting Anti-Overbet Banker Gate & scratching state."""
    if not legs_labels:
        return ""
    legs_joined = "、".join(legs_labels)
    if banker_invalidated:
        return f"⚠️ 需重新審視｜候補 {banker_no} {banker_name} 膽拖 {legs_joined}"
    g = gate_info or {}
    status = g.get("gate_status")
    action = g.get("recommended_action")
    if status == "OVERBET_NO_EDGE":
        if action == "PQ_BANKER_ONLY":
            return f"⚠️ OVERBET_NO_EDGE｜改作位置Q膽：{banker_no} {banker_name} 位Q拖 {legs_joined}"
        return f"🚫 OVERBET_NO_EDGE｜低水無值博建議跳過（原參考：{banker_no} {banker_name}）"
    if status == "DOWNGRADED_MULTI_RISK":
        if action == "PQ_BANKER_ONLY":
            return f"⚠️ 多項熱膽風險｜改作位置Q膽：{banker_no} {banker_name} 位Q拖 {legs_joined}"
        return f"⚠️ 多項熱膽風險｜建議輕注或跳過（原參考：{banker_no} {banker_name}）"
    return f"{banker_no} {banker_name} 膽拖 {legs_joined}"


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def _parse_band_bounds(race: dict[str, Any]) -> tuple[int | None, int | None]:
    """Return (rating_max, rating_min) from race metadata or rating_band string."""
    rmax = race.get("rating_max")
    rmin = race.get("rating_min")
    if rmax is not None or rmin is not None:
        return rmax, rmin
    band = str(race.get("rating_band") or "").strip()
    if "-" in band:
        parts = re.findall(r"\d+", band)
        if len(parts) >= 2:
            a, b = int(parts[0]), int(parts[1])
            return max(a, b), min(a, b)
    if band.endswith("+"):
        m = re.search(r"\d+", band)
        if m:
            return None, int(m.group(0))
    return None, None


def build_history_stats(results: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Build Empirical-Bayes smoothed Jockey, Trainer, Venue/Surface specialty,
    Jockey-Trainer Combo, Horse running style / late kick, and Market Strength stats.
    """
    j_starts: Counter[str] = Counter()
    j_wins: Counter[str] = Counter()
    j_top3: Counter[str] = Counter()
    jv_starts: Counter[tuple[str, str]] = Counter()
    jv_wins: Counter[tuple[str, str]] = Counter()
    jv_top3: Counter[tuple[str, str]] = Counter()

    t_starts: Counter[str] = Counter()
    t_wins: Counter[str] = Counter()
    t_top3: Counter[str] = Counter()
    tv_starts: Counter[tuple[str, str]] = Counter()
    tv_wins: Counter[tuple[str, str]] = Counter()
    tv_top3: Counter[tuple[str, str]] = Counter()
    ts_starts: Counter[tuple[str, str]] = Counter()
    ts_top3: Counter[tuple[str, str]] = Counter()

    jt_starts: Counter[tuple[str, str]] = Counter()
    jt_wins: Counter[tuple[str, str]] = Counter()
    jt_top3: Counter[tuple[str, str]] = Counter()

    horse_styles: dict[str, list[str]] = defaultdict(list)
    horse_kicks: dict[str, list[float]] = defaultdict(list)
    horse_runs: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for r in results:
        pla = r.get("place") or 99
        fs = max(4, int(r.get("field_size") or 12))
        j = r.get("jockey") or ""
        t = r.get("trainer") or ""
        vc = r.get("venue_code") or "HK"
        surf = r.get("surface") or "草地"

        if j:
            j_starts[j] += 1
            if pla == 1:
                j_wins[j] += 1
            if pla <= 3:
                j_top3[j] += 1
            if vc in ("HV", "ST"):
                jv_starts[(j, vc)] += 1
                if pla == 1:
                    jv_wins[(j, vc)] += 1
                if pla <= 3:
                    jv_top3[(j, vc)] += 1

        if t:
            t_starts[t] += 1
            if pla == 1:
                t_wins[t] += 1
            if pla <= 3:
                t_top3[t] += 1
            if vc in ("HV", "ST"):
                tv_starts[(t, vc)] += 1
                if pla == 1:
                    tv_wins[(t, vc)] += 1
                if pla <= 3:
                    tv_top3[(t, vc)] += 1
            ts_starts[(t, surf)] += 1
            if pla <= 3:
                ts_top3[(t, surf)] += 1

        if j and t:
            jt_starts[(j, t)] += 1
            if pla == 1:
                jt_wins[(j, t)] += 1
            if pla <= 3:
                jt_top3[(j, t)] += 1

        # Dynamically re-classify running style & closing kick if running_pos is available
        run_pos = r.get("running_pos") or ""
        if run_pos:
            style, late_gain = parse_running_style_and_kick(run_pos, fs)
        else:
            style = r.get("style") or "未知"
            late_gain = float(r.get("late_gain") or 0.0)

        run_summary = {
            "date": r.get("date", ""),
            "venue_code": vc,
            "surface": surf,
            "track": r.get("track") or "",
            "going": r.get("going") or "",
            "affected_going": is_affected_going_label(r.get("going")),
            "distance": r.get("distance"),
            "place": pla,
            "field_size": fs,
            "win_odds": float(r["win_odds"]) if r.get("win_odds") else None,
            "lbw": float(r["lbw"]) if r.get("lbw") is not None else None,
            "late_gain": late_gain,
            "style": style,
        }

        seen_keys: set[str] = set()
        for key in (r.get("brand_no"), r.get("horse_name")):
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            if style and style != "未知":
                horse_styles[key].append(style)
            horse_kicks[key].append(late_gain)
            horse_runs[key].append(run_summary)

    # Empirical-Bayes smoothed rates (prior: 8.5% win, 25.5% top-3 over m=14 virtual rides)
    m_prior = 14.0
    p_win_prior = 0.085
    p_top3_prior = 0.255

    jockeys: dict[str, dict[str, Any]] = {}
    for j, n in j_starts.items():
        w = j_wins[j]
        p3 = j_top3[j]
        sm_w = (w + m_prior * p_win_prior) / (n + m_prior)
        sm_p3 = (p3 + m_prior * p_top3_prior) / (n + m_prior)
        venue_stats = {}
        for vc in ("HV", "ST"):
            vn = jv_starts[(j, vc)]
            if vn >= 4:
                # Shrink venue-specific rate toward the jockey's own overall smoothed rate
                v_sm_w = (jv_wins[(j, vc)] + 10.0 * sm_w) / (vn + 10.0)
                v_sm_p3 = (jv_top3[(j, vc)] + 10.0 * sm_p3) / (vn + 10.0)
                venue_stats[vc] = {
                    "starts": vn,
                    "wins": jv_wins[(j, vc)],
                    "top3": jv_top3[(j, vc)],
                    "sm_win": round(v_sm_w, 4),
                    "sm_top3": round(v_sm_p3, 4),
                }
        jockeys[j] = {
            "name": j,
            "starts": n,
            "wins": w,
            "top3": p3,
            "win_rate": round(w / n, 4),
            "top3_rate": round(p3 / n, 4),
            "sm_win": round(sm_w, 4),
            "sm_top3": round(sm_p3, 4),
            "by_venue": venue_stats,
        }

    trainers: dict[str, dict[str, Any]] = {}
    for t, n in t_starts.items():
        w = t_wins[t]
        p3 = t_top3[t]
        sm_w = (w + m_prior * p_win_prior) / (n + m_prior)
        sm_p3 = (p3 + m_prior * p_top3_prior) / (n + m_prior)
        venue_stats = {}
        for vc in ("HV", "ST"):
            vn = tv_starts[(t, vc)]
            if vn >= 4:
                v_sm_w = (tv_wins[(t, vc)] + 10.0 * sm_w) / (vn + 10.0)
                v_sm_p3 = (tv_top3[(t, vc)] + 10.0 * sm_p3) / (vn + 10.0)
                venue_stats[vc] = {
                    "starts": vn,
                    "wins": tv_wins[(t, vc)],
                    "top3": tv_top3[(t, vc)],
                    "sm_win": round(v_sm_w, 4),
                    "sm_top3": round(v_sm_p3, 4),
                }
        awt_n = ts_starts[(t, "全天候跑道")]
        awt_sm_p3 = (
            round((ts_top3[(t, "全天候跑道")] + 8.0 * sm_p3) / (awt_n + 8.0), 4)
            if awt_n >= 3
            else None
        )
        trainers[t] = {
            "name": t,
            "starts": n,
            "wins": w,
            "top3": p3,
            "win_rate": round(w / n, 4),
            "top3_rate": round(p3 / n, 4),
            "sm_win": round(sm_w, 4),
            "sm_top3": round(sm_p3, 4),
            "by_venue": venue_stats,
            "awt_sm_top3": awt_sm_p3,
        }

    # Empirical-Bayes smoothed Jockey x Trainer combos (prior = 25.5% top3 over m=6 virtual rides)
    combos: dict[str, dict[str, Any]] = {}
    for (j, t), n in jt_starts.items():
        if n >= 3:
            w = jt_wins[(j, t)]
            p3 = jt_top3[(j, t)]
            sm_p3 = (p3 + 6.0 * p_top3_prior) / (n + 6.0)
            combos[f"{j}|||{t}"] = {
                "starts": n,
                "wins": w,
                "top3": p3,
                "top3_rate": round(p3 / n, 4),
                "sm_top3": round(sm_p3, 4),
            }

    # Dominant running style (weighted recent 3 runs) & average closing kick per horse
    dominant_style: dict[str, str] = {}
    avg_late_gain: dict[str, float] = {}
    for k, styles in horse_styles.items():
        recent = styles[-3:]
        weighted: Counter[str] = Counter()
        for idx, st in enumerate(recent, start=1):
            weighted[st] += idx  # most recent run gets highest weight
        dominant_style[k] = weighted.most_common(1)[0][0]
    for k, kicks in horse_kicks.items():
        recent_k = kicks[-3:]
        avg_late_gain[k] = round(sum(recent_k) / max(1, len(recent_k)), 4)

    jockey_board = sorted(
        [v for v in jockeys.values() if v["starts"] >= 5],
        key=lambda x: (x["wins"], x["top3_rate"]),
        reverse=True,
    )
    trainer_board = sorted(
        [v for v in trainers.values() if v["starts"] >= 5],
        key=lambda x: (x["wins"], x["top3_rate"]),
        reverse=True,
    )

    return {
        "jockeys": jockeys,
        "trainers": trainers,
        "combos": combos,
        "dominant_style": dominant_style,
        "avg_late_gain": avg_late_gain,
        "horse_runs": dict(horse_runs),
        "jockey_board": jockey_board[:25],
        "trainer_board": trainer_board[:25],
    }


def _score_recent_form(
    last6: list[str],
    past_runs: list[dict[str, Any]] | None = None,
    apply_rookie_shrinkage: bool = True,
) -> tuple[float, float, list[str]]:
    """
    Score last 6 runs (leftmost = most recent in HKJC RaceCard) plus consistency score.
    When `apply_rookie_shrinkage=True` (i.e. real racecards where veteran runners have 3-6 starts),
    applies Empirical-Bayes shrinkage to 1-2 start horses so a 1-start winner ['1'] cannot
    inflate to 99/90 above proven multi-start form.
    Returns (form_score, consistency_score, tags).
    """
    if not last6:
        return 46.0, 48.0, ["初出新馬"]

    place_points = {1: 100.0, 2: 84.0, 3: 70.0, 4: 58.0, 5: 48.0, 6: 40.0, 7: 33.0, 8: 27.0}
    decay_weights = [0.34, 0.24, 0.16, 0.11, 0.08, 0.07]

    num_sum = 0.0
    den_sum = 0.0
    parsed_runs: list[int] = []
    for idx, raw in enumerate(last6[:6]):
        m = re.search(r"\d+", str(raw))
        if not m:
            continue
        pla = int(m.group(0))
        parsed_runs.append(pla)
        pts = place_points.get(pla, max(12.0, 25.0 - (pla - 8) * 2.5))
        w = decay_weights[idx]
        num_sum += w * pts
        den_sum += w

    if den_sum <= 0:
        return 46.0, 48.0, []

    k = len(parsed_runs)
    raw_score = num_sum / den_sum

    if apply_rookie_shrinkage:
        prior_w = 1.2 if k == 1 else (0.5 if k == 2 else 0.0)
        cons_prior_w = 2.0
        bonus_scale = 0.55 if k == 1 else (0.80 if k == 2 else 1.0)
    else:
        prior_w = 0.0
        cons_prior_w = 0.0
        bonus_scale = 1.0

    score = (k * raw_score + prior_w * 52.0) / (k + prior_w) if prior_w > 0 else raw_score

    tags: list[str] = []
    if apply_rookie_shrinkage:
        if k == 1:
            tags.append("僅跑1仗")
        elif k == 2:
            tags.append("僅跑2仗")

    if parsed_runs and parsed_runs[0] == 1:
        score += 4.5 * bonus_scale
        tags.append("上仗冠軍")
    elif parsed_runs and parsed_runs[0] <= 3:
        score += 2.5 * bonus_scale
        tags.append(f"上仗第{parsed_runs[0]}")

    recent3_top3 = sum(1 for p in parsed_runs[:3] if p <= 3)
    if recent3_top3 >= 2:
        score += 4.0
        tags.append("近3仗準繩")

    # Improving trend bonus: last run beat previous 2-run average by >= 3 places
    if len(parsed_runs) >= 3:
        prev_avg = (parsed_runs[1] + parsed_runs[2]) / 2.0
        if prev_avg - parsed_runs[0] >= 3.0 and parsed_runs[0] <= 5:
            score += 3.0
            tags.append("狀態回勇")

    # LBW close-finish bonus from detailed recent_results (e.g. finished 4th-6th but within 2 lengths)
    if past_runs:
        latest = past_runs[-1]
        lbw = latest.get("lbw")
        if lbw is not None and 2 <= (latest.get("place") or 99) <= 6 and lbw <= 2.25:
            score += 3.5 * bonus_scale

    # Consistency score: Bayesian-smoothed when comparing rookies vs veterans
    top5_rate = sum(1 for p in parsed_runs if p <= 5) / k
    tail_rate = sum(1 for p in parsed_runs if p >= 10) / k
    raw_cons = _clamp(42.0 + top5_rate * 48.0 - tail_rate * 26.0, 15.0, 95.0)
    consistency_s = (
        _clamp((k * raw_cons + cons_prior_w * 48.0) / (k + cons_prior_w), 18.0, 92.0)
        if cons_prior_w > 0
        else raw_cons
    )

    return _clamp(score, 15.0, 96.0), consistency_s, tags


def _score_market_and_class(
    runner: dict[str, Any],
    race: dict[str, Any],
    past_runs: list[dict[str, Any]],
) -> tuple[float, list[dict[str, str]]]:
    """
    Factor 2: Horse historical market strength (from recent starting odds & beating market)
    + HKJC Class Drop / Rating-Band positioning + Season Stakes quality.
    """
    score = 50.0
    tags: list[dict[str, str]] = []

    # 1. Historical starting-odds market respect & beat-expectation performance
    odds_runs = [x for x in past_runs[-3:] if x.get("win_odds") and x["win_odds"] > 1.0]
    if odds_runs:
        # Decay weights: most recent run matters most
        ws = [1.0, 1.5, 2.2][-len(odds_runs) :]
        implied_sum = 0.0
        beat_sum = 0.0
        w_tot = sum(ws)
        for run, w in zip(odds_runs, ws):
            odd = float(run["win_odds"])
            fs = max(6, int(run.get("field_size") or 12))
            pla = int(run.get("place") or fs)
            # Market implied strength: log-scaled around typical HKJC median ~12.0
            # odd=3.0 -> +1.38, odd=12.0 -> 0.0, odd=50.0 -> -1.43
            mkt_strength = math.log(12.0 / max(1.3, odd))
            implied_sum += w * mkt_strength

            # Did horse outperform its odds? Compare actual finish percentile vs market percentile
            actual_pct = 1.0 - (pla - 1) / max(1, fs - 1)
            # Rough expected finish percentile from odds (favorite ~0.78, 12x ~0.48, 50x ~0.22)
            exp_pct = _clamp(0.48 + 0.16 * mkt_strength, 0.15, 0.85)
            beat_sum += w * (actual_pct - exp_pct)

        avg_mkt = implied_sum / w_tot
        avg_beat = beat_sum / w_tot
        score += _clamp(avg_mkt * 14.5, -20.0, 24.0)
        score += _clamp(avg_beat * 22.0, -8.0, 12.0)

        latest_odd = float(odds_runs[-1]["win_odds"])
        if latest_odd <= 5.0:
            tags.append({"text": f"上仗熱捧({latest_odd:.1f}倍)", "tone": "gold"})
        elif avg_beat >= 0.25 and (odds_runs[-1].get("place") or 99) <= 4:
            tags.append({"text": "冷門跑近", "tone": "emerald"})

    # 2. Rating-band & Class Drop / Class Rise momentum
    rating = runner.get("rating")
    rc = runner.get("rating_change") or 0
    rmax, rmin = _parse_band_bounds(race)
    if rating is not None and rmax is not None:
        band_span = max(10, rmax - (rmin or 0))
        rel_rating = (rating - (rmin or 0)) / band_span  # 1.0 = top of class, 0.0 = bottom

        # Classic HKJC Class Dropper: dropped in rating to sit right at the top of a lower class
        if rating >= rmax - 2 and rc < 0:
            score += 11.0
            tags.append({"text": "降班着數", "tone": "emerald"})
        elif rmin is not None and rating <= rmin + 2 and rc >= 5:
            # Newly promoted up in class after a big rating hike
            score -= 4.5
            tags.append({"text": "初升班考驗", "tone": "rose"})
        else:
            # Mild edge for horses sitting comfortably in upper half of class
            score += (rel_rating - 0.5) * 6.0

    # Positive rating momentum (winning/placing form) when not over-penalized
    if 2 <= rc <= 6:
        score += 3.0
    elif rc >= 7:
        score += 1.5  # strong winner but carrying heavy rating hike

    # 3. Season stakes quality indicator
    stakes = runner.get("season_stakes") or 0
    if stakes >= 800_000:
        score += 4.0
    elif stakes >= 300_000:
        score += 2.0

    return _clamp(score, 18.0, 96.0), tags


def _score_draw_bias(
    venue_code: str,
    surface: str,
    track: str,
    distance: int,
    draw: int,
    field_size: int,
    wetness_level: int = 0,
) -> tuple[float, str | None]:
    """
    HKJC venue x surface x rail-course (A/B/C/C+3) x distance x going draw bias score (0-100, 50 = neutral).
    """
    rel = (draw - 1) / max(1, field_size - 1)  # 0.0 = rail (draw 1), 1.0 = widest draw
    trk_upper = (track or "").upper()
    # Narrower C / C+3 turf rail settings magnify inside-draw advantage around bends
    rail_mult = 1.18 if trk_upper.startswith("C") else (1.07 if trk_upper.startswith("B") else 1.0)
    # Soft/yielding turf slightly moderates extreme rail bias as inside ground chops up
    turf_wet_mult = 0.88 if (surface != "全天候跑道" and wetness_level >= 2) else 1.0

    # Sha Tin 1000m straight course: OUTSIDE draws strongly favored!
    if venue_code == "ST" and surface == "草地" and distance == 1000:
        score = 30.0 + rel * 48.0
        if draw >= max(9, field_size - 3):
            return _clamp(score, 20, 90), "直路外檔着數"
        if draw <= 3:
            return _clamp(score, 20, 90), "直路內檔蝕位"
        return _clamp(score, 20, 90), None

    # Happy Valley: tight turns -> INNER draws strongly favored (especially C / C+3)!
    if venue_code == "HV":
        base_strength = 40.0 if distance in (1000, 1200, 1650) else 28.0
        strength = base_strength * rail_mult * turf_wet_mult
        score = (50.0 + strength * 0.54) - rel * strength
        if draw <= 4:
            lbl = f"谷草{trk_upper}有利內檔" if trk_upper.startswith("C") else "谷草有利內檔"
            return _clamp(score, 18, 92), lbl
        if draw >= max(10, field_size - 2):
            return _clamp(score, 18, 92), "谷草大外檔蝕"
        return _clamp(score, 18, 92), None

    # Sha Tin All-Weather Track (AWT): inner-to-mid draws favored; wet AWT magnifies inner/front edge
    if surface == "全天候跑道":
        wet_awt_mult = 1.15 if wetness_level >= 1 else 1.0
        strength = (28.0 if distance <= 1650 else 18.0) * wet_awt_mult
        score = (50.0 + strength * 0.45) - rel * strength
        if draw <= 4:
            return _clamp(score, 22, 86), ("濕泥有利內檔" if wetness_level >= 1 else "泥地有利內檔")
        if draw >= max(11, field_size - 1):
            return _clamp(score, 22, 86), ("濕泥外檔蝕位" if wetness_level >= 1 else "泥地外檔蝕位")
        return _clamp(score, 22, 86), None

    # Sha Tin Turf turns: moderate inner-to-mid advantage, amplified on C / C+3
    base_strength = 28.0 if distance in (1200, 1600, 1800) else (22.0 if distance <= 1400 else 16.0)
    strength = base_strength * rail_mult * turf_wet_mult
    score = (50.0 + strength * 0.45) - rel * strength
    if draw <= 4 and distance <= 1800:
        return _clamp(score, 22, 86), "有利內檔"
    if draw >= max(12, field_size - 1) and distance <= 1800:
        return _clamp(score, 22, 86), "外檔略蝕"
    return _clamp(score, 22, 86), None


def _detect_gear_signal(gear: str, last6: list[str] | None = None) -> tuple[float, str | None]:
    """Detect first-time, re-applied, or removed HKJC gear changes (e.g. B1, CP1, TT1, V1, B-)."""
    g = (gear or "").upper()
    if not g or g == "-":
        return 50.0, None
    tokens = [t.strip() for t in re.split(r"[/,\s]+", g) if t.strip()]
    first_map = {
        "B1": (76.0, "初戴眼罩 B1"),
        "CP1": (72.0, "初戴羊毛面箍 CP1"),
        "V1": (70.0, "初戴開縫眼罩 V1"),
        "TT1": (67.0, "初綁舌帶 TT1"),
        "P1": (66.0, "初戴防沙眼罩 P1"),
        "XB1": (65.0, "初戴交叉鼻箍"),
        "H1": (63.0, "初戴頭罩 H1"),
        "SR1": (62.0, "初戴防沙眼罩 SR1"),
        "B2": (65.0, "重戴眼罩 B2"),
        "CP2": (63.0, "重戴面箍 CP2"),
    }
    for tok in tokens:
        if tok in first_map:
            return first_map[tok]

    # Gear removal (e.g. B-, CP-, V-): subtle tactical switch
    remove_map = {
        "B-": (57.0, "除去眼罩 B-"),
        "CP-": (56.0, "除去面箍 CP-"),
        "V-": (56.0, "除去開縫眼罩 V-"),
    }
    for tok in tokens:
        if tok in remove_map:
            return remove_map[tok]

    return 51.0, None


def _discounted_harville_place_probs(
    win_probs: list[float],
    place_spots: int = 3,
    gamma2: float = HARVILLE_GAMMA_2,
    gamma3: float = HARVILLE_GAMMA_3,
) -> list[float]:
    """
    Compute Place probabilities (Top 3 or Top 2) via Lo & Bacon-Shone Discounted Harville.
    Using gamma < 1 corrects classic Harville over-concentration on favorites and
    improves HKJC Place / Quinella probability calibration.
    """
    n = len(win_probs)
    if n <= place_spots:
        return [1.0 for _ in win_probs]

    w2 = [max(1e-9, p) ** gamma2 for p in win_probs]
    w3 = [max(1e-9, p) ** gamma3 for p in win_probs]
    sum_w2 = sum(w2)
    sum_w3 = sum(w3)

    place_p = [0.0] * n
    for i in range(n):
        pi = win_probs[i]
        p2 = 0.0
        p3 = 0.0
        for j in range(n):
            if j == i:
                continue
            pj = win_probs[j]
            rem2_j = max(1e-9, sum_w2 - w2[j])
            p_j_then_i = pj * (w2[i] / rem2_j)
            p2 += p_j_then_i
            if place_spots >= 3:
                for k in range(n):
                    if k == i or k == j:
                        continue
                    rem3_jk = max(1e-9, sum_w3 - w3[j] - w3[k])
                    p3 += pj * (w2[k] / rem2_j) * (w3[i] / rem3_jk)
        place_p[i] = _clamp(pi + p2 + (p3 if place_spots >= 3 else 0.0), 0.01, 0.99)
    return place_p


def _harville_place_probs(win_probs: list[float], place_spots: int = 3) -> list[float]:
    """Backward-compatible alias using Discounted Harville."""
    return _discounted_harville_place_probs(win_probs, place_spots=place_spots)


def _make_scratched_runner_entry(runner: dict[str, Any], reason: str = "") -> dict[str, Any]:
    """Normalize a scratched runner so downstream consumers always see zeroed probs and scratched=True."""
    out = dict(runner)
    out["scratched"] = True
    out["status"] = "SCRATCHED"
    if reason or not out.get("scratched_reason"):
        out["scratched_reason"] = reason or out.get("scratched_reason") or "已退出"
    out["model_rank"] = None
    out["score"] = None
    out["win_prob"] = 0.0
    out["place_prob"] = 0.0
    out["blended_win_prob"] = 0.0
    out["blended_win_prob_norm"] = 0.0
    out["blended_place_prob"] = 0.0
    out["fair_win_odds"] = None
    out["fair_place_odds"] = None
    out["live_win_odds"] = None
    out["live_place_odds"] = None
    out["live_ev"] = None
    out["live_kelly_pct"] = 0.0
    out["mkt_win_prob"] = 0.0
    out["hot_favourite"] = False
    out["odds_drop_value"] = None
    out["tags"] = [{"text": "已退出 (SCR)", "tone": "rose"}]
    return out


def _discounted_harville_exotics(
    runners_scored: list[dict[str, Any]],
    top_k: int = 6,
    gamma2: float = HARVILLE_GAMMA_2,
    gamma3: float = HARVILLE_GAMMA_3,
    prob_key: str = "win_prob",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Compute top Quinella (連贏: top 2 in either order) and Quinella Place (位置Q: both in top 3)
    probabilities using Discounted Harville strictly on active (non-scratched) runners.
    """
    active, _ = filter_scratched_runners(runners_scored)
    if len(active) < 2:
        return [], []
    raw_wp = [max(1e-9, float(r.get(prob_key) if r.get(prob_key) is not None else r.get("win_prob", 0.0))) for r in active]
    wp_sum = sum(raw_wp) or 1.0
    all_wp = [p / wp_sum for p in raw_wp]
    runners_scored = active
    n = len(all_wp)
    w2 = [max(1e-9, p) ** gamma2 for p in all_wp]
    w3 = [max(1e-9, p) ** gamma3 for p in all_wp]
    sum_w2 = sum(w2)
    sum_w3 = sum(w3)

    limit = min(top_k, n)
    q_pairs: list[dict[str, Any]] = []
    qp_pairs: list[dict[str, Any]] = []

    for a in range(limit):
        for b in range(a + 1, limit):
            ra, rb = runners_scored[a], runners_scored[b]
            pa, pb = all_wp[a], all_wp[b]
            rem2_a = max(1e-9, sum_w2 - w2[a])
            rem2_b = max(1e-9, sum_w2 - w2[b])
            # Exact Quinella: (a 1st, b 2nd) + (b 1st, a 2nd)
            q_prob = pa * (w2[b] / rem2_a) + pb * (w2[a] / rem2_b)
            q_pairs.append(
                {
                    "pair": f"{ra['horse_no']} {ra['horse_name']} + {rb['horse_no']} {rb['horse_name']}",
                    "nos": [ra["horse_no"], rb["horse_no"]],
                    "prob": round(q_prob, 4),
                    "fair_odds": round(1.0 / max(q_prob, 0.005), 1),
                }
            )

            # Exact Quinella Place (both finish in top 3, n >= 8 else same as Quinella)
            if n >= 8:
                qp_prob = q_prob
                # Add cases where 3rd horse c splits them: (a,c,b), (b,c,a), (c,a,b), (c,b,a)
                for c in range(n):
                    if c == a or c == b:
                        continue
                    pc = all_wp[c]
                    rem2_c = max(1e-9, sum_w2 - w2[c])
                    rem3_ac = max(1e-9, sum_w3 - w3[a] - w3[c])
                    rem3_bc = max(1e-9, sum_w3 - w3[b] - w3[c])
                    qp_prob += (
                        pa * (w2[c] / rem2_a) * (w3[b] / rem3_ac)
                        + pb * (w2[c] / rem2_b) * (w3[a] / rem3_bc)
                        + pc * (w2[a] / rem2_c) * (w3[b] / rem3_ac)
                        + pc * (w2[b] / rem2_c) * (w3[a] / rem3_bc)
                    )
                qp_prob = _clamp(qp_prob, 0.005, 0.95)
            else:
                qp_prob = q_prob

            qp_pairs.append(
                {
                    "pair": f"{ra['horse_no']} {ra['horse_name']} + {rb['horse_no']} {rb['horse_name']}",
                    "nos": [ra["horse_no"], rb["horse_no"]],
                    "prob": round(qp_prob, 4),
                    "fair_odds": round(1.0 / max(qp_prob, 0.005), 1),
                }
            )

    q_pairs.sort(key=lambda x: x["prob"], reverse=True)
    qp_pairs.sort(key=lambda x: x["prob"], reverse=True)
    return q_pairs[:5], qp_pairs[:5]


def blend_with_market_odds(
    runners: list[dict[str, Any]],
    odds_map: dict[int, float],
    model_weight: float = 0.35,
    default_overround: float = 1.21,
) -> dict[int, dict[str, float]]:
    """
    De-vig HKJC Win odds and blend with re-normalized active model Win probabilities.
    Excludes scratched runners before overround & probability blending.
    Used identically in backtester.py and frontend live-odds calculator.
    """
    active_runners, _ = filter_scratched_runners(runners)
    if not active_runners:
        return {}

    # Re-normalize active runners' model win probabilities in case a runner was newly scratched
    raw_wp_sum = sum(max(0.0, float(r.get("win_prob") or 0.0)) for r in active_runners)
    wp_norm = {
        int(r["horse_no"]): (
            max(0.0, float(r.get("win_prob") or 0.0)) / raw_wp_sum
            if raw_wp_sum > 0
            else (1.0 / len(active_runners))
        )
        for r in active_runners
    }

    entered = [r for r in active_runners if (odds_map.get(int(r["horse_no"])) or 0) > 1.0]
    overround = default_overround
    if len(entered) >= max(6, int(len(active_runners) * 0.75)):
        inv_sum = sum(1.0 / float(odds_map[int(r["horse_no"])]) for r in entered)
        if inv_sum > 1.0:
            overround = inv_sum

    out: dict[int, dict[str, float]] = {}
    for r in active_runners:
        hno = int(r["horse_no"])
        odd = odds_map.get(hno)
        if not odd or odd <= 1.0:
            continue
        mkt_p = min(0.85, (1.0 / float(odd)) / overround)
        blended_p = model_weight * wp_norm[hno] + (1.0 - model_weight) * mkt_p
        ev = blended_p * float(odd) - 1.0
        kelly_pct = min(0.05, (ev / max(0.05, float(odd) - 1.0)) * 0.25) * 100.0 if ev > 0 else 0.0
        out[hno] = {
            "odd": round(float(odd), 2),
            "mkt_prob": round(mkt_p, 4),
            "blended_prob": round(blended_p, 4),
            "fair_odds": round(1.0 / max(blended_p, 0.005), 2),
            "ev": round(ev, 4),
            "kelly_pct": round(kelly_pct, 2),
        }
    return out


def _build_race_track_profile(
    race: dict[str, Any],
    weather_track: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build per-race track geometry, going classification, wetness level, and wind impact profile."""
    venue_code = (race.get("venue_code") or "ST").upper()
    surface = race.get("surface") or "草地"
    track = race.get("track") or ("AWT" if surface == "全天候跑道" else "A")
    distance = int(race.get("distance") or 1200)

    spec = get_course_spec(venue_code, surface, track)
    wt_weather = (weather_track or {}).get("weather") or {}
    wt_track = (weather_track or {}).get("track") or {}

    raw_going = (race.get("going") or "").strip()
    if not raw_going:
        if surface == "全天候跑道":
            cand = str(wt_track.get("awt_going") or "")
        else:
            cand = str(wt_track.get("turf_going") or "")
        if cand and "待掛牌" not in cand:
            raw_going = cand

    wet_track_risk = bool(
        wt_weather.get("wet_track_risk")
        if "wet_track_risk" in wt_weather
        else wt_weather.get("has_rain_or_storm_warning")
    )
    strong_wind_advisory = bool(wt_weather.get("strong_wind_advisory"))
    strong_wind_note = str(wt_weather.get("strong_wind_note") or ("吹強風／留意直路風向" if strong_wind_advisory else ""))

    going_info = classify_going_condition(
        raw_going,
        surface=surface,
        penetrometer=wt_track.get("penetrometer") if surface != "全天候跑道" else None,
        clegg_hammer=wt_track.get("clegg_hammer") if surface == "全天候跑道" else None,
        rain_prob_pct=wt_weather.get("rain_prob_pct"),
        rain_mm_window=wt_weather.get("rain_window_mm"),
        rain_mm_24h=wt_weather.get("rain_24h_mm"),
        has_rain_warning=wet_track_risk,
    )

    wind_effect = str(wt_weather.get("wind_effect") or "")
    wind_impact_level = int(wt_weather.get("wind_impact_level") or 0)
    wind_note = str(wt_weather.get("wind_note") or "")

    notes: list[str] = [spec["bias_summary"]]
    if going_info["is_wet_awt"]:
        notes.append("泥地偏濕／濕慢地：前領及內檔馬着數擴大，後上馬受踢泥影響")
    elif going_info["wetness_level"] >= 2:
        notes.append("草地變化地／偏軟：體力消耗加快，優先參考變化地有實績馬匹")
    elif going_info["weather_rain_alert"]:
        notes.append(going_info["weather_rain_alert"])
    if wind_impact_level >= 1 and wind_note and (distance <= 1400 or venue_code == "ST"):
        notes.append(wind_note)
    elif strong_wind_advisory and strong_wind_note:
        notes.append(strong_wind_note)

    return {
        "course_label": spec["label"],
        "width_m": spec["width_m"],
        "straight_m": spec["straight_m"],
        "rail_shift_m": spec["rail_shift_m"],
        "narrowness": spec["narrowness"],
        "going_label": going_info["going_label"],
        "going_source": going_info["going_source"],
        "going_tone": going_info["tone"],
        "going_category": going_info["category"],
        "wetness_level": going_info["wetness_level"],
        "is_affected_going": going_info["is_affected_going"],
        "is_wet_awt": going_info["is_wet_awt"],
        "penetrometer": wt_track.get("penetrometer") if surface != "全天候跑道" else None,
        "clegg_hammer": wt_track.get("clegg_hammer") if surface == "全天候跑道" else None,
        "wind_effect": wind_effect,
        "wind_impact_level": wind_impact_level,
        "wind_note": wind_note,
        "wet_track_risk": wet_track_risk,
        "strong_wind_advisory": strong_wind_advisory,
        "strong_wind_note": strong_wind_note,
        "has_rain_or_storm_warning": wet_track_risk,
        "bias_note": "；".join(notes),
    }


def analyze_race(
    race: dict[str, Any],
    hist_stats: dict[str, Any],
    weights: dict[str, float] | None = None,
    beta: float = DEFAULT_BETA,
    weather_track: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Score every active runner in one HKJC race and output Win/Place/Quinella/QP predictions + Pace Map."""
    raw_runners = race.get("runners", [])
    runners, scratched_raw = filter_scratched_runners(raw_runners)
    scratched_entries = sorted(
        [_make_scratched_runner_entry(s) for s in scratched_raw],
        key=lambda x: int(x.get("horse_no") or 0),
    )
    scratched_nos = sorted(int(s["horse_no"]) for s in scratched_entries if s.get("horse_no") is not None)
    rno = int(race.get("race_no") or 0)
    r_scr_hash = compute_scratched_hash({rno: scratched_nos}) if rno else compute_scratched_hash({})
    n = len(runners)
    track_profile = _build_race_track_profile(race, weather_track)
    if n == 0:
        return {
            **race,
            "track_profile": track_profile,
            "field_size": 0,
            "active_field_size": 0,
            "declared_field_size": len(scratched_entries),
            "scratched_nos": scratched_nos,
            "scratched_count": len(scratched_entries),
            "scratched_hash": r_scr_hash,
            "needs_review": len(scratched_entries) > 0,
            "runners": scratched_entries,
            "pace": {},
            "recommendations": {},
        }

    w_cfg = dict(DEFAULT_WEIGHTS)
    if weights:
        w_cfg.update(weights)
    w_sum = sum(w_cfg.values()) or 1.0
    w_cfg = {k: v / w_sum for k, v in w_cfg.items()}

    venue_code = race.get("venue_code", "HV")
    surface = race.get("surface", "草地")
    track = race.get("track", "草地")
    distance = int(race.get("distance") or 1200)

    # 1. Assign running styles & build Race Pace Forecast
    dom_style = hist_stats.get("dominant_style", {})
    avg_kick_map = hist_stats.get("avg_late_gain", {})
    horse_runs_map = hist_stats.get("horse_runs", {})

    pace_buckets: dict[str, list[dict[str, Any]]] = {
        "領放": [],
        "跟前": [],
        "居中": [],
        "後上": [],
        "未知": [],
    }
    runner_styles: list[str] = []
    for r in runners:
        st = dom_style.get(r.get("brand_no", "")) or dom_style.get(r.get("horse_name", "")) or "未知"
        runner_styles.append(st)
        pace_buckets[st].append({"horse_no": r["horse_no"], "horse_name": r["horse_name"], "draw": r["draw"]})

    n_leaders = len(pace_buckets["領放"])
    n_front = n_leaders + len(pace_buckets["跟前"])
    if n_leaders <= 1 and n_front <= 3:
        pace_type = "偏慢步速"
        pace_hint = "領放／跟前馬較易控制步速，有利前置跑法"
    elif n_leaders >= 3 or n_front >= 6:
        pace_type = "偏快步速"
        pace_hint = "前段搶放馬多，中後段容易拉散，有利居中／後上馬追趕"
    else:
        pace_type = "正常步速"
        pace_hint = "早段步速均勻，前置與後上馬機會相對平衡"

    # Field averages using TRUE effective weight carried (handicap weight minus apprentice claim)
    eff_weights = [
        r.get("effective_weight")
        if r.get("effective_weight") is not None
        else max(103, (r.get("weight") or 125) - (r.get("claim") or 0))
        for r in runners
    ]
    avg_eff_weight = sum(eff_weights) / len(eff_weights)

    best_times = [r["best_time_sec"] for r in runners if r.get("best_time_sec")]
    fastest_time = min(best_times) if best_times else None

    jockeys = hist_stats.get("jockeys", {})
    trainers = hist_stats.get("trainers", {})
    combos = hist_stats.get("combos", {})

    # Detect whether this race has full HKJC RaceCard 3-6 run histories (vs short backtest window)
    field_has_veterans = any(
        sum(1 for x in (rr.get("last6") or []) if re.search(r"\d+", str(x))) >= 3
        for rr in runners
    )

    scored_runners: list[dict[str, Any]] = []
    for r, style, eff_w in zip(runners, runner_styles, eff_weights):
        tags: list[dict[str, str]] = []
        past_runs = (
            horse_runs_map.get(r.get("brand_no", ""))
            or horse_runs_map.get(r.get("horse_name", ""))
            or []
        )
        late_kick = avg_kick_map.get(r.get("brand_no", ""), avg_kick_map.get(r.get("horse_name", ""), 0.0))

        # Factor 1: Recent 6-run Form + Consistency (with Bayesian small-sample shrinkage on real racecards)
        last6_list = r.get("last6", []) or []
        starts_count = sum(1 for x in last6_list if re.search(r"\d+", str(x)))
        form_s, consistency_s, f_tags = _score_recent_form(
            last6_list,
            past_runs=past_runs,
            apply_rookie_shrinkage=field_has_veterans,
        )
        for ft in f_tags:
            tone = (
                "amber"
                if ("僅跑" in ft or "新馬" in ft)
                else ("emerald" if ("冠軍" in ft or "準繩" in ft or "回勇" in ft) else "sky")
            )
            tags.append({"text": ft, "tone": tone})

        # Factor 2: Horse Historical Market Strength + Class Drop / Rating Positioning
        mkt_cls_s, mc_tags = _score_market_and_class(r, race, past_runs)
        tags.extend(mc_tags)

        # Factor 3: Jockey Rating (overall blended with venue HV/ST specialty when available)
        j_info = jockeys.get(r.get("jockey", ""))
        if j_info:
            v_j = (j_info.get("by_venue") or {}).get(venue_code)
            sm_w = 0.55 * j_info["sm_win"] + 0.45 * v_j["sm_win"] if v_j else j_info["sm_win"]
            sm_p3 = 0.55 * j_info["sm_top3"] + 0.45 * v_j["sm_top3"] if v_j else j_info["sm_top3"]
            j_score = _clamp(28.0 + sm_w * 260.0 + sm_p3 * 105.0, 20.0, 96.0)
            if j_info["win_rate"] >= 0.14 and j_info["starts"] >= 15:
                tags.append({"text": f"強配 {r['jockey']}", "tone": "gold"})
            elif v_j and v_j["starts"] >= 8 and v_j["sm_win"] >= 0.14:
                tags.append({"text": f"{race.get('venue', '')}專家 {r['jockey']}", "tone": "gold"})
        else:
            j_score = 48.0

        # Factor 4: Trainer + Venue/AWT Specialty + Smoothed Jockey/Trainer Combo
        t_info = trainers.get(r.get("trainer", ""))
        if t_info:
            v_t = (t_info.get("by_venue") or {}).get(venue_code)
            t_sm_w = 0.55 * t_info["sm_win"] + 0.45 * v_t["sm_win"] if v_t else t_info["sm_win"]
            t_sm_p3 = 0.55 * t_info["sm_top3"] + 0.45 * v_t["sm_top3"] if v_t else t_info["sm_top3"]
            if surface == "全天候跑道" and t_info.get("awt_sm_top3"):
                t_sm_p3 = 0.55 * t_sm_p3 + 0.45 * t_info["awt_sm_top3"]
            t_score = _clamp(28.0 + t_sm_w * 240.0 + t_sm_p3 * 100.0, 20.0, 95.0)
        else:
            t_score = 48.0

        combo = combos.get(f"{r.get('jockey','')}|||{r.get('trainer','')}")
        if combo:
            c_sm = combo.get("sm_top3", combo["top3_rate"])
            if c_sm >= 0.36:
                t_score = _clamp(t_score + (c_sm - 0.255) * 45.0, 20.0, 98.0)
                if combo["top3_rate"] >= 0.42:
                    tags.append({"text": "騎練合拍", "tone": "gold"})

        # Factor 5: Venue x Surface x Rail x Distance x Going Draw Bias
        wetness_lvl = int(track_profile["wetness_level"])
        draw_s, draw_tag = _score_draw_bias(
            venue_code,
            surface,
            track,
            distance,
            r["draw"],
            n,
            wetness_level=wetness_lvl,
        )
        if draw_tag:
            tags.append({"text": draw_tag, "tone": "emerald" if ("有利" in draw_tag or "着數" in draw_tag) else "rose"})

        # Factor 6: Pace Fit + Closing Kick + Wet-Track / Wind Pace Adjustments
        pace_s = 50.0
        if pace_type == "偏慢步速":
            if style == "領放":
                # Lone leader from inside/mid draw gets extra tactical control
                pace_s = 82.0 if (n_leaders == 1 and r["draw"] <= 6) else 77.0
                tags.append({"text": "慢步速利放頭", "tone": "emerald"})
            elif style == "跟前":
                pace_s = 66.0
            elif style == "後上":
                pace_s = 36.0
        elif pace_type == "偏快步速":
            if style == "後上":
                pace_s = 76.0 + (5.0 if late_kick >= 0.18 else 0.0)
                tags.append({"text": "快步速利後上", "tone": "sky"})
            elif style == "居中":
                pace_s = 64.0 + (4.0 if late_kick >= 0.15 else 0.0)
            elif style == "領放":
                pace_s = 34.0 if r["draw"] >= 8 else 38.0
        else:
            # Normal pace: slight edge to proven strong closers or well-drawn stalkers
            if late_kick >= 0.20:
                pace_s = 58.0
                tags.append({"text": "末段強勁", "tone": "sky"})
            elif style == "跟前" and r["draw"] <= 5:
                pace_s = 56.0

        # Track & weather pace interactions (bounded to preserve Log-Loss calibration)
        if track_profile["is_wet_awt"]:
            if style == "領放":
                pace_s = _clamp(pace_s + 5.5, 20.0, 92.0)
                tags.append({"text": "濕泥利放頭", "tone": "emerald"})
            elif style == "跟前":
                pace_s = _clamp(pace_s + 3.5, 20.0, 92.0)
            elif style == "後上":
                pace_s = _clamp(pace_s - 4.5, 20.0, 92.0)
                tags.append({"text": "濕泥不利後上", "tone": "rose"})
        else:
            if wetness_lvl >= 2:
                if style == "領放":
                    pace_s = _clamp(pace_s - 2.5, 20.0, 92.0)
                elif style in ("跟前", "居中"):
                    pace_s = _clamp(pace_s + 1.5, 20.0, 92.0)
            if distance <= 1400 and int(track_profile["wind_impact_level"]) >= 2:
                if track_profile["wind_effect"] == "直路逆風":
                    if style == "領放":
                        pace_s = _clamp(pace_s - 3.5, 20.0, 92.0)
                        tags.append({"text": "強逆風考驗", "tone": "amber"})
                    elif style in ("居中", "後上"):
                        pace_s = _clamp(pace_s + 2.5, 20.0, 92.0)
                elif track_profile["wind_effect"] == "直路順風":
                    if style == "領放":
                        pace_s = _clamp(pace_s + 3.0, 20.0, 92.0)
                        tags.append({"text": "順風利帶放", "tone": "sky"})

        # Factor 7: True Effective Weight Carried (handicap - claim vs field mean)
        w_diff = avg_eff_weight - eff_w  # lighter carried weight = positive
        claim = r.get("claim") or 0
        rw_score = _clamp(50.0 + w_diff * 1.65, 22.0, 88.0)
        if claim >= 5:
            tags.append({"text": f"減{claim}磅(實負{eff_w})", "tone": "sky"})

        # Factor 8: Best Distance Time + Course/Distance Fit + Freshness + Age/Body Weight
        speed_s = 50.0
        if fastest_time and r.get("best_time_sec"):
            gap = r["best_time_sec"] - fastest_time
            speed_s = _clamp(80.0 - gap * 14.0, 25.0, 92.0)
            if gap <= 0.25:
                tags.append({"text": "同程最快", "tone": "amber"})

        # Course & Distance + Surface (AWT) proven record & large distance switch check
        cd_runs = [
            x
            for x in past_runs
            if x.get("venue_code") == venue_code
            and x.get("surface") == surface
            and x.get("distance") is not None
            and abs(int(x["distance"]) - distance) <= 150
        ]
        if cd_runs:
            cd_top3 = sum(1 for x in cd_runs if (x.get("place") or 99) <= 3)
            if cd_top3 >= 1:
                speed_s = _clamp(speed_s + min(12.0, cd_top3 * 6.0), 25.0, 96.0)
                if cd_top3 >= 2 or (len(cd_runs) >= 1 and cd_runs[-1]["place"] == 1):
                    tags.append({"text": "同場同程準", "tone": "emerald"})

        is_awt_debut = False
        if surface == "全天候跑道":
            awt_runs = [x for x in past_runs if x.get("surface") == "全天候跑道"]
            turf_runs = [x for x in past_runs if x.get("surface") != "全天候跑道"]
            awt_top3 = sum(1 for x in awt_runs if (x.get("place") or 99) <= 3)
            if awt_top3 >= 1:
                speed_s = _clamp(speed_s + min(9.0, 5.0 + awt_top3 * 2.0), 20.0, 96.0)
                tags.append({"text": "泥地有實績", "tone": "emerald"})
            elif not awt_runs and not r.get("best_time_sec"):
                is_awt_debut = True
                if len(turf_runs) >= 2:
                    speed_s = _clamp(speed_s - 5.5, 20.0, 96.0)
                tags.append({"text": "⚠️ 首戰泥地", "tone": "rose"})

        # Wet / rain-affected Going proven record check
        is_wet_unproven = False
        if wetness_lvl >= 1:
            wet_runs = [x for x in past_runs if x.get("affected_going")]
            wet_top3 = sum(1 for x in wet_runs if (x.get("place") or 99) <= 3)
            wet_top5 = sum(1 for x in wet_runs if (x.get("place") or 99) <= 5)
            wet_scale = 1.0 if wetness_lvl >= 2 else 0.6
            if wet_top3 >= 1:
                speed_s = _clamp(speed_s + min(10.0, (5.5 + wet_top3 * 2.0) * wet_scale), 20.0, 96.0)
                tags.insert(0, {"text": "🌧️ 變化地有實績", "tone": "emerald"})
            elif len(wet_runs) >= 2 and wet_top5 == 0:
                speed_s = _clamp(speed_s - 5.0 * wet_scale, 20.0, 96.0)
                tags.insert(0, {"text": "變化地戰績弱", "tone": "rose"})
            elif len(wet_runs) == 0 and wetness_lvl >= 2:
                is_wet_unproven = True
                if len(past_runs) >= 2:
                    speed_s = _clamp(speed_s - 2.5, 20.0, 96.0)
                    tags.insert(0, {"text": "變化地未經考驗", "tone": "amber"})

        if past_runs and past_runs[-1].get("distance"):
            dist_delta = abs(int(past_runs[-1]["distance"]) - distance)
            if dist_delta >= 400:
                speed_s = _clamp(speed_s - 3.5, 20.0, 96.0)
                tags.append({"text": f"大幅轉程({dist_delta}m)", "tone": "slate"})

        # Post-win heavy weight / big rating hike bounce check
        won_last = bool(last6_list) and str(last6_list[0]).strip() == "1"
        rc_val = int(r.get("rating_change") or 0)
        post_win_heavy_weight = bool(won_last and (eff_w >= avg_eff_weight + 4.0 or rc_val >= 7))
        if post_win_heavy_weight:
            tags.append({"text": "贏後加磅考驗", "tone": "amber"})

        days = r.get("days_since_last")
        if days is not None:
            if 10 <= days <= 35:
                speed_s = _clamp(speed_s + 4.0, 20.0, 96.0)
            elif days < 7:
                speed_s = _clamp(speed_s - 4.0, 20.0, 96.0)
                tags.append({"text": "匆匆再出", "tone": "slate"})
            elif days > 90:
                speed_s = _clamp(speed_s - 7.0, 20.0, 96.0)
                tags.append({"text": "久休復出", "tone": "slate"})

        age = r.get("age")
        if age is not None:
            if 3 <= age <= 5:
                speed_s = _clamp(speed_s + 2.0, 20.0, 96.0)
            elif age >= 8:
                speed_s = _clamp(speed_s - 4.0, 20.0, 96.0)

        bw_chg = r.get("body_weight_change") or 0
        if abs(bw_chg) >= 20:
            speed_s = _clamp(speed_s - 4.0, 20.0, 96.0)
            tags.append({"text": f"體重異動({bw_chg:+d})", "tone": "rose"})

        # Factor 9: Gear Change
        gear_s, gear_tag = _detect_gear_signal(r.get("gear", ""), r.get("last6", []))
        if gear_tag:
            tags.append({"text": gear_tag, "tone": "amber"})

        composite = (
            w_cfg["form"] * form_s
            + w_cfg["market_class"] * mkt_cls_s
            + w_cfg["jockey"] * j_score
            + w_cfg["trainer"] * t_score
            + w_cfg["draw"] * draw_s
            + w_cfg["pace"] * pace_s
            + w_cfg["weight"] * rw_score
            + w_cfg["speed_cd"] * speed_s
            + w_cfg["gear"] * gear_s
            + w_cfg["consistency"] * consistency_s
        )

        scored_runners.append(
            {
                **r,
                "effective_weight": eff_w,
                "starts_count": starts_count,
                "is_awt_debut": is_awt_debut,
                "is_wet_unproven": is_wet_unproven,
                "post_win_heavy_weight": post_win_heavy_weight,
                "style": style,
                "late_kick": late_kick,
                "score": round(composite, 1),
                "factors": {
                    "form": round(form_s, 1),
                    "market_class": round(mkt_cls_s, 1),
                    "jockey": round(j_score, 1),
                    "trainer": round(t_score, 1),
                    "draw": round(draw_s, 1),
                    "pace": round(pace_s, 1),
                    "weight": round(rw_score, 1),
                    "speed": round(speed_s, 1),
                    "gear": round(gear_s, 1),
                    "consistency": round(consistency_s, 1),
                },
                "jockey_win_pct": round(j_info["win_rate"] * 100, 1) if j_info else None,
                "trainer_win_pct": round(t_info["win_rate"] * 100, 1) if t_info else None,
                "tags": tags[:5],
            }
        )

    # Conditional Logit (Softmax) -> calibrated Win Probabilities
    max_s = max(x["score"] for x in scored_runners)
    exps = [math.exp(beta * (x["score"] - max_s)) for x in scored_runners]
    sum_exp = sum(exps)
    win_probs = [e / sum_exp for e in exps]

    place_spots = 3 if n >= 8 else 2
    place_probs = _discounted_harville_place_probs(win_probs, place_spots=place_spots)

    for r_obj, wp, pp in zip(scored_runners, win_probs, place_probs):
        r_obj["win_prob"] = round(wp, 4)
        r_obj["place_prob"] = round(pp, 4)
        r_obj["fair_win_odds"] = round(1.0 / max(wp, 0.005), 1)
        r_obj["fair_place_odds"] = round(1.0 / max(pp, 0.01), 2)

    # Sort by model rank
    ranked = sorted(scored_runners, key=lambda x: x["score"], reverse=True)
    for idx, r_obj in enumerate(ranked, start=1):
        r_obj["model_rank"] = idx

    # Count debutants (horses with zero HK starts) — races with >=3 debutants have high unexposed variance
    debutants_count = sum(1 for x in scored_runners if int(x.get("starts_count") or 0) == 0)

    # Compute Normalized Shannon Entropy to measure race competitiveness (重心分明 vs 混戰場次)
    entropy = -sum(p * math.log(max(p, 1e-12)) for p in win_probs)
    norm_entropy = entropy / math.log(max(2, n)) if n > 1 else 0.0
    if debutants_count >= 3:
        competitiveness = "新馬混戰"
    elif norm_entropy <= 0.87 or (ranked[0]["win_prob"] >= 0.24 and (len(ranked) < 2 or ranked[0]["score"] - ranked[1]["score"] >= 4.5)):
        competitiveness = "重心分明"
    elif norm_entropy >= 0.955 or ranked[0]["win_prob"] < 0.15:
        competitiveness = "混戰場次"
    else:
        competitiveness = "形勢均勻"

    # Identify Banker, Anchor Risk Guardrails, Dark Horse, and Top Quinella / QP recommendations
    banker = ranked[0] if ranked else None
    second = ranked[1] if len(ranked) > 1 else None
    margin = round(banker["score"] - second["score"], 1) if (banker and second) else 0.0

    anchor_risk_flags: list[str] = []
    if banker:
        bk_starts = int(banker.get("starts_count") or 0)
        if bk_starts < 3:
            anchor_risk_flags.append(f"少賽經驗（僅跑{bk_starts}仗）")
        if debutants_count >= 3:
            anchor_risk_flags.append(f"同場{debutants_count}匹初出新馬（未露底混戰）")
        if surface == "全天候跑道" and banker.get("is_awt_debut"):
            anchor_risk_flags.append("首戰泥地無同場地實績")
        if int(track_profile["wetness_level"]) >= 2 and banker.get("is_wet_unproven"):
            anchor_risk_flags.append("變化地／大雨變數（重心膽未有濕地實績）")
        if track_profile.get("wet_track_risk", track_profile.get("has_rain_or_storm_warning")):
            anchor_risk_flags.append("天文台暴雨／風暴警告生效（臨場場地變數高）")
        if banker.get("post_win_heavy_weight"):
            anchor_risk_flags.append("上仗贏馬後負重磅／大幅加分")
        if competitiveness in ("混戰場次", "新馬混戰") and not any("初出新馬" in x for x in anchor_risk_flags):
            anchor_risk_flags.append(f"{competitiveness}（變數偏高）")
    is_safe_anchor = bool(
        banker is not None
        and len(anchor_risk_flags) == 0
        and float(banker["win_prob"]) >= 0.18
        and margin >= 2.0
    )

    scratched_front_cnt = sum(
        1
        for s in scratched_entries
        if (dom_style.get(s.get("brand_no", "")) or dom_style.get(s.get("horse_name", "")) or "") in ("領放", "跟前")
    )
    gate_race_ctx = {
        "pace": {"type": pace_type, "hint": pace_hint, "buckets": pace_buckets},
        "debutants_count": debutants_count,
        "competitiveness": competitiveness,
        "entropy": round(norm_entropy, 4),
        "scratched_count": len(scratched_entries),
        "scratched_nos": scratched_nos,
        "scratched_front_runners_count": scratched_front_cnt,
        "runners": ranked + scratched_entries,
    }
    gate_info = evaluate_banker_overbet_gate(
        banker,
        gate_race_ctx,
        live_win_odds=None,
        live_ev=None,
        base_is_safe_anchor=is_safe_anchor,
        margin_over_2nd=margin,
        avg_eff_weight=avg_eff_weight,
    )
    if gate_info["downgrade_count"] >= 2:
        downgrade_flag = (
            f"防熱膽倒灶降級（符合{gate_info['downgrade_count']}項："
            + "＋".join(c["label"] for c in gate_info["downgrade_conditions"])
            + "）"
        )
        if downgrade_flag not in anchor_risk_flags:
            anchor_risk_flags.append(downgrade_flag)
    is_safe_anchor = bool(gate_info["is_safe_anchor"])

    # Dark horse: best-looking horse ranked #3..#6 with pace/draw/gear/class upside
    dark_horse = None
    for cand in ranked[2:6]:
        if any(t["tone"] in ("amber", "gold", "emerald") for t in cand["tags"]):
            dark_horse = cand
            break
    if not dark_horse and len(ranked) >= 4:
        dark_horse = ranked[3]

    quinellas, qp_pairs = _discounted_harville_exotics(ranked, top_k=min(6, n))
    pq_legs = [f"{r['horse_no']} {r['horse_name']}" for r in ranked[1:4]]
    legs_objs = [{"horse_no": int(r["horse_no"]), "horse_name": r["horse_name"]} for r in ranked[1:4]]

    return {
        **race,
        "going": track_profile["going_label"],
        "track_profile": track_profile,
        "field_size": n,
        "active_field_size": n,
        "declared_field_size": n + len(scratched_entries),
        "scratched_nos": scratched_nos,
        "scratched_count": len(scratched_entries),
        "scratched_front_runners_count": scratched_front_cnt,
        "scratched_hash": r_scr_hash,
        "needs_review": False,
        "debutants_count": debutants_count,
        "place_spots": place_spots,
        "entropy": round(norm_entropy, 4),
        "competitiveness": competitiveness,
        "pace": {
            "type": pace_type,
            "hint": pace_hint,
            "buckets": pace_buckets,
        },
        "recommendations": {
            "banker": {
                "horse_no": banker["horse_no"],
                "horse_name": banker["horse_name"],
                "score": banker["score"],
                "win_prob": banker["win_prob"],
                "place_prob": banker["place_prob"],
                "fair_win_odds": banker["fair_win_odds"],
                "model_fair_win_odds": gate_info["model_fair_win_odds"],
                "margin_over_2nd": margin,
                "starts_count": int(banker.get("starts_count") or 0),
                "style": banker.get("style", "未知"),
                "effective_weight": banker.get("effective_weight"),
                "rating_change": int(banker.get("rating_change") or 0),
                "post_win_heavy_weight": bool(banker.get("post_win_heavy_weight")),
                "is_safe_anchor": is_safe_anchor,
                "anchor_risk_flags": anchor_risk_flags,
                "gate_status": gate_info["gate_status"],
                "is_overbet_no_edge": gate_info["is_overbet_no_edge"],
                "overbet_reasons": gate_info["overbet_reasons"],
                "allow_win_q_banker": gate_info["allow_win_q_banker"],
                "recommended_action": gate_info["recommended_action"],
                "recommended_play": gate_info["recommended_play"],
                "confidence_tier": gate_info["confidence_tier"],
                "base_confidence_tier": gate_info["base_confidence_tier"],
                "downgrade_conditions": gate_info["downgrade_conditions"],
                "downgrade_codes": gate_info["downgrade_codes"],
                "downgrade_count": gate_info["downgrade_count"],
                "needs_review": False,
            } if banker else None,
            "legs": legs_objs,
            "dark_horse": {
                "horse_no": dark_horse["horse_no"],
                "horse_name": dark_horse["horse_name"],
                "score": dark_horse["score"],
                "win_prob": dark_horse["win_prob"],
                "place_prob": dark_horse["place_prob"],
                "fair_win_odds": dark_horse["fair_win_odds"],
                "tags": [t["text"] for t in dark_horse["tags"][:3]],
            } if dark_horse else None,
            "quinella_top": quinellas[:4],
            "qp_top": qp_pairs[:4],
            "banker_legs_str": (
                format_banker_legs_str(
                    int(banker["horse_no"]),
                    banker["horse_name"],
                    pq_legs,
                    gate_info=gate_info,
                    banker_invalidated=False,
                )
                if (banker and pq_legs)
                else ""
            ),
            "needs_review": False,
            "banker_invalidated": False,
            "scratched_banker": None,
            "review_alert": "",
            "legs_replaced": False,
            "scratched_legs": [],
            "replacement_legs": [],
            "legs_replacement_note": "",
        },
        "runners": ranked + scratched_entries,
    }


def apply_scratchings_to_race(
    race: dict[str, Any],
    extra_scratched_nos: set[int] | list[int] | None = None,
    scratched_reasons: dict[int, str] | None = None,
) -> dict[str, Any]:
    """
    Mark any newly scratched runners, exclude them via `filter_scratched_runners()`,
    re-normalize active model win & Discounted Harville place probabilities, recompute
    Quinella / QP exotics & banker/legs recommendations, and flag banker/leg invalidation.
    """
    reasons = scratched_reasons or {}
    extra_set = {int(x) for x in (extra_scratched_nos or []) if int(x) > 0}
    rec_prev = dict(race.get("recommendations") or {})
    prev_bk = rec_prev.get("banker") if isinstance(rec_prev.get("banker"), dict) else None
    prev_bk_no = int(prev_bk["horse_no"]) if (prev_bk and prev_bk.get("horse_no") is not None) else None
    prev_bk_name = str(prev_bk.get("horse_name") or "") if prev_bk else ""

    prev_legs_raw = rec_prev.get("legs")
    if isinstance(prev_legs_raw, list) and prev_legs_raw:
        prev_legs = [
            {"horse_no": int(x["horse_no"]), "horse_name": str(x.get("horse_name") or "")}
            for x in prev_legs_raw
            if isinstance(x, dict) and x.get("horse_no") is not None
        ]
    else:
        # Derive previous legs from pre-update active ranking order
        prev_active = [r for r in (race.get("runners") or []) if not r.get("scratched")]
        prev_legs = [
            {"horse_no": int(r["horse_no"]), "horse_name": str(r.get("horse_name") or "")}
            for r in prev_active
            if int(r["horse_no"]) != prev_bk_no
        ][:3]

    # Mark extra scratchings before filtering
    marked_runners: list[dict[str, Any]] = []
    for r in race.get("runners") or []:
        hno = int(r["horse_no"])
        if hno in extra_set or is_runner_scratched(r):
            marked_runners.append(_make_scratched_runner_entry(r, reason=reasons.get(hno, "")))
        else:
            item = dict(r)
            item["scratched"] = False
            item["status"] = "ACTIVE"
            marked_runners.append(item)

    active, scratched = filter_scratched_runners(marked_runners)
    scratched_entries = sorted(
        [_make_scratched_runner_entry(s, reason=reasons.get(int(s["horse_no"]), "")) for s in scratched],
        key=lambda x: int(x.get("horse_no") or 0),
    )
    scratched_set = {int(s["horse_no"]) for s in scratched_entries}
    scratched_nos = sorted(scratched_set)
    rno = int(race.get("race_no") or 0)
    r_scr_hash = compute_scratched_hash({rno: scratched_nos}) if rno else compute_scratched_hash({})

    # Count scratched front-runners BEFORE pruning pace buckets
    scratched_front_cnt = int(race.get("scratched_front_runners_count") or 0)
    pace = race.get("pace")
    if isinstance(pace, dict) and isinstance(pace.get("buckets"), dict):
        pruned_front = 0
        for bucket_name, items in pace["buckets"].items():
            if isinstance(items, list):
                if bucket_name in ("領放", "跟前"):
                    pruned_front += sum(1 for x in items if int(x.get("horse_no") or 0) in scratched_set)
                pace["buckets"][bucket_name] = [
                    x for x in items if int(x.get("horse_no") or 0) not in scratched_set
                ]
        scratched_front_cnt = max(scratched_front_cnt, pruned_front)
    scr_style_front = sum(1 for s in scratched_entries if str(s.get("style") or "") in ("領放", "跟前"))
    scratched_front_cnt = max(scratched_front_cnt, scr_style_front)
    race["scratched_front_runners_count"] = scratched_front_cnt

    n = len(active)
    place_spots = 3 if n >= 8 else 2

    if n > 0:
        # Re-normalize active model win probabilities to sum strictly to 1.0
        raw_wp = [max(1e-6, float(r.get("win_prob") or 0.0)) for r in active]
        wp_sum = sum(raw_wp) or 1.0
        norm_wp = [p / wp_sum for p in raw_wp]
        place_probs = _discounted_harville_place_probs(norm_wp, place_spots=place_spots)

        for r_obj, wp, pp in zip(active, norm_wp, place_probs):
            r_obj["win_prob"] = round(wp, 4)
            r_obj["place_prob"] = round(pp, 4)
            r_obj["fair_win_odds"] = round(1.0 / max(wp, 0.005), 1)
            r_obj["fair_place_odds"] = round(1.0 / max(pp, 0.01), 2)

        active.sort(key=lambda x: (float(x.get("score") or 0.0), float(x.get("win_prob") or 0.0)), reverse=True)
        for idx, r_obj in enumerate(active, start=1):
            r_obj["model_rank"] = idx

        entropy = -sum(p * math.log(max(p, 1e-12)) for p in norm_wp)
        norm_entropy = entropy / math.log(max(2, n)) if n > 1 else 0.0
        race["entropy"] = round(norm_entropy, 4)
    else:
        race["entropy"] = 0.0

    # Check banker & leg invalidation
    banker_invalidated = bool(
        rec_prev.get("banker_invalidated")
        or (prev_bk_no is not None and prev_bk_no in scratched_set)
    )
    scratched_banker = rec_prev.get("scratched_banker")
    if prev_bk_no is not None and prev_bk_no in scratched_set:
        scratched_banker = {"horse_no": prev_bk_no, "horse_name": prev_bk_name}

    review_alert = ""
    if banker_invalidated and scratched_banker:
        review_alert = (
            f"原推薦重心膽 #{scratched_banker['horse_no']} {scratched_banker['horse_name']} 已退出，"
            f"本場需重新審視（已停用舊飛並改以活躍馬重算）"
        )

    new_bk_runner = active[0] if active else None
    sec_runner = active[1] if len(active) > 1 else None
    new_legs_runners = active[1:4]
    new_legs_objs = [{"horse_no": int(r["horse_no"]), "horse_name": r["horse_name"]} for r in new_legs_runners]
    new_legs_nos = {x["horse_no"] for x in new_legs_objs}
    prev_legs_nos = {x["horse_no"] for x in prev_legs}

    scratched_legs = [x for x in prev_legs if x["horse_no"] in scratched_set]
    replacement_legs = [x for x in new_legs_objs if x["horse_no"] not in prev_legs_nos] if scratched_legs else []
    legs_replaced = bool(scratched_legs)
    legs_replacement_note = ""
    if scratched_legs:
        rem_str = "、".join(f"#{x['horse_no']} {x['horse_name']}" for x in scratched_legs)
        if replacement_legs:
            rep_str = "、".join(f"#{x['horse_no']} {x['horse_name']}" for x in replacement_legs)
            legs_replacement_note = f"原拖腳 {rem_str} 已退出，已自動剔除並替換為 {rep_str}"
        else:
            legs_replacement_note = f"原拖腳 {rem_str} 已退出，已自動剔除"

    # Recompute exotics & dark horse strictly on active runners
    quinellas, qp_pairs = _discounted_harville_exotics(active, top_k=min(6, n))
    dark_horse = None
    for cand in active[2:6]:
        if any(t.get("tone") in ("amber", "gold", "emerald") for t in (cand.get("tags") or [])):
            dark_horse = cand
            break
    if not dark_horse and len(active) >= 4:
        dark_horse = active[3]

    new_banker_obj = None
    gate_info_scr: dict[str, Any] | None = None
    if new_bk_runner is not None:
        margin = round(
            float(new_bk_runner.get("score") or 0.0) - (float(sec_runner.get("score") or 0.0) if sec_runner else 0.0),
            1,
        )
        base_flags = list((prev_bk or {}).get("anchor_risk_flags") or []) if (prev_bk_no == int(new_bk_runner["horse_no"])) else []
        if banker_invalidated:
            inv_flag = f"原推薦重心膽 #{scratched_banker['horse_no']} {scratched_banker['horse_name']} 已退出（需重新審視，勿沿用舊飛）"
            if inv_flag not in base_flags:
                base_flags.insert(0, inv_flag)
        base_safe = (
            False
            if banker_invalidated
            else bool(
                len(base_flags) == 0
                and float(new_bk_runner["win_prob"]) >= 0.18
                and margin >= 2.0
            )
        )
        race_ctx_scr = {
            **race,
            "scratched_nos": scratched_nos,
            "scratched_count": len(scratched_entries),
            "scratched_front_runners_count": scratched_front_cnt,
            "debutants_count": sum(1 for x in active if int(x.get("starts_count") or 0) == 0),
            "runners": active + scratched_entries,
        }
        gate_info_scr = evaluate_banker_overbet_gate(
            new_bk_runner,
            race_ctx_scr,
            live_win_odds=new_bk_runner.get("live_win_odds"),
            live_ev=new_bk_runner.get("live_ev"),
            base_is_safe_anchor=base_safe,
            margin_over_2nd=margin,
            banker_invalidated=banker_invalidated,
        )
        if gate_info_scr["is_overbet_no_edge"]:
            ob_flag = "防熱膽倒灶：OVERBET_NO_EDGE（" + "；".join(gate_info_scr["overbet_reasons"]) + "）"
            if not any("OVERBET_NO_EDGE" in x for x in base_flags):
                base_flags.insert(0, ob_flag)
        elif gate_info_scr["downgrade_count"] >= 2:
            dg_flag = (
                f"防熱膽倒灶降級（符合{gate_info_scr['downgrade_count']}項："
                + "＋".join(c["label"] for c in gate_info_scr["downgrade_conditions"])
                + "）"
            )
            if not any("防熱膽倒灶降級" in x for x in base_flags):
                base_flags.append(dg_flag)
        is_safe = bool(gate_info_scr["is_safe_anchor"])
        new_banker_obj = {
            "horse_no": int(new_bk_runner["horse_no"]),
            "horse_name": new_bk_runner["horse_name"],
            "score": new_bk_runner.get("score"),
            "win_prob": new_bk_runner["win_prob"],
            "place_prob": new_bk_runner["place_prob"],
            "fair_win_odds": new_bk_runner["fair_win_odds"],
            "model_fair_win_odds": gate_info_scr["model_fair_win_odds"],
            "margin_over_2nd": margin,
            "starts_count": int(new_bk_runner.get("starts_count") or 0),
            "style": new_bk_runner.get("style", "未知"),
            "effective_weight": new_bk_runner.get("effective_weight"),
            "rating_change": int(new_bk_runner.get("rating_change") or 0),
            "post_win_heavy_weight": bool(new_bk_runner.get("post_win_heavy_weight")),
            "is_safe_anchor": is_safe,
            "anchor_risk_flags": base_flags,
            "gate_status": gate_info_scr["gate_status"],
            "is_overbet_no_edge": gate_info_scr["is_overbet_no_edge"],
            "overbet_reasons": gate_info_scr["overbet_reasons"],
            "allow_win_q_banker": gate_info_scr["allow_win_q_banker"],
            "recommended_action": gate_info_scr["recommended_action"],
            "recommended_play": gate_info_scr["recommended_play"],
            "confidence_tier": gate_info_scr["confidence_tier"],
            "base_confidence_tier": gate_info_scr["base_confidence_tier"],
            "downgrade_conditions": gate_info_scr["downgrade_conditions"],
            "downgrade_codes": gate_info_scr["downgrade_codes"],
            "downgrade_count": gate_info_scr["downgrade_count"],
            "needs_review": banker_invalidated,
        }

    pq_legs_str = [f"{r['horse_no']} {r['horse_name']}" for r in new_legs_runners]
    banker_legs_str = (
        format_banker_legs_str(
            int(new_bk_runner["horse_no"]),
            new_bk_runner["horse_name"],
            pq_legs_str,
            gate_info=gate_info_scr,
            banker_invalidated=banker_invalidated,
        )
        if (new_bk_runner and pq_legs_str)
        else ""
    )

    race["field_size"] = n
    race["active_field_size"] = n
    race["declared_field_size"] = n + len(scratched_entries)
    race["place_spots"] = place_spots
    race["scratched_nos"] = scratched_nos
    race["scratched_count"] = len(scratched_entries)
    race["scratched_hash"] = r_scr_hash
    race["needs_review"] = banker_invalidated
    race["debutants_count"] = sum(1 for x in active if int(x.get("starts_count") or 0) == 0)
    race["runners"] = active + scratched_entries
    race["recommendations"] = {
        **rec_prev,
        "banker": new_banker_obj,
        "legs": new_legs_objs,
        "dark_horse": {
            "horse_no": int(dark_horse["horse_no"]),
            "horse_name": dark_horse["horse_name"],
            "score": dark_horse.get("score"),
            "win_prob": dark_horse["win_prob"],
            "place_prob": dark_horse["place_prob"],
            "fair_win_odds": dark_horse["fair_win_odds"],
            "tags": [t.get("text", "") for t in (dark_horse.get("tags") or [])[:3]],
        } if dark_horse else None,
        "quinella_top": quinellas[:4],
        "qp_top": qp_pairs[:4],
        "banker_legs_str": banker_legs_str,
        "needs_review": banker_invalidated,
        "banker_invalidated": banker_invalidated,
        "scratched_banker": scratched_banker,
        "review_alert": review_alert,
        "legs_replaced": legs_replaced,
        "scratched_legs": scratched_legs,
        "replacement_legs": replacement_legs,
        "legs_replacement_note": legs_replacement_note,
    }
    return race


def analyze_full_meeting(
    meeting_data: dict[str, Any],
    recent_results: list[dict[str, Any]],
    weights: dict[str, float] | None = None,
    beta: float = DEFAULT_BETA,
    weather_track: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze every race in the upcoming HKJC meeting and compile Day's Best Bets."""
    hist_stats = build_history_stats(recent_results)
    races_raw = meeting_data.get("races", [])
    m_info = meeting_data.get("meeting", {}) or {}

    if weather_track is None:
        turf_trks = [r.get("track") for r in races_raw if r.get("surface") != "全天候跑道" and r.get("track")]
        dom_trk = turf_trks[0] if turf_trks else ("AWT" if any(r.get("surface") == "全天候跑道" for r in races_raw) else "A")
        effective_wt = compile_weather_track_summary(
            venue_code=m_info.get("venue_code") or "ST",
            meeting_date=m_info.get("date") or "",
            dominant_track=dom_trk,
            has_awt_races=any(r.get("surface") == "全天候跑道" for r in races_raw),
            racecard_turf_going=next((r.get("going") for r in races_raw if r.get("surface") != "全天候跑道" and r.get("going")), ""),
            racecard_awt_going=next((r.get("going") for r in races_raw if r.get("surface") == "全天候跑道" and r.get("going")), ""),
        )
    else:
        effective_wt = weather_track

    analyzed_races = [
        analyze_race(r, hist_stats, weights=weights, beta=beta, weather_track=effective_wt)
        for r in races_raw
    ]
    analyzed_races.sort(key=lambda x: x["race_no"])

    # Rank Day's Best Bankers prioritizing strict `is_safe_anchor` over high-risk rookie/debutant races
    best_bets = []
    for r in analyzed_races:
        bk = r.get("recommendations", {}).get("banker")
        if not bk:
            continue
        entropy_adj = (1.0 - float(r.get("entropy") or 0.92)) * 40.0
        risk_flags = list(bk.get("anchor_risk_flags") or [])
        gate_penalty = 16.0 if bk.get("is_overbet_no_edge") else (int(bk.get("downgrade_count") or 0) * 6.0)
        risk_penalty = len(risk_flags) * 9.0 + gate_penalty
        confidence = round(
            max(5.0, bk["win_prob"] * 100.0 + bk["margin_over_2nd"] * 1.5 + entropy_adj - risk_penalty),
            1,
        )
        best_bets.append(
            {
                "race_no": r["race_no"],
                "race_name": r["race_name"],
                "post_time": r["post_time"],
                "distance": r["distance"],
                "race_class": r["race_class"],
                "surface": r.get("surface", "草地"),
                "going": r.get("going", ""),
                "pace_type": r["pace"]["type"],
                "competitiveness": r.get("competitiveness", "形勢均勻"),
                "debutants_count": int(r.get("debutants_count") or 0),
                "confidence": confidence,
                **bk,
                "legs_str": r["recommendations"]["banker_legs_str"],
                "dark_horse": r["recommendations"]["dark_horse"],
            }
        )
    best_bets.sort(
        key=lambda x: (
            1 if x.get("is_safe_anchor") else 0,
            1 if x.get("allow_win_q_banker", True) else 0,
            x["confidence"],
        ),
        reverse=True,
    )

    meeting_scr_hash = compute_scratched_hash(analyzed_races)
    m_date = str(m_info.get("date") or "")
    m_venue_code = str(m_info.get("venue_code") or "HK")
    meeting_cache_key = build_cache_key(m_date, m_venue_code, meeting_scr_hash)
    m_out = {
        **m_info,
        "scratched_hash": meeting_scr_hash,
        "cache_key": meeting_cache_key,
    }
    scr_by_race = {
        str(r["race_no"]): r.get("scratched_nos", [])
        for r in analyzed_races
        if r.get("scratched_nos")
    }

    return {
        "ok": True,
        "model_version": "v2.2 (Weather & Track Conditions + Bayesian Shrinkage + Anchor Risk Guards + Discounted Harville)",
        "meeting": m_out,
        "scratched_hash": meeting_scr_hash,
        "cache_key": meeting_cache_key,
        "scratched_summary": {
            "total_scratched": sum(len(v) for v in scr_by_race.values()),
            "by_race": scr_by_race,
            "needs_review_races": [r["race_no"] for r in analyzed_races if r.get("needs_review")],
            "legs_replaced_races": [
                r["race_no"]
                for r in analyzed_races
                if (r.get("recommendations") or {}).get("legs_replaced")
            ],
        },
        "weather_track": effective_wt,
        "history_summary": {
            "total_starts": len(recent_results),
            "meetings_analyzed": len({x["date"] for x in recent_results}),
        },
        "best_bets": best_bets,
        "races": analyzed_races,
        "jockey_board": hist_stats["jockey_board"],
        "trainer_board": hist_stats["trainer_board"],
    }
