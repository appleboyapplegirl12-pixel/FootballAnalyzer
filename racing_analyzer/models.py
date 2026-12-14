"""8-Factor HKJC Horse Racing Quantitative Model (Conditional Logit + Harville)."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def build_history_stats(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Build Empirical-Bayes smoothed Jockey, Trainer, Combo, and Horse running style stats."""
    j_starts: Counter[str] = Counter()
    j_wins: Counter[str] = Counter()
    j_top3: Counter[str] = Counter()

    t_starts: Counter[str] = Counter()
    t_wins: Counter[str] = Counter()
    t_top3: Counter[str] = Counter()

    jt_starts: Counter[tuple[str, str]] = Counter()
    jt_top3: Counter[tuple[str, str]] = Counter()

    horse_styles: dict[str, list[str]] = defaultdict(list)
    horse_recent_odds: dict[str, list[float]] = defaultdict(list)

    for r in results:
        pla = r.get("place") or 99
        j = r.get("jockey") or ""
        t = r.get("trainer") or ""
        if j:
            j_starts[j] += 1
            if pla == 1:
                j_wins[j] += 1
            if pla <= 3:
                j_top3[j] += 1
        if t:
            t_starts[t] += 1
            if pla == 1:
                t_wins[t] += 1
            if pla <= 3:
                t_top3[t] += 1
        if j and t:
            jt_starts[(j, t)] += 1
            if pla <= 3:
                jt_top3[(j, t)] += 1

        # Track horse style by brand_no and horse_name
        style = r.get("style")
        for key in (r.get("brand_no"), r.get("horse_name")):
            if key and style and style != "未知":
                horse_styles[key].append(style)
            if key and r.get("win_odds"):
                horse_recent_odds[key].append(float(r["win_odds"]))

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
        jockeys[j] = {
            "name": j,
            "starts": n,
            "wins": w,
            "top3": p3,
            "win_rate": round(w / n, 4),
            "top3_rate": round(p3 / n, 4),
            "sm_win": round(sm_w, 4),
            "sm_top3": round(sm_p3, 4),
        }

    trainers: dict[str, dict[str, Any]] = {}
    for t, n in t_starts.items():
        w = t_wins[t]
        p3 = t_top3[t]
        sm_w = (w + m_prior * p_win_prior) / (n + m_prior)
        sm_p3 = (p3 + m_prior * p_top3_prior) / (n + m_prior)
        trainers[t] = {
            "name": t,
            "starts": n,
            "wins": w,
            "top3": p3,
            "win_rate": round(w / n, 4),
            "top3_rate": round(p3 / n, 4),
            "sm_win": round(sm_w, 4),
            "sm_top3": round(sm_p3, 4),
        }

    combos: dict[str, dict[str, Any]] = {}
    for (j, t), n in jt_starts.items():
        if n >= 3:
            p3 = jt_top3[(j, t)]
            combos[f"{j}|||{t}"] = {
                "starts": n,
                "top3": p3,
                "top3_rate": round(p3 / n, 4),
            }

    # Determine dominant running style per horse (recent 3 runs)
    dominant_style: dict[str, str] = {}
    for k, styles in horse_styles.items():
        recent = styles[-3:]
        cnt = Counter(recent)
        dominant_style[k] = cnt.most_common(1)[0][0]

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
        "jockey_board": jockey_board[:25],
        "trainer_board": trainer_board[:25],
    }


