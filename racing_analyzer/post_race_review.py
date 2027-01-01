"""Post-Race Review (賽後檢討) & Pre-Race Snapshot Archival Module for HKJC Racing Quant.

Provides:
1. Immutable-safe pre-race prediction snapshot persistence under
   `data/prediction_snapshots/YYYY-MM-DD_<VENUE>.json` so subsequent runs never
   overwrite settled or already-jumped races (and never downgrade live-odds snapshots).
2. Automated post-race reconciliation against `data/recent_results.json`, computing:
   - Win / Place / Quinella (Q) / Quinella Place (QP) / Top-3 hit rates
   - Flat-stake & 1/4-Kelly ROI (both Value Picks and Banker Flat Win)
   - Calibration metrics (Log-Loss & Brier Score, reusing backtester.py methodology)
   - Actual performance breakdowns by Recommendation Tier (S / A / B / C) and EV bucket
   - Cumulative rollup + daily & per-race settled明细
3. JSON export to `data/post_race_review.json` for static dashboard & Telegram review push.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from data_fetcher import (
    DATA_DIR,
    build_cache_key,
    compute_scratched_hash,
    fetch_recent_results,
    filter_scratched_runners,
    load_racecard,
    load_recent_results,
)
from models import analyze_full_meeting, blend_with_market_odds

HKT = timezone(timedelta(hours=8))

SNAPSHOTS_DIR = DATA_DIR / "prediction_snapshots"
ARCHIVES_DIR = DATA_DIR / "archives"
REVIEW_OUTPUT_PATH = DATA_DIR / "post_race_review.json"
REVIEW_NOTIFIED_PATH = DATA_DIR / "last_review_notified.json"

DEFAULT_MODEL_WEIGHT = 0.35
DEFAULT_MIN_EV = 0.05
DEFAULT_MIN_ODDS = 1.8
DEFAULT_MAX_ODDS = 25.0
KELLY_FRACTION = 0.25
KELLY_CAP = 0.04
DEFAULT_LATE_GATE_GRACE_MINUTES = 5
MAX_ODDS_SNAPSHOTS_PER_RACE = 48

OPEN_POOL_STATUSES = frozenset({"SELLING", "SELLINGSTARTED", "START_SELL", "STARTSELL", "OPEN", "STARTED"})
CLOSED_POOL_STATUSES = frozenset(
    {
        "STOP_SELL",
        "STOPSELL",
        "CLOSED",
        "ENDED",
        "SETTLED",
        "FINAL",
        "PAYOUT",
        "RESULT",
        "RESULTED",
        "COMPLETED",
        "REFUND",
        "CANCELLED",
        "ABANDONED",
        "OFF",
        "FINISHED",
    }
)

TIER_ORDER = ("S", "A", "B", "C")
TIER_LABELS: dict[str, str] = {
    "S": "S 穩膽精選",
    "A": "A 穩健重心",
    "B": "B 值博／較明",
    "C": "C 變數參考",
}

EV_BUCKETS: tuple[dict[str, Any], ...] = (
    {"key": "neg", "label": "< 0%（負EV）", "lo": -999.0, "hi": 0.0},
    {"key": "low", "label": "0% ~ +5%", "lo": 0.0, "hi": 0.05},
    {"key": "mid", "label": "+5% ~ +12%", "lo": 0.05, "hi": 0.12},
    {"key": "high", "label": "+12% ~ +25%", "lo": 0.12, "hi": 0.25},
    {"key": "ultra", "label": "≥ +25%（高值博）", "lo": 0.25, "hi": 999.0},
)

HOT_BANKER_LOSS_ORDER = ("PRICE_TRAP", "PACE_LOCK", "WEIGHT_TAX", "CHAOS_FIELD")
HOT_BANKER_LOSS_LABELS: dict[str, str] = {
    "PRICE_TRAP": "低水陷阱（OVERBET／無值博）",
    "PACE_LOCK": "步速受困（慢步速／退出改步速）",
    "WEIGHT_TAX": "負重加磅（重磅／贏後加分／升班）",
    "CHAOS_FIELD": "混戰變數（多新馬／高熵／少經驗）",
}
HOT_BANKER_MAX_ODDS = 4.5
MIN_BANKER_FAIR_RATIO = 0.78

MIN_TIER_SAMPLE = 5
MIN_EV_SAMPLE = 5
MIN_COMBO_HISTORICAL_LOSSES = 2
PRIORITY_HIGH_FREQ_LOSS_COMBOS: tuple[tuple[str, str], ...] = (
    ("PRICE_TRAP", "WEIGHT_TAX"),
    ("PRICE_TRAP", "CHAOS_FIELD"),
)


def _now_hkt() -> datetime:
    return datetime.now(HKT)


def _fmt_hkt(dt: datetime | None = None) -> str:
    return (dt or _now_hkt()).strftime("%Y-%m-%d %H:%M HKT")


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _norm_name(name: Any) -> str:
    return re.sub(r"\s+", "", str(name or "")).strip()


def _norm_brand(brand: Any) -> str:
    return str(brand or "").strip().upper()


def _parse_race_post_dt_hkt(meeting_date: str, post_time: str) -> datetime | None:
    """Parse meeting_date ('YYYY-MM-DD') + post_time ('HH:MM' or ISO-8601) into timezone-aware HKT datetime."""
    if not post_time:
        return None
    raw = str(post_time).strip()
    if "T" in raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=HKT)
            return dt.astimezone(HKT)
        except Exception:
            pass
    if not meeting_date:
        return None
    m = re.match(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$", raw)
    if not m:
        return None
    try:
        dt = datetime.strptime(meeting_date[:10], "%Y-%m-%d")
        return dt.replace(
            hour=int(m.group(1)),
            minute=int(m.group(2)),
            second=int(m.group(3) or 0),
            tzinfo=HKT,
        )
    except Exception:
        return None


def _norm_pool_token(val: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(val or "").strip().upper())


def classify_pool_state(
    sell_status: Any = "",
    pool_status: Any = "",
    live_odds_available: bool = False,
) -> str:
    """
    Classify HKJC betting pool state:
    - 'closed': betting has stopped / pool closed / final / settled
    - 'open': pool explicitly selling/open AND live odds available
    - 'open_inferred': live odds present without explicit status token
    - 'open_empty': status says open/selling but no valid live odds nodes returned
    - 'unknown': no live pool info available
    """
    s_tok = _norm_pool_token(sell_status)
    p_tok = _norm_pool_token(pool_status)
    for tok in (s_tok, p_tok):
        if not tok:
            continue
        if tok in CLOSED_POOL_STATUSES or tok.startswith(
            ("STOP", "CLOSE", "SETTLE", "PAYOUT", "CANCEL", "ABANDON", "REFUND", "FINAL")
        ):
            return "closed"
    if s_tok in OPEN_POOL_STATUSES or p_tok in OPEN_POOL_STATUSES:
        return "open" if live_odds_available else "open_empty"
    if live_odds_available:
        return "open_inferred"
    return "unknown"


def evaluate_race_lock_state(
    race_no: int,
    meeting_date: str,
    post_time: str,
    now_dt: datetime,
    settled_rnos: set[int],
    old_r: dict[str, Any] | None = None,
    new_r: dict[str, Any] | None = None,
    late_gate_grace_minutes: int = DEFAULT_LATE_GATE_GRACE_MINUTES,
) -> tuple[bool, str]:
    """
    Dynamic race lock decision prioritizing official results & HKJC pool status over
    rigid scheduled `post_time`, allowing late gate loading (`post_time` to `post_time + grace`)
    while HKJC betting pools remain open (`SELLING`).

    Priority order:
    1. Previously locked race -> stays locked.
    2. Official result present in `settled_rnos` -> lock (`official_result`).
    3. Pool status explicitly closed (`STOP_SELL` / `CLOSED` / `FINAL` / `SETTLED` / etc.) -> lock (`pool_closed`).
    4. Scheduled `post_time` fallback with late-gate tolerance:
       - Before `post_time` -> unlocked.
       - Between `post_time` and `post_time + late_gate_grace_minutes` AND incoming pool is actively open ->
         unlocked (`late_gate_open_pool`), capturing late pre-race odds!
       - Past `post_time + late_gate_grace_minutes` -> lock (`post_time_grace_exceeded`) to guard against
         stale cached `SELLING` feeds after jump.
       - At/after `post_time` without an open pool -> lock (`post_time_pool_not_open`).
    """
    if old_r is not None and old_r.get("locked"):
        return True, str(old_r.get("lock_reason") or "previously_locked")

    if int(race_no) in settled_rnos:
        return True, "official_result"

    new_pool_state = (
        classify_pool_state(
            new_r.get("sell_status"),
            new_r.get("pool_status"),
            bool(new_r.get("live_odds_available")),
        )
        if isinstance(new_r, dict)
        else "unknown"
    )
    old_pool_state = (
        classify_pool_state(
            old_r.get("sell_status"),
            old_r.get("pool_status"),
            bool(old_r.get("live_odds_available")),
        )
        if isinstance(old_r, dict)
        else "unknown"
    )
    if new_pool_state == "closed" or old_pool_state == "closed":
        return True, "pool_closed"

    eff_post_time = post_time or (old_r.get("post_time", "") if isinstance(old_r, dict) else "") or (
        new_r.get("post_time", "") if isinstance(new_r, dict) else ""
    )
    post_dt = _parse_race_post_dt_hkt(meeting_date, eff_post_time)
    if post_dt is None:
        return False, ""

    now_hkt = now_dt.astimezone(HKT) if now_dt.tzinfo else now_dt.replace(tzinfo=HKT)
    if now_hkt < post_dt:
        return False, ""

    if new_pool_state in ("open", "open_inferred"):
        grace_end = post_dt + timedelta(minutes=max(0, int(late_gate_grace_minutes)))
        if now_hkt <= grace_end:
            return False, "late_gate_open_pool"
        return True, "post_time_grace_exceeded"

    return True, "post_time_pool_not_open"


def _extract_odds_point_from_race_entry(
    race_entry: dict[str, Any],
    captured_at_str: str = "",
    captured_at_iso: str = "",
    meeting_date: str = "",
    now_dt: datetime | None = None,
) -> dict[str, Any] | None:
    """Build a compact timestamped odds snapshot point from a race snapshot entry (or None if no live odds)."""
    if not isinstance(race_entry, dict) or not race_entry.get("live_odds_available"):
        return None
    win_odds: dict[str, float] = {}
    place_odds: dict[str, float] = {}
    hot_favs: list[int] = []
    odds_drops: dict[str, float] = {}
    for r in race_entry.get("runners") or []:
        if not isinstance(r, dict) or r.get("horse_no") is None:
            continue
        hno = int(r["horse_no"])
        hk = str(hno)
        wo = _safe_float(r.get("live_win_odds"))
        po = _safe_float(r.get("live_place_odds"))
        if wo is not None and 1.01 <= wo < 999.0:
            win_odds[hk] = round(wo, 2)
        if po is not None and 1.01 <= po < 999.0:
            place_odds[hk] = round(po, 2)
        if r.get("hot_favourite"):
            hot_favs.append(hno)
        dv = _safe_float(r.get("odds_drop_value"))
        if dv is not None and dv > 0:
            odds_drops[hk] = round(dv, 1)
    if len(win_odds) < 2:
        return None

    cap_str = captured_at_str or str(race_entry.get("captured_at") or "")
    cap_iso = captured_at_iso or (now_dt.isoformat() if now_dt else "")
    mins_to_post: float | None = None
    if meeting_date and now_dt is not None:
        pt_dt = _parse_race_post_dt_hkt(meeting_date, str(race_entry.get("post_time") or ""))
        if pt_dt is not None:
            now_hkt = now_dt.astimezone(HKT) if now_dt.tzinfo else now_dt.replace(tzinfo=HKT)
            mins_to_post = round((pt_dt - now_hkt).total_seconds() / 60.0, 2)

    overround = round(sum(1.0 / v for v in win_odds.values() if v > 0), 4) if len(win_odds) >= 4 else None
    return {
        "captured_at": cap_str,
        "timestamp": cap_iso,
        "odds_updated_at": str(race_entry.get("live_odds_updated_at") or ""),
        "sell_status": str(race_entry.get("sell_status") or ""),
        "pool_status": str(race_entry.get("pool_status") or ""),
        "minutes_to_post": mins_to_post,
        "win_overround": overround,
        "scratched_hash": str(race_entry.get("scratched_hash") or ""),
        "win_odds": win_odds,
        "place_odds": place_odds,
        "hot_favs": sorted(set(hot_favs)),
        "odds_drops": odds_drops,
    }


def _odds_point_signature(pt: dict[str, Any] | None) -> tuple[Any, ...]:
    if not isinstance(pt, dict):
        return ()
    return (
        tuple(sorted((str(k), round(float(v), 2)) for k, v in (pt.get("win_odds") or {}).items())),
        tuple(sorted((str(k), round(float(v), 2)) for k, v in (pt.get("place_odds") or {}).items())),
        str(pt.get("sell_status") or ""),
        str(pt.get("pool_status") or ""),
        str(pt.get("scratched_hash") or ""),
        str(pt.get("odds_updated_at") or ""),
    )


def merge_race_odds_history(
    old_r: dict[str, Any] | None,
    new_r: dict[str, Any],
    meeting_date: str = "",
) -> bool:
    """
    Preserve `early_odds` (first live odds ever captured, NEVER overwritten),
    update `last_pre_race_odds` (most recent valid live odds, NEVER downgraded to None),
    and append distinct timestamped points to `odds_snapshots`.

    Returns True if a new odds snapshot point was appended or odds history changed.
    """
    old_early: dict[str, Any] | None = None
    old_last: dict[str, Any] | None = None
    old_snaps: list[dict[str, Any]] = []

    if isinstance(old_r, dict):
        if isinstance(old_r.get("early_odds"), dict) and (old_r["early_odds"].get("win_odds") or {}):
            old_early = dict(old_r["early_odds"])
        if isinstance(old_r.get("last_pre_race_odds"), dict) and (old_r["last_pre_race_odds"].get("win_odds") or {}):
            old_last = dict(old_r["last_pre_race_odds"])
        if isinstance(old_r.get("odds_snapshots"), list):
            old_snaps = [dict(x) for x in old_r["odds_snapshots"] if isinstance(x, dict) and (x.get("win_odds") or {})]

        # Backfill legacy snapshot entries that had live_odds_available=True before early_odds existed
        if old_early is None and old_r.get("live_odds_available"):
            legacy_pt = _extract_odds_point_from_race_entry(
                old_r,
                captured_at_str=str(old_r.get("first_captured_at") or old_r.get("captured_at") or ""),
                meeting_date=meeting_date,
            )
            if legacy_pt is not None:
                old_early = legacy_pt
                if old_last is None:
                    old_last = dict(legacy_pt)
                if not old_snaps:
                    old_snaps = [dict(legacy_pt)]

    new_pt: dict[str, Any] | None = None
    if isinstance(new_r.get("last_pre_race_odds"), dict) and (new_r["last_pre_race_odds"].get("win_odds") or {}):
        new_pt = dict(new_r["last_pre_race_odds"])
    elif new_r.get("live_odds_available"):
        new_pt = _extract_odds_point_from_race_entry(new_r, meeting_date=meeting_date)

    # 1. early_odds: immutable once first valid live odds captured
    merged_early = old_early if old_early is not None else (dict(new_pt) if new_pt is not None else None)
    # 2. last_pre_race_odds: latest valid live odds; never downgraded to None
    merged_last = dict(new_pt) if new_pt is not None else old_last

    # 3. odds_snapshots: chronological append when odds/status/scratchings/update_time changed
    merged_snaps = list(old_snaps)
    appended = False
    if new_pt is not None:
        if not merged_snaps or _odds_point_signature(new_pt) != _odds_point_signature(merged_snaps[-1]):
            merged_snaps.append(dict(new_pt))
            appended = True
            if len(merged_snaps) > MAX_ODDS_SNAPSHOTS_PER_RACE:
                merged_snaps = [merged_snaps[0], *merged_snaps[-(MAX_ODDS_SNAPSHOTS_PER_RACE - 1) :]]

    new_r["early_odds"] = merged_early
    new_r["last_pre_race_odds"] = merged_last
    new_r["odds_snapshots"] = merged_snaps
    return appended


def _is_placeholder_going_str(val: Any) -> bool:
    s = str(val or "").strip()
    if not s or s in ("-", "---", "N/A", "未知"):
        return True
    return "待掛牌" in s or "未掛牌" in s


def merge_race_going_history(
    old_r: dict[str, Any] | None,
    new_r: dict[str, Any],
    captured_at_str: str = "",
) -> bool:
    """
    Preserve chronological `going_history` across unlocked pre-race updates and guard against
    downgrading a real published going (e.g. '黏地') back to a placeholder ('好地（待掛牌）').

    Returns True if going changed to a distinct new value.
    """
    old_going = str((old_r or {}).get("going") or "").strip()
    old_source = str((old_r or {}).get("going_source") or "").strip()
    new_going = str(new_r.get("going") or "").strip()
    new_source = str(new_r.get("going_source") or "").strip()

    # Never downgrade a real published going back to an empty / '待掛牌' placeholder
    if old_going and not _is_placeholder_going_str(old_going) and _is_placeholder_going_str(new_going):
        new_r["going"] = old_going
        if old_source:
            new_r["going_source"] = old_source
        new_going = old_going
        new_source = old_source

    history: list[dict[str, Any]] = []
    if isinstance(old_r, dict) and isinstance(old_r.get("going_history"), list):
        history = [dict(x) for x in old_r["going_history"] if isinstance(x, dict) and x.get("going")]
    elif old_going:
        history = [
            {
                "going": old_going,
                "source": old_source or ("預設／待馬會掛牌" if _is_placeholder_going_str(old_going) else "馬會掛牌"),
                "recorded_at": str((old_r or {}).get("first_captured_at") or (old_r or {}).get("captured_at") or ""),
            }
        ]

    changed = False
    if new_going:
        last_g = str(history[-1].get("going") or "") if history else ""
        if new_going != last_g:
            history.append(
                {
                    "going": new_going,
                    "source": new_source or ("預設／待馬會掛牌" if _is_placeholder_going_str(new_going) else "馬會掛牌"),
                    "recorded_at": captured_at_str or str(new_r.get("captured_at") or ""),
                }
            )
            changed = bool(old_going and new_going != old_going)

    new_r["going_history"] = history
    return changed


def _atomic_write_json(path: Path, payload: Any, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def classify_recommendation_tier(
    race: dict[str, Any],
    banker: dict[str, Any] | None,
    has_positive_ev_pick: bool = False,
) -> tuple[str, str]:
    """
    Assign a standardized recommendation tier (S / A / B / C) to a race prediction.
    - S: Strict safe anchor + high win probability (>=25%) or dominant margin
    - A: Strict safe anchor (0 risk flags, passed v2.1/v2.2 guardrails)
    - B: Non-safe anchor but positive EV value pick exists OR clear-cut competitiveness with <=1 risk flag
    - C: High variance / debutants / open field / multiple risk flags
    """
    if not banker:
        return "C", TIER_LABELS["C"]

    if banker.get("is_overbet_no_edge") or banker.get("gate_status") == "OVERBET_NO_EDGE":
        return "C", TIER_LABELS["C"]
    if int(banker.get("downgrade_count") or 0) >= 2:
        return "C", TIER_LABELS["C"]

    is_safe = bool(banker.get("is_safe_anchor"))
    eff_wp = _safe_float(banker.get("blended_win_prob"))
    if eff_wp is None:
        eff_wp = _safe_float(banker.get("win_prob")) or 0.0
    margin_score = _safe_float(banker.get("margin_over_2nd")) or 0.0
    blended_margin = _safe_float(banker.get("blended_margin")) or 0.0
    risk_flags = list(banker.get("anchor_risk_flags") or [])
    comp = str(race.get("competitiveness") or "")

    if is_safe:
        if eff_wp >= 0.25 or blended_margin >= 0.08 or margin_score >= 5.0:
            return "S", TIER_LABELS["S"]
        return "A", TIER_LABELS["A"]

    if has_positive_ev_pick or (comp == "重心分明" and len(risk_flags) <= 1):
        return "B", TIER_LABELS["B"]
    return "C", TIER_LABELS["C"]


def _build_race_snapshot_entry(
    race: dict[str, Any],
    captured_at_str: str,
    min_ev: float = DEFAULT_MIN_EV,
    min_odds: float = DEFAULT_MIN_ODDS,
    max_odds: float = DEFAULT_MAX_ODDS,
    captured_at_iso: str = "",
    meeting_date: str = "",
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Extract a compact, self-contained pre-race snapshot for one race."""
    runners = race.get("runners") or []
    rec = race.get("recommendations") or {}
    bk = rec.get("banker") or {}
    dk = rec.get("dark_horse") or {}
    live_meta = race.get("live_odds_meta") or {}
    has_live = bool(live_meta.get("available"))

    # Index runner metadata for brand_no / fair_place_odds lookup
    by_hno: dict[int, dict[str, Any]] = {int(r["horse_no"]): r for r in runners if r.get("horse_no") is not None}

    # Partition active vs scratched runners so scratched horses never enter legs/top3/value picks
    active_runners, scratched_runners = filter_scratched_runners(runners)
    scratched_nos = sorted(
        {
            *(int(x) for x in (race.get("scratched_nos") or []) if int(x) > 0),
            *(int(s["horse_no"]) for s in scratched_runners if s.get("horse_no") is not None),
        }
    )
    r_scr_hash = compute_scratched_hash({int(race["race_no"]): scratched_nos})

    # Determine effective ranking order across ACTIVE runners only
    if has_live:
        ordered_runners = sorted(
            active_runners,
            key=lambda x: (
                _safe_float(x.get("blended_win_prob_norm"))
                if x.get("blended_win_prob_norm") is not None
                else (_safe_float(x.get("blended_win_prob")) or _safe_float(x.get("win_prob")) or 0.0)
            ),
            reverse=True,
        )
    else:
        ordered_runners = sorted(active_runners, key=lambda x: int(x.get("model_rank") or 99))

    value_picks_count = 0
    runner_snaps: list[dict[str, Any]] = []
    for eff_rank, r in enumerate(ordered_runners, start=1):
        hno = int(r["horse_no"])
        wp = round(float(r.get("win_prob") or 0.0), 4)
        pp = round(float(r.get("place_prob") or 0.0), 4)
        b_wp = _safe_float(r.get("blended_win_prob_norm"))
        if b_wp is None:
            b_wp = _safe_float(r.get("blended_win_prob"))
        b_pp = _safe_float(r.get("blended_place_prob"))
        fair_w = _safe_float(r.get("fair_win_odds")) or round(1.0 / max(wp, 0.005), 1)
        fair_p = _safe_float(r.get("fair_place_odds")) or round(1.0 / max(pp, 0.01), 2)
        live_w = _safe_float(r.get("live_win_odds"))
        live_p = _safe_float(r.get("live_place_odds"))
        live_ev = _safe_float(r.get("live_ev"))
        live_kelly = _safe_float(r.get("live_kelly_pct")) or 0.0

        is_val = bool(
            live_ev is not None
            and live_w is not None
            and live_ev >= min_ev
            and min_odds <= live_w <= max_odds
        )
        if is_val:
            value_picks_count += 1

        runner_snaps.append(
            {
                "horse_no": hno,
                "horse_name": r.get("horse_name", ""),
                "brand_no": _norm_brand(r.get("brand_no")),
                "draw": r.get("draw"),
                "model_rank": int(r.get("model_rank") or eff_rank),
                "effective_rank": eff_rank,
                "score": _safe_float(r.get("score")),
                "win_prob": wp,
                "place_prob": pp,
                "blended_win_prob": round(b_wp, 4) if b_wp is not None else None,
                "blended_place_prob": round(b_pp, 4) if b_pp is not None else None,
                "fair_win_odds": round(fair_w, 2),
                "fair_place_odds": round(fair_p, 2),
                "live_win_odds": round(live_w, 2) if live_w is not None else None,
                "live_place_odds": round(live_p, 2) if live_p is not None else None,
                "ev": round(live_ev, 4) if live_ev is not None else None,
                "kelly_pct": round(live_kelly, 2),
                "is_value_pick": is_val,
                "hot_favourite": bool(r.get("hot_favourite")),
                "odds_drop_value": _safe_float(r.get("odds_drop_value")),
            }
        )

    tier, tier_label = classify_recommendation_tier(
        race,
        bk if bk else None,
        has_positive_ev_pick=value_picks_count > 0,
    )

    bk_snap: dict[str, Any] | None = None
    if bk and bk.get("horse_no") is not None:
        bk_no = int(bk["horse_no"])
        bk_runner = by_hno.get(bk_no) or {}
        bk_ev = _safe_float(bk_runner.get("live_ev"))
        bk_kelly = _safe_float(bk_runner.get("live_kelly_pct")) or 0.0
        bk_snap = {
            "horse_no": bk_no,
            "horse_name": bk.get("horse_name", ""),
            "brand_no": _norm_brand(bk_runner.get("brand_no")),
            "score": _safe_float(bk.get("score")),
            "win_prob": round(float(bk.get("win_prob") or 0.0), 4),
            "place_prob": round(float(bk.get("place_prob") or 0.0), 4),
            "blended_win_prob": _safe_float(bk.get("blended_win_prob")),
            "blended_place_prob": _safe_float(bk.get("blended_place_prob")),
            "fair_win_odds": _safe_float(bk.get("fair_win_odds")),
            "model_fair_win_odds": _safe_float(bk.get("model_fair_win_odds")) or _safe_float(bk_runner.get("fair_win_odds")),
            "fair_place_odds": _safe_float(bk_runner.get("fair_place_odds")),
            "live_win_odds": _safe_float(bk.get("live_win_odds") or bk_runner.get("live_win_odds")),
            "live_place_odds": _safe_float(bk.get("live_place_odds") or bk_runner.get("live_place_odds")),
            "mkt_rank": bk.get("mkt_rank"),
            "hot_favourite": bool(bk_runner.get("hot_favourite")),
            "ev": round(bk_ev, 4) if bk_ev is not None else None,
            "kelly_pct": round(bk_kelly, 2),
            "margin_over_2nd": _safe_float(bk.get("margin_over_2nd")) or 0.0,
            "blended_margin": _safe_float(bk.get("blended_margin")),
            "starts_count": int(bk.get("starts_count") or bk_runner.get("starts_count") or 0),
            "style": bk.get("style") or bk_runner.get("style") or "未知",
            "effective_weight": bk.get("effective_weight") or bk_runner.get("effective_weight") or bk_runner.get("weight"),
            "rating_change": int(bk.get("rating_change") or bk_runner.get("rating_change") or 0),
            "post_win_heavy_weight": bool(bk.get("post_win_heavy_weight") or bk_runner.get("post_win_heavy_weight")),
            "is_safe_anchor": bool(bk.get("is_safe_anchor")),
            "anchor_risk_flags": list(bk.get("anchor_risk_flags") or []),
            "gate_status": bk.get("gate_status", "PASS"),
            "is_overbet_no_edge": bool(bk.get("is_overbet_no_edge")),
            "overbet_reasons": list(bk.get("overbet_reasons") or []),
            "allow_win_q_banker": bool(bk.get("allow_win_q_banker", True)),
            "recommended_action": bk.get("recommended_action", "WIN_Q_BANKER"),
            "recommended_play": bk.get("recommended_play", ""),
            "confidence_tier": bk.get("confidence_tier", tier),
            "downgrade_conditions": list(bk.get("downgrade_conditions") or []),
            "downgrade_codes": list(bk.get("downgrade_codes") or []),
            "downgrade_count": int(bk.get("downgrade_count") or 0),
            "tier": tier,
            "tier_label": tier_label,
        }

    # Extract 3 legs (ranks #2, #3, #4 excluding banker)
    bk_hno = bk_snap["horse_no"] if bk_snap else None
    legs_list = [
        {
            "horse_no": rs["horse_no"],
            "horse_name": rs["horse_name"],
            "brand_no": rs["brand_no"],
        }
        for rs in runner_snaps
        if rs["horse_no"] != bk_hno
    ][:3]

    top3_list = [
        {
            "horse_no": rs["horse_no"],
            "horse_name": rs["horse_name"],
            "brand_no": rs["brand_no"],
        }
        for rs in runner_snaps[:3]
    ]

    dk_snap: dict[str, Any] | None = None
    if dk and dk.get("horse_no") is not None:
        dk_no = int(dk["horse_no"])
        dk_runner = by_hno.get(dk_no) or {}
        dk_snap = {
            "horse_no": dk_no,
            "horse_name": dk.get("horse_name", ""),
            "brand_no": _norm_brand(dk_runner.get("brand_no")),
            "win_prob": round(float(dk.get("win_prob") or 0.0), 4),
            "place_prob": round(float(dk.get("place_prob") or 0.0), 4),
            "fair_win_odds": _safe_float(dk.get("fair_win_odds")),
            "live_win_odds": _safe_float(dk_runner.get("live_win_odds")),
            "ev": _safe_float(dk_runner.get("live_ev")),
        }

    tp_meta = race.get("track_profile") or {}
    going_val = str(race.get("going") or tp_meta.get("going_label") or "").strip()
    going_src = str(
        tp_meta.get("going_source")
        or ("預設／待馬會掛牌" if _is_placeholder_going_str(going_val) else ("馬會掛牌" if going_val else ""))
    )

    entry = {
        "race_no": int(race["race_no"]),
        "race_name": race.get("race_name", ""),
        "post_time": race.get("post_time", ""),
        "venue": race.get("venue", ""),
        "venue_code": race.get("venue_code", ""),
        "surface": race.get("surface", "草地"),
        "track": race.get("track", ""),
        "going": going_val,
        "going_source": going_src,
        "going_history": (
            [{"going": going_val, "source": going_src, "recorded_at": captured_at_str}] if going_val else []
        ),
        "distance": int(race.get("distance") or 1200),
        "race_class": race.get("race_class", ""),
        "rating_band": race.get("rating_band", ""),
        "field_size": int(race.get("active_field_size") or race.get("field_size") or len(runner_snaps)),
        "place_spots": int(race.get("place_spots") or (3 if len(runner_snaps) >= 8 else 2)),
        "scratched_nos": scratched_nos,
        "scratched_hash": r_scr_hash,
        "scratched_front_runners_count": int(race.get("scratched_front_runners_count") or 0),
        "pace_type": str((race.get("pace") or {}).get("type") or ""),
        "debutants_count": int(race.get("debutants_count") or 0),
        "needs_review": bool(race.get("needs_review") or rec.get("needs_review")),
        "banker_invalidated": bool(rec.get("banker_invalidated")),
        "legs_replacement_note": str(rec.get("legs_replacement_note") or ""),
        "competitiveness": race.get("competitiveness", "形勢均勻"),
        "entropy": _safe_float(race.get("entropy")),
        "live_entropy": _safe_float(race.get("live_entropy")),
        "tier": tier,
        "tier_label": tier_label,
        "live_odds_available": has_live,
        "sell_status": str(live_meta.get("sell_status") or ""),
        "pool_status": str(live_meta.get("pool_status") or ""),
        "live_odds_updated_at": live_meta.get("updated_at", ""),
        "value_picks_count": value_picks_count,
        "first_captured_at": captured_at_str,
        "captured_at": captured_at_str,
        "locked": False,
        "lock_reason": "",
        "early_odds": None,
        "last_pre_race_odds": None,
        "odds_snapshots": [],
        "banker": bk_snap,
        "legs": legs_list,
        "top3": top3_list,
        "dark_horse": dk_snap,
        "quinella_top": (rec.get("quinella_top") or [])[:3],
        "qp_top": (rec.get("qp_top") or [])[:3],
        "runners": runner_snaps,
    }
    odds_pt = _extract_odds_point_from_race_entry(
        entry,
        captured_at_str=captured_at_str,
        captured_at_iso=captured_at_iso,
        meeting_date=meeting_date or str(race.get("date") or ""),
        now_dt=now_dt,
    )
    if odds_pt is not None:
        entry["early_odds"] = dict(odds_pt)
        entry["last_pre_race_odds"] = dict(odds_pt)
        entry["odds_snapshots"] = [dict(odds_pt)]
    return entry


def _snapshot_path_for_meeting(
    meeting_date: str,
    venue_code: str,
    snapshots_dir: Path = SNAPSHOTS_DIR,
) -> Path:
    vc = re.sub(r"[^A-Za-z0-9]", "", str(venue_code or "HK")).upper() or "HK"
    return snapshots_dir / f"{meeting_date}_{vc}.json"


def _find_existing_snapshot_path(
    meeting_date: str,
    venue_code: str,
    snapshots_dir: Path = SNAPSHOTS_DIR,
) -> Path | None:
    preferred = _snapshot_path_for_meeting(meeting_date, venue_code, snapshots_dir)
    if preferred.exists():
        return preferred
    if not snapshots_dir.exists():
        return None
    for p in sorted(snapshots_dir.glob(f"{meeting_date}*.json")):
        if p.is_file():
            return p
    return None


def _race_substantive_signature(r: dict[str, Any]) -> dict[str, Any]:
    """Strip timestamp/counter metadata so pure no-op polls don't trigger spurious rewrites."""
    return {
        k: v
        for k, v in r.items()
        if k not in ("captured_at", "first_captured_at", "pre_race_updates", "locked_at")
    }


def save_prediction_snapshot(
    analyzed: dict[str, Any],
    recent_results: list[dict[str, Any]] | None = None,
    snapshots_dir: Path = SNAPSHOTS_DIR,
    now_hkt: datetime | None = None,
    allow_settled_init: bool = False,
    late_gate_grace_minutes: int = DEFAULT_LATE_GATE_GRACE_MINUTES,
) -> dict[str, Any]:
    """
    Save pre-race prediction snapshot for a meeting with strict overwrite protection
    and dynamic pool/result-first locking (tolerating late gate loading).

    Protection rules:
    1. If a meeting snapshot already exists and is locked (or all its races already appear
       in `recent_results`), NEVER overwrite it.
    2. If no snapshot exists yet and ALL races of this meeting are already in `recent_results`,
       skip creating a post-hoc snapshot (unless `allow_settled_init=True`).
    3. Dynamic per-race locking: prioritize official results & HKJC pool closed status
       (`STOP_SELL`/`CLOSED`/`FINAL`/etc.) over rigid scheduled `post_time`. While a pool
       is actively `SELLING` within `[post_time, post_time + late_gate_grace_minutes]`,
       keep capturing late pre-race odds; freeze once pool closes, results arrive, or grace expires.
    4. Odds history & no-downgrade: preserve immutable `early_odds`, update `last_pre_race_odds`
       and timestamped `odds_snapshots`, and never downgrade live odds to a no-odds run.
    """
    meeting = analyzed.get("meeting") or {}
    m_date = str(meeting.get("date") or "").strip()
    m_venue_code = str(meeting.get("venue_code") or "HK").strip().upper() or "HK"
    races = analyzed.get("races") or []
    if not m_date or not races:
        return {"saved": False, "reason": "empty_meeting", "meeting_date": m_date}

    now_dt = now_hkt or _now_hkt()
    now_dt = now_dt.astimezone(HKT) if now_dt.tzinfo else now_dt.replace(tzinfo=HKT)
    now_str = _fmt_hkt(now_dt)
    now_iso = now_dt.isoformat()

    settled_rnos: set[int] = set()
    for rec in recent_results or []:
        if rec.get("date") == m_date and rec.get("race_no"):
            settled_rnos.add(int(rec["race_no"]))

    snapshots_dir.mkdir(parents=True, exist_ok=True)
    existing_path = _find_existing_snapshot_path(m_date, m_venue_code, snapshots_dir)
    snap_path = existing_path or _snapshot_path_for_meeting(m_date, m_venue_code, snapshots_dir)

    existing: dict[str, Any] | None = None
    if existing_path and existing_path.exists():
        try:
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
        except Exception:
            existing = None

    # Rule 1: Existing locked or fully settled meeting -> freeze & refuse overwrite
    if existing is not None:
        existing_rnos = {int(r["race_no"]) for r in (existing.get("races") or []) if r.get("race_no")}
        all_existing_settled = bool(existing_rnos) and existing_rnos.issubset(settled_rnos)
        if existing.get("locked") or all_existing_settled:
            if not existing.get("locked"):
                existing["locked"] = True
                for r in existing.get("races") or []:
                    if not r.get("locked"):
                        r["locked"] = True
                        r["lock_reason"] = r.get("lock_reason") or "official_result"
                        r["locked_at"] = now_str
                _atomic_write_json(snap_path, existing)
            return {
                "saved": False,
                "reason": "meeting_locked_settled",
                "meeting_date": m_date,
                "path": str(snap_path),
            }

    # Rule 2: No existing snapshot, but all races already settled -> do not fabricate post-hoc snapshot
    incoming_rnos = {int(r["race_no"]) for r in races if r.get("race_no")}
    if existing is None and not allow_settled_init and incoming_rnos and incoming_rnos.issubset(settled_rnos):
        return {
            "saved": False,
            "reason": "meeting_already_settled_no_prior_snapshot",
            "meeting_date": m_date,
            "path": str(snap_path),
        }

    # Build fresh candidate entries for incoming races
    existing_by_rno: dict[int, dict[str, Any]] = {
        int(r["race_no"]): r
        for r in ((existing or {}).get("races") or [])
        if r.get("race_no") is not None
    }
    incoming_by_rno: dict[int, dict[str, Any]] = {
        int(r["race_no"]): _build_race_snapshot_entry(
            r,
            captured_at_str=now_str,
            captured_at_iso=now_iso,
            meeting_date=m_date,
            now_dt=now_dt,
        )
        for r in races
        if r.get("race_no") is not None
    }

    merged_races: list[dict[str, Any]] = []
    updated_count = 0
    preserved_count = 0
    locked_transition_count = 0
    scratched_changed_races: list[int] = []

    for rno in sorted(set(existing_by_rno.keys()) | set(incoming_by_rno.keys())):
        old_r = existing_by_rno.get(rno)
        new_r = incoming_by_rno.get(rno)

        if old_r is not None:
            is_race_locked, lock_reason = evaluate_race_lock_state(
                race_no=rno,
                meeting_date=m_date,
                post_time=str(old_r.get("post_time") or (new_r.get("post_time") if new_r else "") or ""),
                now_dt=now_dt,
                settled_rnos=settled_rnos,
                old_r=old_r,
                new_r=new_r,
                late_gate_grace_minutes=late_gate_grace_minutes,
            )

            if is_race_locked or new_r is None:
                was_locked = bool(old_r.get("locked"))
                if is_race_locked and not was_locked:
                    old_r["locked"] = True
                    old_r["lock_reason"] = lock_reason or "locked"
                    old_r["locked_at"] = now_str
                    locked_transition_count += 1
                else:
                    old_r["locked"] = was_locked
                merged_races.append(old_r)
                preserved_count += 1
                continue

            old_scr_hash = old_r.get("scratched_hash") or compute_scratched_hash({rno: old_r.get("scratched_nos") or []})
            new_scr_hash = new_r.get("scratched_hash") or compute_scratched_hash({rno: new_r.get("scratched_nos") or []})
            scratched_changed = old_scr_hash != new_scr_hash

            # Rule 4: Never downgrade an existing live-odds snapshot to a no-odds snapshot
            # UNLESS scratchings changed (scratched_hash mismatch forces pre-race refresh).
            # If only going updated to a real non-placeholder label on an unlocked race during a no-odds run,
            # preserve live odds & predictions while still recording the going update!
            if old_r.get("live_odds_available") and not new_r.get("live_odds_available") and not scratched_changed:
                old_g = str(old_r.get("going") or "").strip()
                new_g = str(new_r.get("going") or "").strip()
                if new_g and not _is_placeholder_going_str(new_g) and new_g != old_g:
                    patched = dict(old_r)
                    patched["going"] = new_g
                    if new_r.get("going_source"):
                        patched["going_source"] = new_r["going_source"]
                    merge_race_going_history(old_r, patched, captured_at_str=now_str)
                    patched["captured_at"] = now_str
                    merged_races.append(patched)
                    updated_count += 1
                    continue
                merged_races.append(old_r)
                preserved_count += 1
                continue

            # Preserve immutable early_odds, update last_pre_race_odds & odds_snapshots & going_history
            odds_appended = merge_race_odds_history(old_r, new_r, meeting_date=m_date)
            going_changed = merge_race_going_history(old_r, new_r, captured_at_str=now_str)
            new_r["first_captured_at"] = old_r.get("first_captured_at") or old_r.get("captured_at") or now_str
            new_r["pre_race_updates"] = int(old_r.get("pre_race_updates") or 0) + 1
            if lock_reason:
                new_r["lock_reason"] = lock_reason
            if scratched_changed:
                new_r["scratched_refresh"] = True
                scratched_changed_races.append(rno)

            # Skip pure no-op update when odds, going, scratchings, and prediction fields are unchanged
            if (
                not odds_appended
                and not going_changed
                and not scratched_changed
                and _race_substantive_signature(old_r) == _race_substantive_signature(new_r)
            ):
                merged_races.append(old_r)
                preserved_count += 1
                continue

            merged_races.append(new_r)
            updated_count += 1
        elif new_r is not None:
            # New race entry: evaluate dynamic pool/result-first lock unless allow_settled_init
            if not allow_settled_init:
                is_race_locked, _ = evaluate_race_lock_state(
                    race_no=rno,
                    meeting_date=m_date,
                    post_time=str(new_r.get("post_time") or ""),
                    now_dt=now_dt,
                    settled_rnos=settled_rnos,
                    old_r=None,
                    new_r=new_r,
                    late_gate_grace_minutes=late_gate_grace_minutes,
                )
                if is_race_locked:
                    continue
            new_r["pre_race_updates"] = 0
            merged_races.append(new_r)
            updated_count += 1

    if not merged_races:
        return {"saved": False, "reason": "no_pre_race_races_eligible", "meeting_date": m_date}

    wt = analyzed.get("weather_track") or {}
    wt_w = wt.get("weather") or {}
    wt_t = wt.get("track") or {}
    live_open = sum(1 for r in merged_races if r.get("live_odds_available"))
    all_locked = all(bool(r.get("locked")) for r in merged_races)

    meeting_scr_hash = compute_scratched_hash(merged_races)
    snapshot_key = build_cache_key(m_date, m_venue_code, meeting_scr_hash)

    snapshot_doc: dict[str, Any] = {
        "snapshot_version": 2,
        "snapshot_key": snapshot_key,
        "scratched_hash": meeting_scr_hash,
        "meeting": {
            "date": m_date,
            "weekday": meeting.get("weekday") or ((existing or {}).get("meeting") or {}).get("weekday", ""),
            "venue": meeting.get("venue") or ((existing or {}).get("meeting") or {}).get("venue", ""),
            "venue_code": m_venue_code,
            "total_races": len(merged_races),
            "scratched_hash": meeting_scr_hash,
            "cache_key": snapshot_key,
        },
        "model_version": analyzed.get("model_version") or (existing or {}).get("model_version", ""),
        "first_captured_at": (existing or {}).get("first_captured_at") or now_str,
        "updated_at": now_str,
        "locked": all_locked,
        "live_odds_available": live_open > 0,
        "live_odds_open_races": live_open,
        "weather_track_summary": {
            "turf_going": wt_t.get("turf_going", ""),
            "awt_going": wt_t.get("awt_going", ""),
            "penetrometer": wt_t.get("penetrometer"),
            "wetness_level": wt_t.get("turf_wetness_level", 0),
            "wet_track_risk": bool(wt_w.get("wet_track_risk", wt_w.get("has_rain_or_storm_warning"))),
            "strong_wind_advisory": bool(wt_w.get("strong_wind_advisory")),
            "temp_c": wt_w.get("temp_c"),
            "rain_prob_pct": wt_w.get("rain_prob_pct"),
            "rain_24h_mm": wt_w.get("rain_24h_mm"),
        },
        "races": merged_races,
    }

    if (
        existing is not None
        and updated_count == 0
        and locked_transition_count == 0
        and snapshot_doc["locked"] == existing.get("locked")
    ):
        return {
            "saved": False,
            "reason": "preserved_existing_snapshot",
            "meeting_date": m_date,
            "path": str(snap_path),
            "preserved_races": preserved_count,
            "scratched_hash": meeting_scr_hash,
            "snapshot_key": snapshot_key,
            "scratched_changed_races": [],
        }

    _atomic_write_json(snap_path, snapshot_doc)
    return {
        "saved": True,
        "reason": (
            "created"
            if existing is None
            else ("updated_scratched_refresh" if scratched_changed_races else "updated_pre_race")
        ),
        "meeting_date": m_date,
        "venue_code": m_venue_code,
        "path": str(snap_path),
        "races_count": len(merged_races),
        "updated_races": updated_count,
        "preserved_races": preserved_count,
        "live_odds_open_races": live_open,
        "scratched_hash": meeting_scr_hash,
        "snapshot_key": snapshot_key,
        "scratched_changed_races": scratched_changed_races,
    }