def _score_recent_form(last6: list[str]) -> tuple[float, list[str]]:
    """Score last 6 runs (leftmost = most recent in HKJC RaceCard)."""
    if not last6:
        return 46.0, ["初出新馬"]

    place_points = {1: 100.0, 2: 84.0, 3: 70.0, 4: 58.0, 5: 48.0, 6: 40.0, 7: 33.0, 8: 27.0}
    decay_weights = [0.34, 0.24, 0.16, 0.11, 0.08, 0.07]

    num_sum = 0.0
    den_sum = 0.0
    parsed_runs: list[int] = []
    for idx, raw in enumerate(last6[:6]):
        m = re.search(r"\d+", raw)
        if not m:
            continue
        pla = int(m.group(0))
        parsed_runs.append(pla)
        pts = place_points.get(pla, max(12.0, 25.0 - (pla - 8) * 2.5))
        w = decay_weights[idx]
        num_sum += w * pts
        den_sum += w

    if den_sum <= 0:
        return 46.0, []

    score = num_sum / den_sum
    tags: list[str] = []
    if parsed_runs and parsed_runs[0] == 1:
        score += 5.0
        tags.append("上仗冠軍")
    elif parsed_runs and parsed_runs[0] <= 3:
        score += 2.5
        tags.append(f"上仗第{parsed_runs[0]}")

    recent3_top3 = sum(1 for p in parsed_runs[:3] if p <= 3)
    if recent3_top3 >= 2:
        score += 4.0
        tags.append("近3仗準繩")
    return _clamp(score, 15.0, 99.0), tags


def _score_draw_bias(venue_code: str, surface: str, distance: int, draw: int, field_size: int) -> tuple[float, str | None]:
    """HKJC venue x distance draw bias score (0-100, 50 = neutral)."""
    rel = (draw - 1) / max(1, field_size - 1)  # 0.0 = rail (draw 1), 1.0 = widest draw

    # Sha Tin 1000m straight course: OUTSIDE draws strongly favored!
    if venue_code == "ST" and surface == "草地" and distance == 1000:
        score = 32.0 + rel * 44.0
        if draw >= max(9, field_size - 3):
            return _clamp(score, 20, 88), "直路外檔着數"
        if draw <= 3:
            return _clamp(score, 20, 88), "直路內檔蝕位"
        return _clamp(score, 20, 88), None

    # Happy Valley: tight turns -> INNER draws strongly favored!
    if venue_code == "HV":
        strength = 38.0 if distance in (1000, 1200, 1650) else 28.0
        score = (50.0 + strength * 0.55) - rel * strength
        if draw <= 4:
            return _clamp(score, 20, 88), "谷草有利內檔"
        if draw >= max(10, field_size - 2):
            return _clamp(score, 20, 88), "谷草大外檔蝕"
        return _clamp(score, 20, 88), None

    # Sha Tin turns & All-Weather Track: moderate inner-to-mid draw advantage
    strength = 26.0 if distance <= 1650 else 16.0
    score = (50.0 + strength * 0.45) - rel * strength
    if draw <= 4 and distance <= 1650:
        return _clamp(score, 25, 82), "有利內檔"
    if draw >= max(12, field_size - 1) and distance <= 1650:
        return _clamp(score, 25, 82), "外檔略蝕"
    return _clamp(score, 25, 82), None


def _detect_gear_signal(gear: str) -> tuple[float, str | None]:
    """Detect first-time or re-applied positive HKJC gear changes (e.g. B1, CP1, TT1, V1)."""
    g = (gear or "").upper()
    if not g or g == "-":
        return 50.0, None
    tokens = [t.strip() for t in re.split(r"[/,\s]+", g) if t.strip()]
    first_map = {
        "B1": (74.0, "初戴眼罩 B1"),
        "CP1": (70.0, "初戴羊毛面箍 CP1"),
        "V1": (68.0, "初戴開縫眼罩 V1"),
        "TT1": (66.0, "初綁舌帶 TT1"),
        "P1": (65.0, "初戴防沙眼罩 P1"),
        "XB1": (64.0, "初戴交叉鼻箍"),
        "B2": (64.0, "重戴眼罩 B2"),
    }
    for tok in tokens:
        if tok in first_map:
            return first_map[tok]
    return 52.0, None


def _harville_place_probs(win_probs: list[float], place_spots: int = 3) -> list[float]:
    """Compute exact Place probabilities (Top 3 or Top 2) via Harville formula."""
    n = len(win_probs)
    if n <= place_spots:
        return [1.0 for _ in win_probs]

    # Exact Harville for Top 2 & Top 3 (n <= 14 -> O(n^3) = ~2700 ops, <0.2ms!)
    place_p = [0.0] * n
    for i in range(n):
        pi = win_probs[i]
        p2 = 0.0
        p3 = 0.0
        for j in range(n):
            if j == i:
                continue
            pj = win_probs[j]
            rem1 = max(1e-9, 1.0 - pj)
            p_j_then_i = pj * (pi / rem1)
            p2 += p_j_then_i
            if place_spots >= 3:
                for k in range(n):
                    if k == i or k == j:
                        continue
                    pk = win_probs[k]
                    rem2 = max(1e-9, 1.0 - pj - pk)
                    p3 += pj * (pk / rem1) * (pi / rem2)
        place_p[i] = _clamp(pi + p2 + (p3 if place_spots >= 3 else 0.0), 0.01, 0.99)
    return place_p


def _harville_quinella_pairs(
    runners_scored: list[dict[str, Any]], top_k: int = 6
) -> list[dict[str, Any]]:
    """Compute top Quinella (連贏: top 2 in either order) probabilities via Harville."""
    cands = runners_scored[:top_k]
    pairs = []
    for a_idx in range(len(cands)):
        for b_idx in range(a_idx + 1, len(cands)):
            ra, rb = cands[a_idx], cands[b_idx]
            pa, pb = ra["win_prob"], rb["win_prob"]
            q_prob = pa * (pb / max(1e-9, 1.0 - pa)) + pb * (pa / max(1e-9, 1.0 - pb))
            pairs.append(
                {
                    "pair": f"{ra['horse_no']} {ra['horse_name']} + {rb['horse_no']} {rb['horse_name']}",
                    "nos": [ra["horse_no"], rb["horse_no"]],
                    "prob": round(q_prob, 4),
                    "fair_odds": round(1.0 / max(q_prob, 0.005), 1),
                }
            )
    pairs.sort(key=lambda x: x["prob"], reverse=True)
    return pairs[:5]