def _parse_snapshot_ts_epoch(raw: Any) -> float:
    """Parse ISO-8601 or 'YYYY-MM-DD HH:MM HKT' timestamps into a comparable UTC epoch float."""
    s = str(raw or "").strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=HKT)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S HKT", "%Y-%m-%d %H:%M HKT", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=HKT)
            return dt.timestamp()
        except Exception:
            continue
    return 0.0


def _snapshot_priority_key(doc: dict[str, Any]) -> tuple[int, int, int, float, str]:
    """Ranking key when deduplicating snapshots for the same race date across snapshots_dir & archives_dir."""
    locked = 1 if doc.get("locked") else 0
    live_open = int(doc.get("live_odds_open_races") or 0)
    races_n = len(doc.get("races") or [])
    raw_ts = str(doc.get("snapshot_timestamp") or doc.get("updated_at") or "")
    ts_epoch = _parse_snapshot_ts_epoch(raw_ts)
    return (locked, live_open, races_n, ts_epoch, raw_ts)


def load_all_prediction_snapshots(
    snapshots_dir: Path = SNAPSHOTS_DIR,
    archives_dir: Path | None = ARCHIVES_DIR,
) -> list[dict[str, Any]]:
    """
    Load all archived pre-race snapshots chronologically (oldest -> newest),
    seamlessly merging `prediction_snapshots/*.json` and `archives/<date>/pre_race_snapshot.json`.
    """
    candidates: list[Path] = []
    if snapshots_dir and snapshots_dir.exists():
        candidates.extend(sorted(snapshots_dir.glob("*.json")))
    if archives_dir and archives_dir.exists():
        candidates.extend(sorted(archives_dir.glob("*/pre_race_snapshot.json")))

    by_date: dict[str, dict[str, Any]] = {}
    for p in candidates:
        if not p.is_file() or p.name.endswith(".tmp"):
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            m_date = str((doc.get("meeting") or {}).get("date") or "").strip()
            if isinstance(doc, dict) and m_date and doc.get("races"):
                prev = by_date.get(m_date)
                if prev is None or _snapshot_priority_key(doc) >= _snapshot_priority_key(prev):
                    by_date[m_date] = doc
        except Exception:
            continue
    docs = list(by_date.values())
    docs.sort(key=lambda d: str((d.get("meeting") or {}).get("date", "")))
    return docs