def analyze_race(race: dict[str, Any], hist_stats: dict[str, Any]) -> dict[str, Any]:
    """Score every runner in one HKJC race and output Win/Place/Quinella predictions + Pace Map."""
    runners = race.get("runners", [])
    n = len(runners)
    if n == 0:
        return {**race, "runners": [], "pace": {}, "recommendations": {}}

    venue_code = race.get("venue_code", "HV")
    surface = race.get("surface", "草地")
    distance = int(race.get("distance") or 1200)

    # 1. Assign running styles & build Race Pace Forecast
    dom_style = hist_stats.get("dominant_style", {})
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

    # Field averages for relative weight & best time
    weights = [r.get("weight") or 125 for r in runners]
    avg_weight = sum(weights) / len(weights)
    best_times = [r["best_time_sec"] for r in runners if r.get("best_time_sec")]
    fastest_time = min(best_times) if best_times else None

    jockeys = hist_stats.get("jockeys", {})
    trainers = hist_stats.get("trainers", {})
    combos = hist_stats.get("combos", {})

    scored_runners: list[dict[str, Any]] = []
    for r, style in zip(runners, runner_styles):
        tags: list[dict[str, str]] = []

        # Factor 1: Recent 6-run Form (26%)
        form_s, f_tags = _score_recent_form(r.get("last6", []))
        for ft in f_tags:
            tags.append({"text": ft, "tone": "emerald" if "冠軍" in ft or "準繩" in ft else "sky"})

        # Factor 2: Jockey Rating (18%)
        j_info = jockeys.get(r.get("jockey", ""))
        if j_info:
            j_score = _clamp(28.0 + j_info["sm_win"] * 260.0 + j_info["sm_top3"] * 105.0, 20.0, 96.0)
            if j_info["win_rate"] >= 0.14 and j_info["starts"] >= 15:
                tags.append({"text": f"強配 {r['jockey']}", "tone": "gold"})
        else:
            j_score = 48.0

        # Factor 3: Trainer + Jockey/Trainer Combo (14%)
        t_info = trainers.get(r.get("trainer", ""))
        if t_info:
            t_score = _clamp(28.0 + t_info["sm_win"] * 240.0 + t_info["sm_top3"] * 100.0, 20.0, 95.0)
        else:
            t_score = 48.0
        combo = combos.get(f"{r.get('jockey','')}|||{r.get('trainer','')}")
        if combo and combo["top3_rate"] >= 0.42:
            t_score = _clamp(t_score + 10.0, 20.0, 98.0)
            tags.append({"text": "騎練合拍", "tone": "gold"})

        # Factor 4: Venue x Distance Draw Bias (12%)
        draw_s, draw_tag = _score_draw_bias(venue_code, surface, distance, r["draw"], n)
        if draw_tag:
            tags.append({"text": draw_tag, "tone": "emerald" if "有利" in draw_tag or "着數" in draw_tag else "rose"})

        # Factor 5: Pace Fit (10%)
        pace_s = 50.0
        if pace_type == "偏慢步速":
            if style == "領放":
                pace_s = 78.0
                tags.append({"text": "慢步速利放頭", "tone": "emerald"})
            elif style == "跟前":
                pace_s = 66.0
            elif style == "後上":
                pace_s = 36.0
        elif pace_type == "偏快步速":
            if style == "後上":
                pace_s = 76.0
                tags.append({"text": "快步速利後上", "tone": "sky"})
            elif style == "居中":
                pace_s = 64.0
            elif style == "領放":
                pace_s = 36.0

        # Factor 6: Rating Momentum & Weight Carried (10%)
        rc = r.get("rating_change") or 0
        w_diff = avg_weight - (r.get("weight") or 125)  # lighter weight = positive
        claim = r.get("claim") or 0
        rw_score = _clamp(50.0 + w_diff * 1.4 + claim * 1.1 + (4.0 if rc >= 3 else (-2.0 if rc <= -3 else 0.0)), 22.0, 88.0)
        if claim >= 5:
            tags.append({"text": f"減{claim}磅", "tone": "sky"})

        # Factor 7: Best Distance Time & Freshness (6%)
        speed_s = 50.0
        if fastest_time and r.get("best_time_sec"):
            gap = r["best_time_sec"] - fastest_time
            speed_s = _clamp(80.0 - gap * 14.0, 25.0, 92.0)
            if gap <= 0.25:
                tags.append({"text": "同程最快", "tone": "amber"})
        days = r.get("days_since_last")
        if days is not None:
            if 10 <= days <= 35:
                speed_s = _clamp(speed_s + 4.0, 25.0, 95.0)
            elif days > 90:
                speed_s = _clamp(speed_s - 7.0, 20.0, 95.0)
                tags.append({"text": "久休復出", "tone": "slate"})

        # Factor 8: Gear Change (4%)
        gear_s, gear_tag = _detect_gear_signal(r.get("gear", ""))
        if gear_tag:
            tags.append({"text": gear_tag, "tone": "amber"})

        composite = (
            0.26 * form_s
            + 0.18 * j_score
            + 0.14 * t_score
            + 0.12 * draw_s
            + 0.10 * pace_s
            + 0.10 * rw_score
            + 0.06 * speed_s
            + 0.04 * gear_s
        )

        scored_runners.append(
            {
                **r,
                "style": style,
                "score": round(composite, 1),
                "factors": {
                    "form": round(form_s, 1),
                    "jockey": round(j_score, 1),
                    "trainer": round(t_score, 1),
                    "draw": round(draw_s, 1),
                    "pace": round(pace_s, 1),
                    "weight": round(rw_score, 1),
                    "speed": round(speed_s, 1),
                    "gear": round(gear_s, 1),
                },
                "jockey_win_pct": round(j_info["win_rate"] * 100, 1) if j_info else None,
                "trainer_win_pct": round(t_info["win_rate"] * 100, 1) if t_info else None,
                "tags": tags[:5],
            }
        )

    # Conditional Logit (Softmax) -> calibrated Win Probabilities
    # Temperature beta=0.095 produces realistic HKJC Win prob spread (~2% to ~32%)
    beta = 0.095
    max_s = max(x["score"] for x in scored_runners)
    exps = [math.exp(beta * (x["score"] - max_s)) for x in scored_runners]
    sum_exp = sum(exps)
    win_probs = [e / sum_exp for e in exps]

    place_spots = 3 if n >= 8 else 2
    place_probs = _harville_place_probs(win_probs, place_spots=place_spots)

    for r_obj, wp, pp in zip(scored_runners, win_probs, place_probs):
        r_obj["win_prob"] = round(wp, 4)
        r_obj["place_prob"] = round(pp, 4)
        r_obj["fair_win_odds"] = round(1.0 / max(wp, 0.005), 1)
        r_obj["fair_place_odds"] = round(1.0 / max(pp, 0.01), 2)

    # Sort by model rank
    ranked = sorted(scored_runners, key=lambda x: x["score"], reverse=True)
    for idx, r_obj in enumerate(ranked, start=1):
        r_obj["model_rank"] = idx

    # Identify Banker, Dark Horse, and Top Quinella/PQ recommendations
    banker = ranked[0] if ranked else None
    second = ranked[1] if len(ranked) > 1 else None
    margin = round(banker["score"] - second["score"], 1) if (banker and second) else 0.0

    # Dark horse: best-looking horse ranked #3..#6 with pace/draw/gear upside
    dark_horse = None
    for cand in ranked[2:6]:
        if any(t["tone"] in ("amber", "gold", "emerald") for t in cand["tags"]):
            dark_horse = cand
            break
    if not dark_horse and len(ranked) >= 4:
        dark_horse = ranked[3]

    quinellas = _harville_quinella_pairs(ranked, top_k=min(6, n))
    pq_legs = [f"{r['horse_no']} {r['horse_name']}" for r in ranked[1:4]]

    return {
        **race,
        "field_size": n,
        "place_spots": place_spots,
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
                "margin_over_2nd": margin,
            } if banker else None,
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
            "banker_legs_str": (
                f"{banker['horse_no']} {banker['horse_name']} 膽拖 " + "、".join(pq_legs)
                if (banker and pq_legs)
                else ""
            ),
        },
        "runners": ranked,
    }


def analyze_full_meeting(meeting_data: dict[str, Any], recent_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Analyze every race in the upcoming HKJC meeting and compile Day's Best Bets."""
    hist_stats = build_history_stats(recent_results)
    analyzed_races = [analyze_race(r, hist_stats) for r in meeting_data.get("races", [])]
    analyzed_races.sort(key=lambda x: x["race_no"])

    # Rank Day's Best Bankers across all races by Banker Win% + Score Margin over #2
    best_bets = []
    for r in analyzed_races:
        bk = r.get("recommendations", {}).get("banker")
        if not bk:
            continue
        confidence = round(bk["win_prob"] * 100.0 + bk["margin_over_2nd"] * 1.8, 1)
        best_bets.append(
            {
                "race_no": r["race_no"],
                "race_name": r["race_name"],
                "post_time": r["post_time"],
                "distance": r["distance"],
                "race_class": r["race_class"],
                "pace_type": r["pace"]["type"],
                "confidence": confidence,
                **bk,
                "legs_str": r["recommendations"]["banker_legs_str"],
                "dark_horse": r["recommendations"]["dark_horse"],
            }
        )
    best_bets.sort(key=lambda x: x["confidence"], reverse=True)

    return {
        "ok": True,
        "meeting": meeting_data.get("meeting", {}),
        "history_summary": {
            "total_starts": len(recent_results),
            "meetings_analyzed": len({x["date"] for x in recent_results}),
        },
        "best_bets": best_bets,
        "races": analyzed_races,
        "jockey_board": hist_stats["jockey_board"],
        "trainer_board": hist_stats["trainer_board"],
    }