def load_archived_race_results(
    race_date: str | None = None,
    archives_dir: Path | None = ARCHIVES_DIR,
) -> list[dict[str, Any]]:
    """Load official race result rows from `archives/<YYYY-MM-DD>/race_results.json`."""
    if not archives_dir or not archives_dir.exists():
        return []
    paths: list[Path] = []
    if race_date:
        p = archives_dir / str(race_date).strip() / "race_results.json"
        if p.exists():
            paths.append(p)
    else:
        paths.extend(sorted(archives_dir.glob("*/race_results.json")))

    rows: list[dict[str, Any]] = []
    for p in paths:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("results"), list):
                rows.extend(r for r in doc["results"] if isinstance(r, dict))
        except Exception:
            continue
    return rows


def load_archived_scratched_by_date(
    archives_dir: Path | None = ARCHIVES_DIR,
) -> dict[str, dict[int, set[int]]]:
    """Load archived scratched horse numbers from `archives/<YYYY-MM-DD>/scratched_runners.json`."""
    if not archives_dir or not archives_dir.exists():
        return {}
    out: dict[str, dict[int, set[int]]] = {}
    for p in sorted(archives_dir.glob("*/scratched_runners.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                continue
            r_date = str(doc.get("race_date") or p.parent.name or "").strip()
            by_race = doc.get("by_race")
            if not r_date or not isinstance(by_race, dict):
                continue
            day_map = out.setdefault(r_date, {})
            for rno_raw, hnos in by_race.items():
                try:
                    rno_int = int(rno_raw)
                except Exception:
                    continue
                if not isinstance(hnos, list):
                    continue
                parsed_set = day_map.setdefault(rno_int, set())
                for h in hnos:
                    try:
                        h_int = int(h)
                        if h_int > 0:
                            parsed_set.add(h_int)
                    except Exception:
                        continue
        except Exception:
            continue
    return out


def _merge_result_rows(
    base_results: list[dict[str, Any]],
    extra_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge recent_results with archived race_results.json rows without duplicates."""
    if not extra_results:
        return list(base_results or [])
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in list(base_results or []) + list(extra_results or []):
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("date") or "").strip(),
            int(row.get("race_no") or 0),
            int(row["horse_no"]) if row.get("horse_no") is not None else -1,
            _norm_brand(row.get("brand_no")),
            _norm_name(row.get("horse_name")),
        )
        merged[key] = row
    return list(merged.values())


def _match_result_row(
    runner_snap: dict[str, Any],
    race_results: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match a pre-race runner snapshot to an official HKJC result row (brand_no -> horse_name -> horse_no)."""
    b_no = _norm_brand(runner_snap.get("brand_no"))
    h_name = _norm_name(runner_snap.get("horse_name"))
    h_no = runner_snap.get("horse_no")

    if b_no:
        for row in race_results:
            if _norm_brand(row.get("brand_no")) == b_no:
                return row
    if h_name:
        for row in race_results:
            if _norm_name(row.get("horse_name")) == h_name:
                return row
    if h_no is not None:
        for row in race_results:
            if row.get("horse_no") is not None and int(row["horse_no"]) == int(h_no):
                return row
    return None


def _runner_identity_matches(
    ref: dict[str, Any],
    result_row: dict[str, Any],
) -> bool:
    b1, b2 = _norm_brand(ref.get("brand_no")), _norm_brand(result_row.get("brand_no"))
    if b1 and b2:
        return b1 == b2
    n1, n2 = _norm_name(ref.get("horse_name")), _norm_name(result_row.get("horse_name"))
    if n1 and n2:
        return n1 == n2
    if ref.get("horse_no") is not None and result_row.get("horse_no") is not None:
        return int(ref["horse_no"]) == int(result_row["horse_no"])
    return False


def _find_ev_bucket_key(ev: float) -> str:
    for bkt in EV_BUCKETS:
        if bkt["lo"] <= ev < bkt["hi"]:
            return str(bkt["key"])
    return EV_BUCKETS[-1]["key"]


def _init_tier_acc() -> dict[str, dict[str, Any]]:
    return {
        t: {
            "tier": t,
            "label": TIER_LABELS[t],
            "races": 0,
            "banker_wins": 0,
            "banker_places": 0,
            "q_hits": 0,
            "qp_hits": 0,
            "banker_flat_staked": 0.0,
            "banker_flat_profit": 0.0,
            "value_bets": 0,
            "value_wins": 0,
            "value_flat_staked": 0.0,
            "value_flat_profit": 0.0,
            "value_kelly_staked": 0.0,
            "value_kelly_profit": 0.0,
        }
        for t in TIER_ORDER
    }


def _finalize_tier_acc(acc: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in TIER_ORDER:
        d = acc[t]
        races = d["races"]
        out.append(
            {
                "tier": t,
                "label": d["label"],
                "races": races,
                "banker_wins": d["banker_wins"],
                "banker_win_rate": round(d["banker_wins"] / races, 4) if races else 0.0,
                "banker_places": d["banker_places"],
                "banker_place_rate": round(d["banker_places"] / races, 4) if races else 0.0,
                "q_hits": d["q_hits"],
                "q_rate": round(d["q_hits"] / races, 4) if races else 0.0,
                "qp_hits": d["qp_hits"],
                "qp_rate": round(d["qp_hits"] / races, 4) if races else 0.0,
                "banker_flat_profit": round(d["banker_flat_profit"], 2),
                "banker_flat_roi_pct": (
                    round(d["banker_flat_profit"] / d["banker_flat_staked"] * 100.0, 2)
                    if d["banker_flat_staked"] > 0
                    else 0.0
                ),
                "value_bets": d["value_bets"],
                "value_wins": d["value_wins"],
                "value_flat_profit": round(d["value_flat_profit"], 2),
                "value_flat_roi_pct": (
                    round(d["value_flat_profit"] / d["value_flat_staked"] * 100.0, 2)
                    if d["value_flat_staked"] > 0
                    else 0.0
                ),
                "value_kelly_roi_pct": (
                    round(d["value_kelly_profit"] / d["value_kelly_staked"] * 100.0, 2)
                    if d["value_kelly_staked"] > 0
                    else 0.0
                ),
            }
        )
    return out


def _init_ev_acc() -> dict[str, dict[str, Any]]:
    return {
        b["key"]: {
            "key": b["key"],
            "bucket": b["label"],
            "count": 0,
            "odds_sum": 0.0,
            "ev_sum": 0.0,
            "pred_win_sum": 0.0,
            "wins": 0,
            "places": 0,
            "flat_staked": 0.0,
            "flat_profit": 0.0,
            "kelly_staked": 0.0,
            "kelly_profit": 0.0,
        }
        for b in EV_BUCKETS
    }


def _finalize_ev_acc(acc: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in EV_BUCKETS:
        d = acc[b["key"]]
        n = d["count"]
        out.append(
            {
                "key": d["key"],
                "bucket": d["bucket"],
                "count": n,
                "avg_odds": round(d["odds_sum"] / n, 2) if n else 0.0,
                "avg_ev_pct": round((d["ev_sum"] / n) * 100.0, 2) if n else 0.0,
                "pred_win_pct": round((d["pred_win_sum"] / n) * 100.0, 2) if n else 0.0,
                "actual_wins": d["wins"],
                "actual_win_pct": round((d["wins"] / n) * 100.0, 2) if n else 0.0,
                "actual_places": d["places"],
                "actual_place_pct": round((d["places"] / n) * 100.0, 2) if n else 0.0,
                "flat_profit": round(d["flat_profit"], 2),
                "flat_roi_pct": (
                    round(d["flat_profit"] / d["flat_staked"] * 100.0, 2)
                    if d["flat_staked"] > 0
                    else 0.0
                ),
                "kelly_profit": round(d["kelly_profit"], 2),
                "kelly_roi_pct": (
                    round(d["kelly_profit"] / d["kelly_staked"] * 100.0, 2)
                    if d["kelly_staked"] > 0
                    else 0.0
                ),
            }
        )
    return out


def _init_loss_acc() -> dict[str, dict[str, Any]]:
    return {
        code: {
            "code": code,
            "label": HOT_BANKER_LOSS_LABELS[code],
            "win_losses": 0,
            "place_losses": 0,
            "primary_count": 0,
            "flat_loss_units": 0.0,
        }
        for code in HOT_BANKER_LOSS_ORDER
    }


def _finalize_loss_acc(acc: dict[str, dict[str, Any]], total_hot_losses: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for code in HOT_BANKER_LOSS_ORDER:
        d = acc[code]
        out.append(
            {
                "code": code,
                "label": d["label"],
                "win_losses": d["win_losses"],
                "place_losses": d["place_losses"],
                "primary_count": d["primary_count"],
                "share_pct": round((d["win_losses"] / total_hot_losses) * 100.0, 1) if total_hot_losses > 0 else 0.0,
                "flat_loss_units": round(d["flat_loss_units"], 2),
            }
        )
    return out


def classify_hot_banker_loss_causes(
    race_snap: dict[str, Any],
    banker_snap: dict[str, Any],
    *,
    bk_win: bool,
    bk_place: bool,
    eval_odds: float | None,
    official_odds: float | None,
    bk_ev: float | None,
    bk_result_row: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Classify why a hot banker failed to win (or missed places) into standardized causes:
      - PRICE_TRAP  : overbet / low odds (<1.8) / well below model fair odds / deep negative EV
      - PACE_LOCK   : slow-pace trap for closer/midfield, wide-draw pace burn, or scratching pace shift
      - WEIGHT_TAX  : heavy carried weight, post-win weight/rating hike, or class step-up
      - CHAOS_FIELD : >=3 debutants, lightly raced (<3 starts), open/high-entropy race
    Returns None if banker won or did not qualify as a hot banker.
    """
    if not banker_snap or bk_win:
        return None

    ref_odds = eval_odds if (eval_odds is not None and eval_odds > 1.0) else official_odds
    eff_wp = _safe_float(banker_snap.get("blended_win_prob")) or _safe_float(banker_snap.get("win_prob")) or 0.0
    mkt_rank = banker_snap.get("mkt_rank")
    is_hot = bool(
        (ref_odds is not None and ref_odds <= HOT_BANKER_MAX_ODDS)
        or (mkt_rank is not None and int(mkt_rank) <= 2)
        or banker_snap.get("hot_favourite")
        or banker_snap.get("is_overbet_no_edge")
        or (ref_odds is None and eff_wp >= 0.22)
    )
    if not is_hot:
        return None

    downgrade_codes = set(banker_snap.get("downgrade_codes") or [])
    flags_txt = " ".join(str(x) for x in (banker_snap.get("anchor_risk_flags") or []))
    causes: list[str] = []

    # 1. PRICE_TRAP
    model_fair = _safe_float(banker_snap.get("model_fair_win_odds"))
    if model_fair is None:
        m_wp = _safe_float(banker_snap.get("win_prob"))
        model_fair = round(1.0 / max(m_wp, 0.005), 2) if (m_wp and m_wp > 0) else _safe_float(banker_snap.get("fair_win_odds"))
    is_price_trap = bool(
        banker_snap.get("is_overbet_no_edge")
        or banker_snap.get("gate_status") == "OVERBET_NO_EDGE"
        or (ref_odds is not None and ref_odds < DEFAULT_MIN_ODDS)
        or (ref_odds is not None and model_fair is not None and ref_odds < model_fair * MIN_BANKER_FAIR_RATIO and (bk_ev is None or bk_ev < 0.0))
        or (bk_ev is not None and bk_ev <= -0.10 and ref_odds is not None and ref_odds <= HOT_BANKER_MAX_ODDS)
    )
    if is_price_trap:
        causes.append("PRICE_TRAP")

    # 2. PACE_LOCK (including scratching pace shift)
    pace_type = str(race_snap.get("pace_type") or "")
    style = str(banker_snap.get("style") or (bk_result_row or {}).get("style") or "")
    scr_front = int(race_snap.get("scratched_front_runners_count") or 0)
    scr_cnt = len(race_snap.get("scratched_nos") or [])
    is_pace_lock = bool(
        "PACE_LOCK" in downgrade_codes
        or "SCRATCHING_PACE_SHIFT" in downgrade_codes
        or (pace_type == "偏慢步速" and style in ("後上", "居中"))
        or scr_front >= 1
        or scr_cnt >= 2
    )
    if is_pace_lock:
        causes.append("PACE_LOCK")

    # 3. WEIGHT_TAX
    eff_w = _safe_float(banker_snap.get("effective_weight")) or _safe_float((bk_result_row or {}).get("actual_weight"))
    rc_val = int(banker_snap.get("rating_change") or 0)
    is_weight_tax = bool(
        "WEIGHT_TAX" in downgrade_codes
        or banker_snap.get("post_win_heavy_weight")
        or (eff_w is not None and eff_w >= 132.0)
        or rc_val >= 6
        or any(k in flags_txt for k in ("負重磅", "加分", "升班"))
    )
    if is_weight_tax:
        causes.append("WEIGHT_TAX")

    # 4. CHAOS_FIELD
    deb_cnt = int(race_snap.get("debutants_count") or 0)
    bk_starts = banker_snap.get("starts_count")
    comp = str(race_snap.get("competitiveness") or "")
    ent = _safe_float(race_snap.get("live_entropy")) or _safe_float(race_snap.get("entropy")) or 0.0
    is_chaos = bool(
        "CHAOS_FIELD" in downgrade_codes
        or deb_cnt >= 3
        or (bk_starts is not None and int(bk_starts) < 3)
        or comp in ("新馬混戰", "混戰場次")
        or ent >= 0.945
        or any(k in flags_txt for k in ("初出新馬", "混戰", "少賽經驗"))
    )
    if is_chaos:
        causes.append("CHAOS_FIELD")

    primary_cause = causes[0] if causes else "UNCLASSIFIED"
    return {
        "is_hot_banker": True,
        "missed_place": not bk_place,
        "ref_odds": round(ref_odds, 2) if ref_odds is not None else None,
        "primary_cause": primary_cause,
        "causes": causes,
        "labels": [HOT_BANKER_LOSS_LABELS[c] for c in causes if c in HOT_BANKER_LOSS_LABELS],
    }


def evaluate_post_race_review(
    snapshots: list[dict[str, Any]],
    recent_results: list[dict[str, Any]],
    model_weight: float = DEFAULT_MODEL_WEIGHT,
    min_ev: float = DEFAULT_MIN_EV,
    min_odds: float = DEFAULT_MIN_ODDS,
    max_odds: float = DEFAULT_MAX_ODDS,
    archived_scratched: dict[str, dict[int, set[int]]] | None = None,
) -> dict[str, Any]:
    """
    Reconcile saved pre-race snapshots chronologically against official HKJC results.
    Returns structured review report with cumulative metrics, tier & EV bucket breakdowns,
    daily reviews, equity curve, and pending (unsettled) snapshots.
    """
    # Group official results by (date, race_no)
    results_by_date_race: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for row in recent_results or []:
        d = str(row.get("date") or "").strip()
        rno = row.get("race_no")
        if d and rno is not None:
            results_by_date_race[(d, int(rno))].append(row)

    # Sort snapshots chronologically for true sequential Kelly bankroll compounding
    ordered_snaps = sorted(snapshots, key=lambda s: str((s.get("meeting") or {}).get("date", "")))

    # Cumulative accumulators
    cum_races = 0
    cum_runners = 0
    cum_banker_wins = 0
    cum_banker_places = 0
    cum_top3_winner_hits = 0
    cum_q_hits = 0
    cum_qp_hits = 0
    cum_top3_q_hits = 0
    cum_dark_places = 0
    cum_dark_total = 0

    cum_banker_flat_staked = 0.0
    cum_banker_flat_profit = 0.0

    cum_val_bets = 0
    cum_val_wins = 0
    cum_val_places = 0
    cum_val_flat_staked = 0.0
    cum_val_flat_profit = 0.0

    kelly_bankroll = 100.0
    kelly_peak = 100.0
    kelly_max_dd = 0.0
    equity_curve: list[dict[str, Any]] = []

    # Calibration accumulators
    cal_races = 0
    cal_runners = 0
    model_ll = 0.0
    market_ll = 0.0
    blended_ll = 0.0
    model_brier = 0.0
    market_brier = 0.0
    blended_brier = 0.0

    cum_tier_acc = _init_tier_acc()
    cum_ev_acc = _init_ev_acc()
    cum_loss_acc = _init_loss_acc()
    cum_hot_banker_losses = 0
    cum_hot_banker_place_losses = 0
    cum_overbet_gate_blocked = 0

    daily_reviews: list[dict[str, Any]] = []
    pending_snapshots: list[dict[str, Any]] = []
    all_settled_value_bets: list[dict[str, Any]] = []

    for snap in ordered_snaps:
        meeting = snap.get("meeting") or {}
        m_date = str(meeting.get("date") or "").strip()
        m_venue = str(meeting.get("venue") or "")
        m_venue_code = str(meeting.get("venue_code") or "")
        snap_races = snap.get("races") or []
        if not m_date or not snap_races:
            continue

        day_races_settled: list[dict[str, Any]] = []
        day_unsettled_count = 0

        day_banker_wins = 0
        day_banker_places = 0
        day_top3_winner_hits = 0
        day_q_hits = 0
        day_qp_hits = 0
        day_top3_q_hits = 0
        day_banker_flat_staked = 0.0
        day_banker_flat_profit = 0.0

        day_val_bets: list[dict[str, Any]] = []
        day_val_wins = 0
        day_val_places = 0
        day_val_flat_staked = 0.0
        day_val_flat_profit = 0.0
        day_kelly_start = kelly_bankroll
        day_tier_acc = _init_tier_acc()
        day_loss_acc = _init_loss_acc()
        day_hot_banker_losses = 0
        day_hot_banker_place_losses = 0
        day_overbet_gate_blocked = 0
        day_odds_sources: set[str] = set()

        for sr in sorted(snap_races, key=lambda x: int(x.get("race_no") or 0)):
            rno = int(sr.get("race_no") or 0)
            res_rows = results_by_date_race.get((m_date, rno)) or []
            if len(res_rows) < 4:
                day_unsettled_count += 1
                continue

            runners_snap = sr.get("runners") or []
            if not runners_snap:
                day_unsettled_count += 1
                continue

            raw_sorted_res = sorted(res_rows, key=lambda x: int(x.get("place") or 99))

            # Map each snapshot runner -> actual result row first so foreign-race / cross-date
            # contaminated rows (e.g. HKJC LocalResults fallback to prior meeting) are filtered out!
            matched_rows: dict[int, dict[str, Any]] = {}
            official_odds_map: dict[int, float] = {}
            for r in runners_snap:
                hno = int(r["horse_no"])
                mrow = _match_result_row(r, raw_sorted_res)
                if mrow is not None:
                    matched_rows[hno] = mrow
                    ow = _safe_float(mrow.get("win_odds"))
                    if ow is not None and 1.0 < ow < 999.0:
                        official_odds_map[hno] = ow

            if not matched_rows:
                day_unsettled_count += 1
                continue

            # Prefer strictly matched runner result rows (eliminates duplicate place=1 rows from
            # cross-date pollution while preserving normal synthetic tests where >=3 runners match).
            if len(matched_rows) >= min(3, len(runners_snap)):
                sorted_res = sorted(
                    matched_rows.values(),
                    key=lambda x: (int(x.get("place") or 99), _norm_name(x.get("horse_name"))),
                )
            else:
                sorted_res = raw_sorted_res

            winners = [x for x in sorted_res if int(x.get("place") or 99) == 1]
            if not winners:
                day_unsettled_count += 1
                continue

            actual_field = int(sorted_res[0].get("field_size") or len(sorted_res))
            place_spots = 3 if actual_field >= 8 else 2
            top2_rows = [x for x in sorted_res if int(x.get("place") or 99) <= 2]
            top_place_rows = [x for x in sorted_res if int(x.get("place") or 99) <= place_spots]

            # Exclude late-scratched runners (recorded in snapshot or archived scratched_runners.json)
            # that did not actually run (absent from matched_rows) from calibration, legs, top3, and dark_horse.
            race_scratched_nos: set[int] = set()
            for raw_s in sr.get("scratched_nos") or []:
                try:
                    race_scratched_nos.add(int(raw_s))
                except Exception:
                    pass
            if archived_scratched:
                race_scratched_nos.update(archived_scratched.get(m_date, {}).get(rno, set()))
            late_scratched_nos = {hno for hno in race_scratched_nos if hno not in matched_rows}

            active_runners_snap = [
                r for r in runners_snap
                if int(r["horse_no"]) not in late_scratched_nos
            ]
            if not active_runners_snap:
                active_runners_snap = list(runners_snap)

            # Determine pre-race live odds vs official SP fallback for EV calculation.
            # Guard against HKJC unopened-pool sentinel odds (>= 999.0) or sparse pools (<50% coverage /
            # broken overround <0.50) which previously caused +4600%~+17800% EV anomalies.
            pre_race_odds_map = {
                int(r["horse_no"]): float(r["live_win_odds"])
                for r in active_runners_snap
                if _safe_float(r.get("live_win_odds")) is not None and 1.01 <= float(r["live_win_odds"]) < 999.0
            }
            min_pre_coverage = max(2, int(len(active_runners_snap) * 0.5)) if len(active_runners_snap) >= 4 else 2
            pre_overround = sum(1.0 / o for o in pre_race_odds_map.values()) if pre_race_odds_map else 0.0
            pre_overround_ok = True if len(pre_race_odds_map) < 4 else (pre_overround >= 0.50)
            use_pre_race_odds = len(pre_race_odds_map) >= min_pre_coverage and pre_overround_ok
            eval_odds_map = pre_race_odds_map if use_pre_race_odds else official_odds_map
            odds_source = "pre_race_live" if use_pre_race_odds else ("official_sp_fallback" if len(official_odds_map) >= 2 else "no_odds")
            day_odds_sources.add(odds_source)

            # Compute market-blended probabilities consistently with backtester.py
            blended_map = (
                blend_with_market_odds(active_runners_snap, eval_odds_map, model_weight=model_weight)
                if eval_odds_map
                else {}
            )

            # Calibration accumulation for this race (over active/non-scratched runners only)
            n_run = len(active_runners_snap)
            raw_mod = {
                int(r["horse_no"]): max(1e-6, float(r.get("win_prob") or (1.0 / n_run)))
                for r in active_runners_snap
            }
            sum_mod = sum(raw_mod.values()) or 1.0
            norm_mod = {k: v / sum_mod for k, v in raw_mod.items()}

            raw_mkt = {
                int(r["horse_no"]): blended_map[int(r["horse_no"])]["mkt_prob"]
                if int(r["horse_no"]) in blended_map
                else (1.0 / n_run)
                for r in active_runners_snap
            }
            sum_mkt = sum(raw_mkt.values()) or 1.0
            norm_mkt = {k: v / sum_mkt for k, v in raw_mkt.items()}

            raw_bld = {
                int(r["horse_no"]): (
                    float(r["blended_win_prob"])
                    if (use_pre_race_odds and r.get("blended_win_prob") is not None)
                    else (
                        blended_map[int(r["horse_no"])]["blended_prob"]
                        if int(r["horse_no"]) in blended_map
                        else float(r.get("win_prob") or (1.0 / n_run))
                    )
                )
                for r in active_runners_snap
            }
            sum_bld = sum(raw_bld.values()) or 1.0
            norm_bld = {k: v / sum_bld for k, v in raw_bld.items()}

            matched_winner_hnos = [
                int(r["horse_no"])
                for r in active_runners_snap
                if int(r["horse_no"]) in matched_rows and int(matched_rows[int(r["horse_no"])].get("place") or 99) == 1
            ]
            if matched_winner_hnos:
                cal_races += 1
                n_win = len(matched_winner_hnos)
                for r in active_runners_snap:
                    hno = int(r["horse_no"])
                    mrow = matched_rows.get(hno)
                    y = 1.0 if (mrow and int(mrow.get("place") or 99) == 1) else 0.0
                    p_mod = max(1e-6, norm_mod[hno])
                    p_mkt = max(1e-6, norm_mkt[hno])
                    p_bld = max(1e-6, norm_bld[hno])
                    cal_runners += 1
                    model_brier += (p_mod - y) ** 2
                    market_brier += (p_mkt - y) ** 2
                    blended_brier += (p_bld - y) ** 2
                    if y > 0.5:
                        model_ll += (-math.log(p_mod)) / n_win
                        market_ll += (-math.log(p_mkt)) / n_win
                        blended_ll += (-math.log(p_bld)) / n_win

            # Evaluate Banker, Legs, Top-3, Dark Horse hits (excluding late-scratched non-runners)
            def _is_late_scratched_ref(ref: dict[str, Any] | None) -> bool:
                if not isinstance(ref, dict) or not late_scratched_nos:
                    return False
                try:
                    return ref.get("horse_no") is not None and int(ref["horse_no"]) in late_scratched_nos
                except Exception:
                    return False

            bk = sr.get("banker") or {}
            bk_late_scratched = _is_late_scratched_ref(bk)
            legs = [lg for lg in (sr.get("legs") or []) if not _is_late_scratched_ref(lg)]
            top3 = [t_ref for t_ref in (sr.get("top3") or []) if not _is_late_scratched_ref(t_ref)]
            raw_dk = sr.get("dark_horse") or {}
            dk = {} if _is_late_scratched_ref(raw_dk) else raw_dk
            tier = str(sr.get("tier") or bk.get("tier") or "C")
            if tier not in TIER_ORDER:
                tier = "C"

            bk_win = bool(bk and any(_runner_identity_matches(bk, w) for w in winners))
            bk_place = bool(bk and any(_runner_identity_matches(bk, p) for p in top_place_rows))
            top3_win = any(
                _runner_identity_matches(t_ref, w)
                for t_ref in top3
                for w in winners
            )

            bk_in_top2 = bool(bk and any(_runner_identity_matches(bk, p) for p in top2_rows))
            leg_in_top2 = any(
                _runner_identity_matches(lg, p)
                for lg in legs
                for p in top2_rows
            )
            q_hit = bool(bk_in_top2 and leg_in_top2)

            leg_in_place = any(
                _runner_identity_matches(lg, p)
                for lg in legs
                for p in top_place_rows
            )
            qp_hit = bool(bk_place and leg_in_place)

            top2_matched_in_top3 = sum(
                1 for p in top2_rows if any(_runner_identity_matches(t_ref, p) for t_ref in top3)
            )
            top3_q_hit = top2_matched_in_top3 >= 2

            dk_place = False
            if dk:
                cum_dark_total += 1
                dk_place = any(_runner_identity_matches(dk, p) for p in top_place_rows)
                if dk_place:
                    cum_dark_places += 1

            # Banker actual placement & flat-stake Win PnL (HKJC pari-mutuel uses official SP)
            bk_res_row = _match_result_row(bk, sorted_res) if bk else None
            bk_actual_place = int(bk_res_row["place"]) if (bk_res_row and bk_res_row.get("place")) else None
            bk_actual_odds = (
                _safe_float(bk_res_row.get("win_odds"))
                if bk_res_row
                else None
            ) or _safe_float(bk.get("live_win_odds"))
            bk_flat_pnl: float | None = None
            if not bk_late_scratched and bk_actual_odds is not None and bk_actual_odds > 1.0:
                bk_flat_pnl = round((bk_actual_odds - 1.0) if bk_win else -1.0, 2)
                day_banker_flat_staked += 1.0
                day_banker_flat_profit += bk_flat_pnl
                cum_banker_flat_staked += 1.0
                cum_banker_flat_profit += bk_flat_pnl
                for t_acc in (cum_tier_acc[tier], day_tier_acc[tier]):
                    t_acc["banker_flat_staked"] += 1.0
                    t_acc["banker_flat_profit"] += bk_flat_pnl

            # Accumulate race hit counters
            cum_races += 1
            cum_runners += len(matched_rows)
            if bk_win:
                cum_banker_wins += 1
                day_banker_wins += 1
            if bk_place:
                cum_banker_places += 1
                day_banker_places += 1
            if top3_win:
                cum_top3_winner_hits += 1
                day_top3_winner_hits += 1
            if q_hit:
                cum_q_hits += 1
                day_q_hits += 1
            if qp_hit:
                cum_qp_hits += 1
                day_qp_hits += 1
            if top3_q_hit:
                cum_top3_q_hits += 1
                day_top3_q_hits += 1

            for t_acc in (cum_tier_acc[tier], day_tier_acc[tier]):
                t_acc["races"] += 1
                if bk_win:
                    t_acc["banker_wins"] += 1
                if bk_place:
                    t_acc["banker_places"] += 1
                if q_hit:
                    t_acc["q_hits"] += 1
                if qp_hit:
                    t_acc["qp_hits"] += 1

            # Evaluate EV buckets (all matched runners with valid odds) + Value Bets (flat & 1/4-Kelly)
            race_settled_value_picks: list[dict[str, Any]] = []
            for r in runners_snap:
                hno = int(r["horse_no"])
                mrow = matched_rows.get(hno)
                if mrow is None:
                    continue

                eval_odd = eval_odds_map.get(hno)
                bm = blended_map.get(hno)
                if use_pre_race_odds and r.get("ev") is not None and eval_odd is not None:
                    r_ev = float(r["ev"])
                    r_bprob = float(r.get("blended_win_prob") or (bm["blended_prob"] if bm else r.get("win_prob") or 0.0))
                elif bm is not None and eval_odd is not None:
                    r_ev = float(bm["ev"])
                    r_bprob = float(bm["blended_prob"])
                else:
                    continue

                actual_pla = int(mrow.get("place") or 99)
                won = actual_pla == 1
                placed = actual_pla <= place_spots
                payout_odd = _safe_float(mrow.get("win_odds")) or eval_odd
                if payout_odd is None or payout_odd <= 1.0:
                    continue

                flat_pnl = (payout_odd - 1.0) if won else -1.0
                k_frac = min(KELLY_CAP, max(0.0, (r_ev / max(0.1, eval_odd - 1.0)) * KELLY_FRACTION)) if r_ev > 0 else 0.0

                # EV bucket accumulation (every matched runner with odds)
                bkt_key = _find_ev_bucket_key(r_ev)
                eb = cum_ev_acc[bkt_key]
                eb["count"] += 1
                eb["odds_sum"] += payout_odd
                eb["ev_sum"] += r_ev
                eb["pred_win_sum"] += r_bprob
                if won:
                    eb["wins"] += 1
                if placed:
                    eb["places"] += 1
                eb["flat_staked"] += 1.0
                eb["flat_profit"] += flat_pnl
                if k_frac > 0:
                    eb["kelly_staked"] += k_frac * 100.0
                    eb["kelly_profit"] += (k_frac * 100.0) * flat_pnl

                # Qualifying Value Bet tracking (matches backtester.py guardrails)
                if r_ev >= min_ev and min_odds <= eval_odd <= max_odds:
                    k_stake = kelly_bankroll * k_frac
                    k_pnl = k_stake * flat_pnl
                    kelly_bankroll += k_pnl
                    kelly_peak = max(kelly_peak, kelly_bankroll)
                    dd = (kelly_peak - kelly_bankroll) / max(1e-9, kelly_peak) * 100.0
                    kelly_max_dd = max(kelly_max_dd, dd)

                    cum_val_bets += 1
                    cum_val_flat_staked += 1.0
                    cum_val_flat_profit += flat_pnl
                    day_val_flat_staked += 1.0
                    day_val_flat_profit += flat_pnl
                    if won:
                        cum_val_wins += 1
                        day_val_wins += 1
                    if placed:
                        cum_val_places += 1
                        day_val_places += 1

                    for t_acc in (cum_tier_acc[tier], day_tier_acc[tier]):
                        t_acc["value_bets"] += 1
                        if won:
                            t_acc["value_wins"] += 1
                        t_acc["value_flat_staked"] += 1.0
                        t_acc["value_flat_profit"] += flat_pnl
                        t_acc["value_kelly_staked"] += k_stake
                        t_acc["value_kelly_profit"] += k_pnl

                    bet_rec = {
                        "date": m_date,
                        "venue": m_venue,
                        "race_no": rno,
                        "horse_no": hno,
                        "horse_name": r.get("horse_name", ""),
                        "tier": tier,
                        "eval_odds": round(eval_odd, 2),
                        "official_odds": round(payout_odd, 2),
                        "odds_source": odds_source,
                        "model_prob": round(float(r.get("win_prob") or 0.0), 4),
                        "blended_prob": round(r_bprob, 4),
                        "fair_win_odds": r.get("fair_win_odds"),
                        "ev": round(r_ev, 4),
                        "kelly_pct": round(k_frac * 100.0, 2),
                        "actual_place": actual_pla,
                        "won": won,
                        "placed": placed,
                        "flat_profit": round(flat_pnl, 2),
                        "kelly_profit": round(k_pnl, 2),
                    }
                    race_settled_value_picks.append(bet_rec)
                    day_val_bets.append(bet_rec)
                    all_settled_value_bets.append(bet_rec)

            # Build concise actual Top 3 list for UI display
            actual_top3 = [
                {
                    "place": int(x.get("place") or 0),
                    "horse_name": x.get("horse_name", ""),
                    "brand_no": _norm_brand(x.get("brand_no")),
                    "draw": x.get("draw"),
                    "win_odds": _safe_float(x.get("win_odds")),
                }
                for x in sorted_res[:3]
            ]

            bk_hno_int = int(bk["horse_no"]) if bk.get("horse_no") is not None else None
            bk_pre_odd = (
                pre_race_odds_map.get(bk_hno_int)
                if (use_pre_race_odds and bk_hno_int is not None)
                else None
            )
            if use_pre_race_odds and bk.get("ev") is not None and bk_pre_odd is not None:
                bk_ev_eff = bk.get("ev")
            elif bk_hno_int is not None and bk_hno_int in blended_map:
                bk_ev_eff = blended_map[bk_hno_int]["ev"]
            else:
                bk_ev_eff = None

            if bk and (bk.get("is_overbet_no_edge") or bk.get("gate_status") == "OVERBET_NO_EDGE"):
                cum_overbet_gate_blocked += 1
                day_overbet_gate_blocked += 1

            bk_eval_odd = eval_odds_map.get(bk_hno_int) if bk_hno_int is not None else bk_pre_odd
            hot_loss = classify_hot_banker_loss_causes(
                sr,
                bk,
                bk_win=bk_win,
                bk_place=bk_place,
                eval_odds=bk_eval_odd,
                official_odds=bk_actual_odds,
                bk_ev=bk_ev_eff,
                bk_result_row=bk_res_row,
            )
            if hot_loss is not None:
                cum_hot_banker_losses += 1
                day_hot_banker_losses += 1
                if hot_loss["missed_place"]:
                    cum_hot_banker_place_losses += 1
                    day_hot_banker_place_losses += 1
                loss_u = abs(bk_flat_pnl) if (bk_flat_pnl is not None and bk_flat_pnl < 0) else 1.0
                for c_code in hot_loss["causes"]:
                    if c_code in cum_loss_acc:
                        for l_acc in (cum_loss_acc[c_code], day_loss_acc[c_code]):
                            l_acc["win_losses"] += 1
                            if hot_loss["missed_place"]:
                                l_acc["place_losses"] += 1
                            if c_code == hot_loss["primary_cause"]:
                                l_acc["primary_count"] += 1
                            l_acc["flat_loss_units"] += loss_u

            day_races_settled.append(
                {
                    "race_no": rno,
                    "race_name": sr.get("race_name", ""),
                    "post_time": sr.get("post_time", ""),
                    "distance": sr.get("distance"),
                    "surface": sr.get("surface", ""),
                    "going": sorted_res[0].get("going") or sr.get("going", ""),
                    "competitiveness": sr.get("competitiveness", ""),
                    "tier": tier,
                    "tier_label": TIER_LABELS[tier],
                    "odds_source": odds_source,
                    "banker": {
                        "horse_no": bk.get("horse_no"),
                        "horse_name": bk.get("horse_name", ""),
                        "win_prob": (
                            bk.get("blended_win_prob")
                            if (use_pre_race_odds and bk.get("blended_win_prob") is not None)
                            else bk.get("win_prob")
                        ),
                        "place_prob": (
                            bk.get("blended_place_prob")
                            if (use_pre_race_odds and bk.get("blended_place_prob") is not None)
                            else bk.get("place_prob")
                        ),
                        "fair_win_odds": bk.get("fair_win_odds"),
                        "pre_race_odds": bk_pre_odd,
                        "official_odds": bk_actual_odds,
                        "ev": round(float(bk_ev_eff), 4) if bk_ev_eff is not None else None,
                        "actual_place": bk_actual_place,
                        "flat_profit": bk_flat_pnl,
                        "is_safe_anchor": bool(bk.get("is_safe_anchor")),
                        "gate_status": bk.get("gate_status", "PASS"),
                        "recommended_action": bk.get("recommended_action", "WIN_Q_BANKER"),
                        "downgrade_count": int(bk.get("downgrade_count") or 0),
                    } if bk else None,
                    "hot_banker_loss": hot_loss,
                    "legs": [f"#{lg['horse_no']} {lg['horse_name']}" for lg in legs],
                    "actual_top3": actual_top3,
                    "hits": {
                        "banker_win": bk_win,
                        "banker_place": bk_place,
                        "top3_winner": top3_win,
                        "banker_3legs_q": q_hit,
                        "banker_3legs_qp": qp_hit,
                        "top3_q": top3_q_hit,
                        "dark_horse_place": dk_place,
                    },
                    "value_picks": race_settled_value_picks,
                }
            )

        if not day_races_settled:
            safe_cnt = sum(1 for r in snap_races if (r.get("banker") or {}).get("is_safe_anchor"))
            val_cnt = sum(int(r.get("value_picks_count") or 0) for r in snap_races)
            pending_snapshots.append(
                {
                    "date": m_date,
                    "weekday": meeting.get("weekday", ""),
                    "venue": m_venue,
                    "venue_code": m_venue_code,
                    "races_count": len(snap_races),
                    "live_odds_available": bool(snap.get("live_odds_available")),
                    "live_odds_open_races": int(snap.get("live_odds_open_races") or 0),
                    "first_captured_at": snap.get("first_captured_at", ""),
                    "updated_at": snap.get("updated_at", ""),
                    "locked": bool(snap.get("locked")),
                    "safe_anchors_count": safe_cnt,
                    "value_picks_count": val_cnt,
                }
            )
            continue

        n_day = len(day_races_settled)
        day_kelly_roi_pct = round(((kelly_bankroll - day_kelly_start) / max(1e-9, day_kelly_start)) * 100.0, 2)
        day_flat_roi_pct = (
            round(day_val_flat_profit / day_val_flat_staked * 100.0, 2)
            if day_val_flat_staked > 0
            else 0.0
        )
        day_bk_flat_roi_pct = (
            round(day_banker_flat_profit / day_banker_flat_staked * 100.0, 2)
            if day_banker_flat_staked > 0
            else 0.0
        )

        equity_curve.append(
            {
                "date": m_date,
                "venue": m_venue,
                "races_settled": n_day,
                "flat_profit_cum": round(cum_val_flat_profit, 2),
                "banker_flat_profit_cum": round(cum_banker_flat_profit, 2),
                "kelly_bankroll": round(kelly_bankroll, 2),
                "bets_cum": cum_val_bets,
            }
        )

        wt_sum = snap.get("weather_track_summary") or {}
        day_going = wt_sum.get("turf_going") or next(
            (x["going"] for x in day_races_settled if x.get("going")), ""
        )

        daily_reviews.append(
            {
                "date": m_date,
                "weekday": meeting.get("weekday", ""),
                "venue": m_venue,
                "venue_code": m_venue_code,
                "going": day_going,
                "first_captured_at": snap.get("first_captured_at", ""),
                "updated_at": snap.get("updated_at", ""),
                "odds_sources": sorted(day_odds_sources),
                "races_total": len(snap_races),
                "races_settled": n_day,
                "races_pending": day_unsettled_count,
                "summary": {
                    "banker_wins": day_banker_wins,
                    "banker_win_rate": round(day_banker_wins / n_day, 4),
                    "banker_places": day_banker_places,
                    "banker_place_rate": round(day_banker_places / n_day, 4),
                    "top3_winner_hits": day_top3_winner_hits,
                    "top3_winner_rate": round(day_top3_winner_hits / n_day, 4),
                    "banker_3legs_q_hits": day_q_hits,
                    "banker_3legs_q_rate": round(day_q_hits / n_day, 4),
                    "banker_3legs_qp_hits": day_qp_hits,
                    "banker_3legs_qp_rate": round(day_qp_hits / n_day, 4),
                    "top3_q_hits": day_top3_q_hits,
                    "top3_q_rate": round(day_top3_q_hits / n_day, 4),
                    "banker_flat_profit": round(day_banker_flat_profit, 2),
                    "banker_flat_roi_pct": day_bk_flat_roi_pct,
                    "value_bets": len(day_val_bets),
                    "value_wins": day_val_wins,
                    "value_places": day_val_places,
                    "value_win_rate": round(day_val_wins / len(day_val_bets), 4) if day_val_bets else 0.0,
                    "flat_profit": round(day_val_flat_profit, 2),
                    "flat_roi_pct": day_flat_roi_pct,
                    "kelly_roi_pct": day_kelly_roi_pct,
                    "kelly_end_bankroll": round(kelly_bankroll, 2),
                    "hot_banker_losses": day_hot_banker_losses,
                    "hot_banker_place_losses": day_hot_banker_place_losses,
                    "overbet_gate_blocked": day_overbet_gate_blocked,
                },
                "tier_breakdown": _finalize_tier_acc(day_tier_acc),
                "hot_banker_loss_breakdown": _finalize_loss_acc(day_loss_acc, day_hot_banker_losses),
                "value_bets": day_val_bets,
                "races": day_races_settled,
            }
        )

    # Newest meeting first for UI / Telegram display
    daily_reviews_desc = list(reversed(daily_reviews))
    pending_desc = list(reversed(pending_snapshots))

    cum_flat_roi = (
        round(cum_val_flat_profit / cum_val_flat_staked * 100.0, 2)
        if cum_val_flat_staked > 0
        else 0.0
    )
    cum_bk_flat_roi = (
        round(cum_banker_flat_profit / cum_banker_flat_staked * 100.0, 2)
        if cum_banker_flat_staked > 0
        else 0.0
    )
    cum_kelly_roi = round(kelly_bankroll - 100.0, 2)

    return {
        "ok": True,
        "generated_at": _fmt_hkt(),
        "config": {
            "model_weight": model_weight,
            "min_ev": min_ev,
            "odds_range": [min_odds, max_odds],
            "kelly_fraction": KELLY_FRACTION,
            "kelly_cap_pct": round(KELLY_CAP * 100.0, 1),
        },
        "has_settled_reviews": len(daily_reviews_desc) > 0,
        "latest_settled_date": daily_reviews_desc[0]["date"] if daily_reviews_desc else None,
        "cumulative": {
            "meetings_settled": len(daily_reviews_desc),
            "races_settled": cum_races,
            "runners_settled": cum_runners,
            "pending_meetings_count": len(pending_desc),
            "banker_wins": cum_banker_wins,
            "banker_win_rate": round(cum_banker_wins / cum_races, 4) if cum_races else 0.0,
            "banker_places": cum_banker_places,
            "banker_place_rate": round(cum_banker_places / cum_races, 4) if cum_races else 0.0,
            "top3_winner_hits": cum_top3_winner_hits,
            "top3_winner_rate": round(cum_top3_winner_hits / cum_races, 4) if cum_races else 0.0,
            "banker_3legs_q_hits": cum_q_hits,
            "banker_3legs_q_rate": round(cum_q_hits / cum_races, 4) if cum_races else 0.0,
            "banker_3legs_qp_hits": cum_qp_hits,
            "banker_3legs_qp_rate": round(cum_qp_hits / cum_races, 4) if cum_races else 0.0,
            "top3_q_hits": cum_top3_q_hits,
            "top3_q_rate": round(cum_top3_q_hits / cum_races, 4) if cum_races else 0.0,
            "dark_horse_places": cum_dark_places,
            "dark_horse_place_rate": round(cum_dark_places / cum_dark_total, 4) if cum_dark_total else 0.0,
            "banker_flat_staked": round(cum_banker_flat_staked, 2),
            "banker_flat_profit": round(cum_banker_flat_profit, 2),
            "banker_flat_roi_pct": cum_bk_flat_roi,
            "value_bets": cum_val_bets,
            "value_wins": cum_val_wins,
            "value_places": cum_val_places,
            "value_win_rate": round(cum_val_wins / cum_val_bets, 4) if cum_val_bets else 0.0,
            "value_place_rate": round(cum_val_places / cum_val_bets, 4) if cum_val_bets else 0.0,
            "flat_staked": round(cum_val_flat_staked, 2),
            "flat_profit": round(cum_val_flat_profit, 2),
            "flat_roi_pct": cum_flat_roi,
            "kelly_final_bankroll": round(kelly_bankroll, 2),
            "kelly_roi_pct": cum_kelly_roi,
            "kelly_max_drawdown_pct": round(kelly_max_dd, 2),
            "hot_banker_losses": cum_hot_banker_losses,
            "hot_banker_place_losses": cum_hot_banker_place_losses,
            "overbet_gate_blocked": cum_overbet_gate_blocked,
            "calibration": {
                "races": cal_races,
                "model_logloss": round(model_ll / cal_races, 4) if cal_races else None,
                "market_logloss": round(market_ll / cal_races, 4) if cal_races else None,
                "blended_logloss": round(blended_ll / cal_races, 4) if cal_races else None,
                "model_brier": round(model_brier / cal_runners, 5) if cal_runners else None,
                "market_brier": round(market_brier / cal_runners, 5) if cal_runners else None,
                "blended_brier": round(blended_brier / cal_runners, 5) if cal_runners else None,
            },
        },
        "tier_breakdown": _finalize_tier_acc(cum_tier_acc),
        "ev_breakdown": _finalize_ev_acc(cum_ev_acc),
        "hot_banker_loss_breakdown": _finalize_loss_acc(cum_loss_acc, cum_hot_banker_losses),
        "equity_curve": equity_curve,
        "daily_reviews": daily_reviews_desc,
        "recent_value_bets": all_settled_value_bets[-30:],
        "pending_snapshots": pending_desc,
    }


def lock_settled_snapshots(
    recent_results: list[dict[str, Any]],
    snapshots_dir: Path = SNAPSHOTS_DIR,
    archives_dir: Path | None = ARCHIVES_DIR,
) -> int:
    """Mark any snapshot meeting whose races are all in recent_results as locked."""
    if not recent_results:
        return 0
    settled_by_date: dict[str, set[int]] = defaultdict(set)
    for row in recent_results:
        d = str(row.get("date") or "").strip()
        rno = row.get("race_no")
        if d and rno is not None:
            settled_by_date[d].add(int(rno))

    targets: list[Path] = []
    if snapshots_dir and snapshots_dir.exists():
        targets.extend(sorted(snapshots_dir.glob("*.json")))
    if archives_dir and archives_dir.exists():
        targets.extend(sorted(archives_dir.glob("*/pre_race_snapshot.json")))

    locked_count = 0
    for p in targets:
        if not p.is_file() or p.name.endswith(".tmp"):
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(doc, dict) or doc.get("locked"):
            continue
        m_date = str((doc.get("meeting") or {}).get("date") or "").strip()
        races = doc.get("races") or []
        rnos = {int(r["race_no"]) for r in races if r.get("race_no") is not None}
        if not m_date or not rnos:
            continue
        settled_rnos = settled_by_date.get(m_date) or set()
        if not settled_rnos:
            continue
        changed = False
        for r in races:
            if r.get("race_no") is not None and int(r["race_no"]) in settled_rnos and not r.get("locked"):
                r["locked"] = True
                changed = True
        if rnos.issubset(settled_rnos):
            doc["locked"] = True
            changed = True
            locked_count += 1
        if changed:
            _atomic_write_json(p, doc, compact=False)
    return locked_count


def build_and_save_post_race_review(
    recent_results: list[dict[str, Any]] | None = None,
    snapshots_dir: Path = SNAPSHOTS_DIR,
    archives_dir: Path | None = ARCHIVES_DIR,
    output_path: Path = REVIEW_OUTPUT_PATH,
    model_weight: float = DEFAULT_MODEL_WEIGHT,
    min_ev: float = DEFAULT_MIN_EV,
    min_odds: float = DEFAULT_MIN_ODDS,
    max_odds: float = DEFAULT_MAX_ODDS,
) -> dict[str, Any]:
    """Load all archived snapshots, reconcile with recent + archived results, and write post_race_review.json."""
    base_results = recent_results if recent_results is not None else load_recent_results()
    archived_results = load_archived_race_results(archives_dir=archives_dir)
    results = _merge_result_rows(base_results, archived_results)
    lock_settled_snapshots(results, snapshots_dir=snapshots_dir, archives_dir=archives_dir)
    snapshots = load_all_prediction_snapshots(snapshots_dir=snapshots_dir, archives_dir=archives_dir)
    archived_scratched = load_archived_scratched_by_date(archives_dir=archives_dir)
    review = evaluate_post_race_review(
        snapshots=snapshots,
        recent_results=results,
        model_weight=model_weight,
        min_ev=min_ev,
        min_odds=min_odds,
        max_odds=max_odds,
        archived_scratched=archived_scratched,
    )
    if output_path.exists():
        try:
            existing = json.loads(output_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                prev_cmp = {k: v for k, v in existing.items() if k != "generated_at"}
                curr_cmp = {k: v for k, v in review.items() if k != "generated_at"}
                if prev_cmp == curr_cmp:
                    review["generated_at"] = existing.get("generated_at", review["generated_at"])
                    return review
        except Exception:
            pass
    _atomic_write_json(output_path, review, compact=False)
    return review


def review_for_date(
    race_date: str | None = None,
    recent_results: list[dict[str, Any]] | None = None,
    snapshots_dir: Path = SNAPSHOTS_DIR,
    archives_dir: Path | None = ARCHIVES_DIR,
    output_path: Path = REVIEW_OUTPUT_PATH,
    dist_dir: Path | None = None,
    min_ev: float = DEFAULT_MIN_EV,
) -> dict[str, Any]:
    """
    Reconcile post-race review using archived pre-race snapshot + race results (optionally
    targeting a specific `race_date`), save `post_race_review.json`, and optionally update
    a static site dist directory (`dist/data/post_race_review.json` & inline `racing_snapshot.json`).
    """
    target_date = str(race_date or "").strip() or None
    base_results = recent_results if recent_results is not None else load_recent_results()
    if target_date and archives_dir:
        date_rows = load_archived_race_results(race_date=target_date, archives_dir=archives_dir)
        base_results = _merge_result_rows(base_results, date_rows)

    review = build_and_save_post_race_review(
        recent_results=base_results,
        snapshots_dir=snapshots_dir,
        archives_dir=archives_dir,
        output_path=output_path,
        min_ev=min_ev,
    )

    daily_list = review.get("daily_reviews") or []
    daily_review = (
        next((d for d in daily_list if d.get("date") == target_date), None)
        if target_date
        else (daily_list[0] if daily_list else None)
    )
    settled_races_count = int((daily_review or {}).get("races_settled") or 0)

    dist_updated = False
    if dist_dir is not None:
        data_out = Path(dist_dir) / "data"
        data_out.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(data_out / "post_race_review.json", review, compact=True)
        snap_p = data_out / "racing_snapshot.json"
        if snap_p.exists():
            try:
                snap = json.loads(snap_p.read_text(encoding="utf-8"))
                if isinstance(snap, dict):
                    snap["post_race_review"] = review
                    attach_review_insights_to_meeting(snap, review)
                    _atomic_write_json(snap_p, snap, compact=True)
            except Exception:
                pass
        dist_updated = True

    return {
        "race_date": target_date or (daily_review or {}).get("date") or "",
        "settled_races_count": settled_races_count,
        "daily_review": daily_review,
        "review": review,
        "dist_updated": dist_updated,
    }


def load_post_race_review(path: Path = REVIEW_OUTPUT_PATH) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_review_notified_state(path: Path = REVIEW_NOTIFIED_PATH) -> dict[str, Any]:
    """Load notified review dates mapping (backward-compatible with legacy single-date JSON)."""
    if not path.exists():
        return {"last_notified_date": None, "notified_dates": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"last_notified_date": None, "notified_dates": {}}
        raw_map = data.get("notified_dates")
        notified_dates: dict[str, dict[str, Any]] = {}
        if isinstance(raw_map, dict):
            for k, v in raw_map.items():
                d = str(k or "").strip()
                if d:
                    notified_dates[d] = dict(v) if isinstance(v, dict) else {"notified_at": str(v or "")}
        legacy_date = str(data.get("last_notified_date") or "").strip()
        if legacy_date and legacy_date not in notified_dates:
            notified_dates[legacy_date] = {
                "notified_at": str(data.get("notified_at") or ""),
                "complete": True,
            }
        latest = max(notified_dates.keys()) if notified_dates else (legacy_date or None)
        return {"last_notified_date": latest, "notified_dates": notified_dates}
    except Exception:
        return {"last_notified_date": None, "notified_dates": {}}


def load_last_review_notified_date(path: Path = REVIEW_NOTIFIED_PATH) -> str | None:
    return load_review_notified_state(path).get("last_notified_date")


def is_review_already_notified(
    meeting_date: str,
    *,
    races_settled: int | None = None,
    races_total: int | None = None,
    path: Path = REVIEW_NOTIFIED_PATH,
) -> bool:
    """Return True if `meeting_date` was already notified (with equal or fuller settlement coverage)."""
    d = str(meeting_date or "").strip()
    if not d:
        return False
    state = load_review_notified_state(path)
    entry = (state.get("notified_dates") or {}).get(d)
    if not entry:
        return False
    prev_settled = entry.get("races_settled")
    prev_complete = entry.get("complete")
    if prev_complete is False and races_settled is not None and prev_settled is not None:
        if int(races_settled) > int(prev_settled):
            return False
    if (
        prev_complete is False
        and races_settled is not None
        and races_total is not None
        and int(races_total) > 0
        and int(races_settled) >= int(races_total)
    ):
        return False
    return True


def mark_review_notified_date(
    meeting_date: str,
    path: Path = REVIEW_NOTIFIED_PATH,
    *,
    races_settled: int | None = None,
    races_total: int | None = None,
) -> None:
    d = str(meeting_date or "").strip()
    if not d:
        return
    state = load_review_notified_state(path)
    notified_dates = dict(state.get("notified_dates") or {})
    now_str = _fmt_hkt()
    complete = True
    if races_settled is not None and races_total is not None and int(races_total) > 0:
        complete = int(races_settled) >= int(races_total)
    rec: dict[str, Any] = {"notified_at": now_str, "complete": complete}
    if races_settled is not None:
        rec["races_settled"] = int(races_settled)
    if races_total is not None:
        rec["races_total"] = int(races_total)
    notified_dates[d] = rec
    latest_date = max(notified_dates.keys())
    _atomic_write_json(
        path,
        {
            "last_notified_date": latest_date,
            "notified_at": now_str,
            "notified_dates": dict(sorted(notified_dates.items())),
        },
        compact=False,
    )


def _canonical_loss_pair(c1: str, c2: str) -> tuple[str, str]:
    order = {code: idx for idx, code in enumerate(HOT_BANKER_LOSS_ORDER)}
    pair = sorted((str(c1), str(c2)), key=lambda x: (order.get(x, 99), x))
    return pair[0], pair[1]


def build_review_insights_index(
    review_data: dict[str, Any] | None,
    min_tier_sample: int = MIN_TIER_SAMPLE,
    min_ev_sample: int = MIN_EV_SAMPLE,
) -> dict[str, Any]:
    """
    Build a read-only lookup index from `post_race_review.json` for pre-race UI cards
    and Telegram briefings (tier hit-rate/ROI, EV bucket hit-rate/ROI, and hot-banker
    loss cause / pair frequencies). Never alters model weights or probabilities.
    """
    rev = review_data if isinstance(review_data, dict) else {}
    cum = rev.get("cumulative") or {}
    has_settled = bool(rev.get("has_settled_reviews")) and int(cum.get("races_settled") or 0) > 0

    tier_map: dict[str, dict[str, Any]] = {}
    tier_by_code = {str(t.get("tier") or ""): t for t in (rev.get("tier_breakdown") or []) if isinstance(t, dict)}
    for t in TIER_ORDER:
        row = tier_by_code.get(t) or {}
        races = int(row.get("races") or 0)
        sufficient = races >= min_tier_sample
        win_rate = float(row.get("banker_win_rate") or 0.0)
        place_rate = float(row.get("banker_place_rate") or 0.0)
        q_rate = float(row.get("q_rate") or 0.0)
        qp_rate = float(row.get("qp_rate") or 0.0)
        bk_roi = float(row.get("banker_flat_roi_pct") or 0.0)
        val_bets = int(row.get("value_bets") or 0)
        val_roi = float(row.get("value_flat_roi_pct") or 0.0)
        if sufficient:
            summary_text = (
                f"歷史 {races} 場｜獨贏 {win_rate * 100:.0f}%・位置 {place_rate * 100:.0f}%"
                f"・位Q {qp_rate * 100:.0f}%・膽ROI {bk_roi:+.0f}%"
            )
            compact_text = f"歷史({races}場): 獨贏{win_rate * 100:.0f}% / 位{place_rate * 100:.0f}% / ROI {bk_roi:+.0f}%"
        else:
            summary_text = f"樣本累積中（已結算 {races}/{min_tier_sample} 場）"
            compact_text = f"樣本累積中({races}/{min_tier_sample}場)"
        tier_map[t] = {
            "tier": t,
            "label": TIER_LABELS[t],
            "races": races,
            "min_sample": min_tier_sample,
            "sufficient": sufficient,
            "banker_win_rate": round(win_rate, 4),
            "banker_place_rate": round(place_rate, 4),
            "q_rate": round(q_rate, 4),
            "qp_rate": round(qp_rate, 4),
            "banker_flat_roi_pct": round(bk_roi, 2),
            "value_bets": val_bets,
            "value_flat_roi_pct": round(val_roi, 2),
            "summary_text": summary_text,
            "compact_text": compact_text,
        }

    ev_map: dict[str, dict[str, Any]] = {}
    ev_by_key = {str(e.get("key") or ""): e for e in (rev.get("ev_breakdown") or []) if isinstance(e, dict)}
    for bkt in EV_BUCKETS:
        k = str(bkt["key"])
        row = ev_by_key.get(k) or {}
        cnt = int(row.get("count") or 0)
        sufficient = cnt >= min_ev_sample
        win_pct = float(row.get("actual_win_pct") or 0.0)
        place_pct = float(row.get("actual_place_pct") or 0.0)
        flat_roi = float(row.get("flat_roi_pct") or 0.0)
        if sufficient:
            summary_text = f"歷史 {cnt} 注｜勝 {win_pct:.1f}%・位 {place_pct:.1f}%・ROI {flat_roi:+.1f}%"
            compact_text = f"EV區間({cnt}注): 勝{win_pct:.0f}%/位{place_pct:.0f}%/ROI {flat_roi:+.0f}%"
        else:
            summary_text = f"樣本累積中（已結算 {cnt}/{min_ev_sample} 注）"
            compact_text = f"樣本累積中({cnt}/{min_ev_sample}注)"
        ev_map[k] = {
            "key": k,
            "bucket": str(row.get("bucket") or bkt["label"]),
            "count": cnt,
            "min_sample": min_ev_sample,
            "sufficient": sufficient,
            "actual_win_pct": round(win_pct, 2),
            "actual_place_pct": round(place_pct, 2),
            "flat_roi_pct": round(flat_roi, 2),
            "summary_text": summary_text,
            "compact_text": compact_text,
        }

    loss_causes: dict[str, dict[str, Any]] = {}
    loss_by_code = {
        str(x.get("code") or ""): x
        for x in (rev.get("hot_banker_loss_breakdown") or [])
        if isinstance(x, dict)
    }
    for code in HOT_BANKER_LOSS_ORDER:
        row = loss_by_code.get(code) or {}
        loss_causes[code] = {
            "code": code,
            "label": HOT_BANKER_LOSS_LABELS[code],
            "win_losses": int(row.get("win_losses") or 0),
            "place_losses": int(row.get("place_losses") or 0),
            "primary_count": int(row.get("primary_count") or 0),
            "share_pct": float(row.get("share_pct") or 0.0),
        }

    # Count pair-level co-occurrence of loss causes across all settled races
    pair_acc: dict[str, dict[str, Any]] = {}
    for day in rev.get("daily_reviews") or []:
        if not isinstance(day, dict):
            continue
        for race_rec in day.get("races") or []:
            if not isinstance(race_rec, dict):
                continue
            hl = race_rec.get("hot_banker_loss") or {}
            causes = [c for c in (hl.get("causes") or []) if c in HOT_BANKER_LOSS_LABELS]
            uniq = list(dict.fromkeys(causes))
            if len(uniq) < 2:
                continue
            missed_place = bool(hl.get("missed_place"))
            for i in range(len(uniq)):
                for j in range(i + 1, len(uniq)):
                    p1, p2 = _canonical_loss_pair(uniq[i], uniq[j])
                    pk = f"{p1}+{p2}"
                    entry = pair_acc.setdefault(
                        pk,
                        {
                            "pair_key": pk,
                            "codes": [p1, p2],
                            "win_losses": 0,
                            "place_losses": 0,
                        },
                    )
                    entry["win_losses"] += 1
                    if missed_place:
                        entry["place_losses"] += 1

    for entry in pair_acc.values():
        entry["is_high_freq"] = bool(
            entry["win_losses"] >= MIN_COMBO_HISTORICAL_LOSSES
            or tuple(entry["codes"]) in PRIORITY_HIGH_FREQ_LOSS_COMBOS
        )

    return {
        "has_settled_reviews": has_settled,
        "meetings_settled": int(cum.get("meetings_settled") or 0),
        "races_settled": int(cum.get("races_settled") or 0),
        "latest_settled_date": rev.get("latest_settled_date"),
        "min_tier_sample": min_tier_sample,
        "min_ev_sample": min_ev_sample,
        "tiers": tier_map,
        "ev_buckets": ev_map,
        "loss_causes": loss_causes,
        "loss_combos": pair_acc,
        "total_hot_banker_losses": int(cum.get("hot_banker_losses") or 0),
    }


def derive_banker_pre_race_risk_codes(
    race: dict[str, Any],
    banker: dict[str, Any] | None,
    live_odd: float | None = None,
    live_ev: float | None = None,
) -> list[str]:
    """
    Map a race banker's pre-race attributes, gate status, and downgrade conditions
    into the 4 standardized hot-banker loss taxonomy codes:
    PRICE_TRAP / PACE_LOCK / WEIGHT_TAX / CHAOS_FIELD.
    """
    if not banker:
        return []

    codes: set[str] = set()
    dg_codes = {str(c) for c in (banker.get("downgrade_codes") or [])}
    flags_text = " ".join(
        [str(f) for f in (banker.get("anchor_risk_flags") or [])]
        + [str((c or {}).get("label") or "") for c in (banker.get("downgrade_conditions") or [])]
    )

    # Locate full runner dict if present on race
    bk_no = banker.get("horse_no")
    bk_runner: dict[str, Any] = {}
    if bk_no is not None:
        for r in race.get("runners") or []:
            if r.get("horse_no") is not None and int(r["horse_no"]) == int(bk_no):
                bk_runner = r
                break

    eff_odd = _safe_float(live_odd)
    if eff_odd is None:
        eff_odd = _safe_float(banker.get("live_win_odds"))
    if eff_odd is None:
        eff_odd = _safe_float(bk_runner.get("live_win_odds"))

    eff_ev = _safe_float(live_ev)
    if eff_ev is None:
        eff_ev = _safe_float(banker.get("live_ev"))
    if eff_ev is None:
        eff_ev = _safe_float(bk_runner.get("live_ev"))

    model_fair = _safe_float(banker.get("model_fair_win_odds"))
    if model_fair is None:
        raw_wp = _safe_float(banker.get("win_prob")) or _safe_float(bk_runner.get("win_prob"))
        if raw_wp and raw_wp > 0:
            model_fair = round(1.0 / max(raw_wp, 0.005), 2)

    # 1. PRICE_TRAP
    if (
        banker.get("is_overbet_no_edge")
        or banker.get("gate_status") == "OVERBET_NO_EDGE"
        or (eff_odd is not None and eff_odd < 1.8)
        or (eff_odd is not None and model_fair is not None and eff_odd < model_fair * MIN_BANKER_FAIR_RATIO)
        or (eff_odd is not None and eff_odd <= HOT_BANKER_MAX_ODDS and eff_ev is not None and eff_ev <= -0.10)
    ):
        codes.add("PRICE_TRAP")

    # 2. PACE_LOCK
    if (
        "PACE_LOCK" in dg_codes
        or "SCRATCHING_PACE_SHIFT" in dg_codes
        or "SLOW_PACE_DISADVANTAGE" in dg_codes
        or "SCRATCHED_PACE_IMPACT" in dg_codes
        or "慢步速" in flags_text
        or "步速" in flags_text
    ):
        codes.add("PACE_LOCK")

    # 3. WEIGHT_TAX
    eff_w = _safe_float(bk_runner.get("effective_weight"))
    if eff_w is None:
        eff_w = _safe_float(bk_runner.get("weight"))
    if (
        "WEIGHT_TAX" in dg_codes
        or "WEIGHT_OR_CLASS_RISE" in dg_codes
        or bool(bk_runner.get("post_win_heavy_weight"))
        or (eff_w is not None and eff_w >= 131.0)
        or any(tok in flags_text for tok in ("重磅", "加磅", "加分", "升班", "負重"))
    ):
        codes.add("WEIGHT_TAX")

    # 4. CHAOS_FIELD
    debutants = int(race.get("debutants_count") or 0)
    starts_cnt = banker.get("starts_count")
    if starts_cnt is None:
        starts_cnt = bk_runner.get("starts_count")
    live_ent = _safe_float(race.get("live_entropy"))
    if (
        "CHAOS_FIELD" in dg_codes
        or "MULTI_DEBUTANTS" in dg_codes
        or debutants >= 3
        or (starts_cnt is not None and int(starts_cnt) < 3)
        or (live_ent is not None and live_ent >= 0.945)
        or any(tok in flags_text for tok in ("新馬", "混戰", "少賽經驗"))
    ):
        codes.add("CHAOS_FIELD")

    return [c for c in HOT_BANKER_LOSS_ORDER if c in codes]


def evaluate_banker_soft_risk_advisory(
    race: dict[str, Any],
    banker: dict[str, Any] | None,
    review_data: dict[str, Any] | None = None,
    live_odd: float | None = None,
    live_ev: float | None = None,
) -> dict[str, Any]:
    """
    Soft risk advisory (軟性風控提示) when a race's banker triggers high-frequency
    hot-banker loss combinations (e.g. PRICE_TRAP + WEIGHT_TAX or PRICE_TRAP + CHAOS_FIELD,
    or any active pair with >=2 cumulative losses in post_race_review.json).
    Purely advisory — does NOT modify model weights or probabilities.
    """
    active_codes = derive_banker_pre_race_risk_codes(race, banker, live_odd=live_odd, live_ev=live_ev)
    insights = build_review_insights_index(review_data)
    loss_combos = insights.get("loss_combos") or {}
    loss_causes = insights.get("loss_causes") or {}

    matched_combos: list[dict[str, Any]] = []
    if len(active_codes) >= 2:
        for i in range(len(active_codes)):
            for j in range(i + 1, len(active_codes)):
                p1, p2 = _canonical_loss_pair(active_codes[i], active_codes[j])
                pk = f"{p1}+{p2}"
                hist = loss_combos.get(pk)
                is_priority = (p1, p2) in PRIORITY_HIGH_FREQ_LOSS_COMBOS
                hist_losses = int((hist or {}).get("win_losses") or 0)
                hist_place_losses = int((hist or {}).get("place_losses") or 0)
                if is_priority or hist_losses >= MIN_COMBO_HISTORICAL_LOSSES:
                    matched_combos.append(
                        {
                            "pair_key": pk,
                            "codes": [p1, p2],
                            "is_priority": is_priority,
                            "historical_win_losses": hist_losses,
                            "historical_place_losses": hist_place_losses,
                        }
                    )

    if not matched_combos:
        return {
            "triggered": False,
            "severity": "none",
            "active_codes": active_codes,
            "matched_combos": [],
            "badge_text": "",
            "detail_text": "",
            "recommendation": "",
        }

    # Sort highest historical losses first, then priority combos
    matched_combos.sort(
        key=lambda x: (x["historical_win_losses"], 1 if x["is_priority"] else 0),
        reverse=True,
    )
    combo_display = " + ".join(active_codes)
    top_match = matched_combos[0]
    has_price_trap = "PRICE_TRAP" in active_codes
    severity = "high" if has_price_trap else "medium"
    recommendation = "避開重注獨贏，改輕注位置Q或觀望"

    evidence_parts: list[str] = []
    if top_match["historical_win_losses"] > 0:
        evidence_parts.append(
            f"歷史同組合倒灶 {top_match['historical_win_losses']} 場"
            f"（失位 {top_match['historical_place_losses']} 場）"
        )
    cause_bits = []
    for c in active_codes:
        ci = loss_causes.get(c) or {}
        if int(ci.get("win_losses") or 0) > 0:
            cause_bits.append(f"{c} {ci['win_losses']}場({ci['share_pct']:.0f}%)")
    if cause_bits:
        evidence_parts.append("累計敗因：" + " / ".join(cause_bits))

    if evidence_parts:
        detail_text = f"{'；'.join(evidence_parts)}｜軟性風控：{recommendation}"
    else:
        detail_text = f"歷史樣本累積中｜高風險疊加（{combo_display}），軟性風控：{recommendation}"

    badge_text = f"⚠️ 軟性風控：{combo_display}｜避開重注獨贏"

    return {
        "triggered": True,
        "severity": severity,
        "active_codes": active_codes,
        "matched_combos": matched_combos,
        "badge_text": badge_text,
        "detail_text": detail_text,
        "recommendation": recommendation,
    }


def attach_review_insights_to_meeting(
    analyzed: dict[str, Any],
    review_data: dict[str, Any] | None,
) -> dict[str, Any]:
    """
    Attach read-only historical review insights (tier_breakdown, ev_breakdown, soft risk advisory)
    to an analyzed meeting dict for frontend rendering without touching model weights or scores.
    """
    insights = build_review_insights_index(review_data)
    analyzed["review_insights"] = insights

    by_rno: dict[int, dict[str, Any]] = {}
    for race in analyzed.get("races") or []:
        rec = race.get("recommendations") or {}
        bk = rec.get("banker")
        has_pos_ev = any(
            (_safe_float(r.get("live_ev")) or -1.0) >= DEFAULT_MIN_EV
            and DEFAULT_MIN_ODDS <= (_safe_float(r.get("live_win_odds")) or 0.0) <= DEFAULT_MAX_ODDS
            for r in (race.get("runners") or [])
            if not r.get("scratched")
        )
        tier, tier_label = classify_recommendation_tier(race, bk, has_positive_ev_pick=has_pos_ev)
        tier_hist = insights["tiers"].get(tier)
        soft_adv = evaluate_banker_soft_risk_advisory(race, bk, review_data=review_data)
        rec["review_tier"] = tier
        rec["review_tier_label"] = tier_label
        rec["tier_history"] = tier_hist
        rec["soft_risk_advisory"] = soft_adv
        if race.get("race_no") is not None:
            by_rno[int(race["race_no"])] = rec

    for b in analyzed.get("best_bets") or []:
        rno = b.get("race_no")
        rec = by_rno.get(int(rno)) if rno is not None else None
        if rec:
            b["review_tier"] = rec.get("review_tier")
            b["review_tier_label"] = rec.get("review_tier_label")
            b["tier_history"] = rec.get("tier_history")
            b["soft_risk_advisory"] = rec.get("soft_risk_advisory")

    return analyzed


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC Post-Race Review & Pre-Race Snapshot Manager")
    parser.add_argument("--date", default="", help="Specific race date (YYYY-MM-DD) to reconcile from archive")
    parser.add_argument("--refresh-results", action="store_true", help="Fetch latest official HKJC results first")
    parser.add_argument("--max-meetings", type=int, default=16, help="Number of past meetings to fetch on refresh")
    parser.add_argument("--save-current", action="store_true", help="Save snapshot from cached racecard.json")
    parser.add_argument("--update-dist", default="", help="Optional static dist/racing path to update review JSON")
    parser.add_argument("--telegram-dry-run", action="store_true", help="Print Telegram post-race review dry-run summary")
    parser.add_argument("--min-ev", type=float, default=DEFAULT_MIN_EV, help="Minimum EV threshold for value bets")
    args = parser.parse_args()

    if args.refresh_results:
        print(f"正在抓取香港賽馬會近 {args.max_meetings} 個賽馬日官方賽果...")
        fresh_results = fetch_recent_results(max_meetings=args.max_meetings)
        if fresh_results:
            _atomic_write_json(DATA_DIR / "recent_results.json", fresh_results, compact=False)
            print(
                f"官方賽果更新完成：{len(fresh_results)} 匹次（{len({x['date'] for x in fresh_results})} 個賽日）。"
            )
            results = fresh_results
        else:
            print("未能抓取新賽果，改用本地快取 recent_results.json。")
            results = load_recent_results()
    else:
        results = load_recent_results()
    if args.save_current:
        rc = load_racecard()
        if rc.get("races"):
            analyzed = analyze_full_meeting(rc, results)
            res = save_prediction_snapshot(analyzed, recent_results=results)
            print("預測快照狀態：", res)

    target_date = args.date.strip() or None
    dist_path = Path(args.update_dist) if args.update_dist.strip() else None
    rev_out = review_for_date(
        race_date=target_date,
        recent_results=results,
        dist_dir=dist_path,
        min_ev=args.min_ev,
    )
    review = rev_out["review"]
    cum = review["cumulative"]
    print(f"=== HKJC 賽後檢討報告（已輸出至 {REVIEW_OUTPUT_PATH}）===")
    print(
        f"累計已結算：{cum['meetings_settled']} 個賽日 / {cum['races_settled']} 場"
        f"（待結算快照：{cum['pending_meetings_count']} 個）"
    )
    if target_date:
        dr = rev_out.get("daily_review")
        if dr:
            ds = dr.get("summary") or {}
            print(
                f"指定賽日 {target_date}（{dr.get('venue', '')}）：已結算 {dr.get('races_settled', 0)} 場 | "
                f"獨贏 {ds.get('banker_wins', 0)} | 位置 {ds.get('banker_places', 0)} | "
                f"入Q {ds.get('banker_3legs_q_hits', 0)} | 位置Q {ds.get('banker_3legs_qp_hits', 0)}"
            )
        else:
            print(f"指定賽日 {target_date}：暫無已結算賽果（待結算或未有歸檔快照）。")
    if cum["races_settled"] > 0:
        print(
            f"命中率：獨贏 {cum['banker_win_rate']*100:.1f}% | 位置 {cum['banker_place_rate']*100:.1f}% | "
            f"膽拖入Q {cum['banker_3legs_q_rate']*100:.1f}% | 位置Q {cum['banker_3legs_qp_rate']*100:.1f}%"
        )
        print(
            f"值博注單（{cum['value_bets']} 注）：平注盈虧 {cum['flat_profit']:+.2f}u "
            f"(ROI {cum['flat_roi_pct']:+.2f}%) | 1/4 凱利 ROI {cum['kelly_roi_pct']:+.2f}% "
            f"(最大回撤 {cum['kelly_max_drawdown_pct']:.2f}%)"
        )
    else:
        print("暫未有已完場且有賽前快照比對的賽日，待賽果公佈後會自動結算。")

    if args.telegram_dry_run:
        from telegram_notifier import build_post_race_review_messages

        msgs = build_post_race_review_messages(review_date=target_date, review_data=review)
        if msgs:
            for idx, m_txt in enumerate(msgs, 1):
                print(f"--- TELEGRAM REVIEW DRY-RUN MSG {idx} ({len(m_txt)} chars) ---")
                print(m_txt)
        else:
            print(f"賽日 {target_date or '-'} 暫未有已結算賽後檢討可推送。")


if __name__ == "__main__":
    main()
