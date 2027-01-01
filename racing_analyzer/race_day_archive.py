"""Race-Day Snapshot, Scratchings & Official Results Auto-Archiver for HKJC Racing Quant.

Maintains a structured per-race-date archive under `data/archives/<YYYY-MM-DD>/`:
  - `pre_race_snapshot.json`: Immutable-safe pre-race prediction snapshot (respecting
    all 4 overwrite-protection layers in `post_race_review.py` + timestamp monotonicity).
  - `latest_odds_snapshot.json`: Latest live odds, normalized active probabilities,
    and updated banker/legs state (guarded against older-timestamp overwrite).
  - `scratched_runners.json`: Current scratched runners by race, `scratched_hash`,
    and chronological audit history of scratching updates.
  - `race_results.json`: Archived official HKJC race results for that race date.
  - `audit/`: Preserved historical pre-race / latest-odds snapshots whenever scratchings
    or pre-race odds change, without ever overwriting locked post-race settled files.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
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
    is_runner_scratched,
    load_racecard,
    load_recent_results,
    refresh_racing_data,
)
from hkjc_racing_odds import (
    HKJCRacingOddsClient,
    enrich_meeting_with_live_odds,
    load_live_odds_cache,
    save_live_odds_cache,
)
from models import analyze_full_meeting, apply_scratchings_to_race
from post_race_review import (
    DEFAULT_LATE_GATE_GRACE_MINUTES,
    REVIEW_OUTPUT_PATH,
    SNAPSHOTS_DIR,
    _atomic_write_json,
    _build_race_snapshot_entry,
    _fmt_hkt,
    _now_hkt,
    _parse_race_post_dt_hkt,
    build_and_save_post_race_review,
    evaluate_race_lock_state,
    merge_race_going_history,
    merge_race_odds_history,
    save_prediction_snapshot,
)
from weather_track import (
    compile_weather_track_summary,
    fetch_meeting_weather_and_track,
    load_weather_track_cache,
    save_weather_track_cache,
)

HKT = timezone(timedelta(hours=8))
ARCHIVES_DIR = DATA_DIR / "archives"


def parse_snapshot_timestamp(ts: Any) -> datetime | None:
    """Parse ISO-8601 or 'YYYY-MM-DD HH:MM[:SS] HKT' timestamp into aware HKT datetime."""
    if isinstance(ts, datetime):
        return ts.astimezone(HKT) if ts.tzinfo else ts.replace(tzinfo=HKT)
    s = str(ts or "").strip()
    if not s:
        return None
    # ISO 8601
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=HKT)
        return dt.astimezone(HKT)
    except Exception:
        pass
    # HKT display strings like '2026-12-26 12:30 HKT' or '2026-12-26 12:30:15 HKT'
    cleaned = re.sub(r"\s+HKT$", "", s, flags=re.IGNORECASE).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=HKT)
        except Exception:
            continue
    return None


def is_stale_timestamp(incoming_ts: datetime | None, existing_ts: datetime | None) -> bool:
    """Return True if incoming snapshot timestamp is strictly older than existing timestamp."""
    if incoming_ts is None or existing_ts is None:
        return False
    return incoming_ts < existing_ts


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _extract_doc_timestamp(doc: dict[str, Any] | None) -> datetime | None:
    if not isinstance(doc, dict):
        return None
    for key in ("snapshot_timestamp", "updated_at", "captured_at", "fetched_at", "archived_at"):
        dt = parse_snapshot_timestamp(doc.get(key))
        if dt is not None:
            return dt
    return None


def _archive_dir_for_date(race_date: str, archives_dir: Path = ARCHIVES_DIR) -> Path:
    safe_date = re.sub(r"[^0-9\-]", "", str(race_date or "").strip())[:10]
    if not safe_date:
        raise ValueError("race_date must be a valid YYYY-MM-DD string")
    return archives_dir / safe_date


def _save_audit_copy(
    archive_dir: Path,
    prefix: str,
    existing_doc: dict[str, Any],
    now_dt: datetime,
) -> str:
    """Preserve a historical snapshot in `archives/<race_date>/audit/` before overwriting."""
    audit_dir = archive_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    old_hash = str(existing_doc.get("scratched_hash") or "nohash")[:12]
    ts_tag = now_dt.strftime("%Y%m%dT%H%M%S")
    audit_path = audit_dir / f"{prefix}_{old_hash}_{ts_tag}.json"
    idx = 1
    while audit_path.exists():
        audit_path = audit_dir / f"{prefix}_{old_hash}_{ts_tag}_{idx}.json"
        idx += 1
    _atomic_write_json(audit_path, existing_doc, compact=False)
    return str(audit_path)


def archive_pre_race_snapshot(
    analyzed: dict[str, Any],
    recent_results: list[dict[str, Any]] | None = None,
    archives_dir: Path = ARCHIVES_DIR,
    snapshots_dir: Path = SNAPSHOTS_DIR,
    now_hkt: datetime | None = None,
    snapshot_ts: datetime | str | None = None,
    allow_settled_init: bool = False,
    late_gate_grace_minutes: int = DEFAULT_LATE_GATE_GRACE_MINUTES,
) -> dict[str, Any]:
    """
    Archive `archives/<race_date>/pre_race_snapshot.json` while strictly respecting:
    1. Timestamp monotonicity (reject older snapshot overwriting newer snapshot).
    2. All 4 overwrite-protection rules from `post_race_review.save_prediction_snapshot`:
       - Locked / fully settled meetings are NEVER overwritten.
       - Settled meetings without prior snapshot are skipped unless `allow_settled_init=True`.
       - Per-race lock once settled or `now_hkt >= post_time`.
       - Never downgrade live-odds race to no-odds UNLESS `scratched_hash` changed.
    3. Audit preservation: when an unlocked pre-race snapshot is updated (e.g., new
       scratchings detected), archive the prior version under `audit/` before updating.
    """
    meeting = analyzed.get("meeting") or {}
    m_date = str(meeting.get("date") or "").strip()
    m_venue_code = str(meeting.get("venue_code") or "HK").strip().upper() or "HK"
    races = analyzed.get("races") or []
    if not m_date or not races:
        return {"saved": False, "reason": "empty_meeting", "race_date": m_date}

    now_dt = now_hkt or _now_hkt()
    eff_ts = parse_snapshot_timestamp(snapshot_ts) or now_dt
    eff_iso = eff_ts.isoformat()
    eff_hkt_str = _fmt_hkt(eff_ts)

    archive_dir = _archive_dir_for_date(m_date, archives_dir)
    pre_race_path = archive_dir / "pre_race_snapshot.json"
    existing = _read_json_safe(pre_race_path)

    # Guard 0: Reject stale-timestamp overwrite
    existing_ts = _extract_doc_timestamp(existing)
    if existing is not None and is_stale_timestamp(eff_ts, existing_ts):
        return {
            "saved": False,
            "reason": "stale_timestamp_rejected",
            "race_date": m_date,
            "path": str(pre_race_path),
            "existing_timestamp": existing.get("snapshot_timestamp") or existing.get("updated_at"),
            "incoming_timestamp": eff_iso,
            "scratched_hash": existing.get("scratched_hash"),
        }

    settled_rnos: set[int] = set()
    for rec in recent_results or []:
        if rec.get("date") == m_date and rec.get("race_no") is not None:
            settled_rnos.add(int(rec["race_no"]))

    # Guard 1: Existing locked or fully settled meeting -> freeze & refuse overwrite
    if existing is not None:
        existing_rnos = {int(r["race_no"]) for r in (existing.get("races") or []) if r.get("race_no") is not None}
        all_existing_settled = bool(existing_rnos) and existing_rnos.issubset(settled_rnos)
        if existing.get("locked") or all_existing_settled:
            if not existing.get("locked"):
                existing["locked"] = True
                for r in existing.get("races") or []:
                    r["locked"] = True
                _atomic_write_json(pre_race_path, existing, compact=False)
            return {
                "saved": False,
                "reason": "meeting_locked_settled",
                "race_date": m_date,
                "path": str(pre_race_path),
                "scratched_hash": existing.get("scratched_hash"),
            }

    # Guard 2: No existing snapshot, but all races already settled
    incoming_rnos = {int(r["race_no"]) for r in races if r.get("race_no") is not None}
    if existing is None and not allow_settled_init and incoming_rnos and incoming_rnos.issubset(settled_rnos):
        return {
            "saved": False,
            "reason": "meeting_already_settled_no_prior_snapshot",
            "race_date": m_date,
            "path": str(pre_race_path),
        }

    existing_by_rno: dict[int, dict[str, Any]] = {
        int(r["race_no"]): r
        for r in ((existing or {}).get("races") or [])
        if r.get("race_no") is not None
    }
    incoming_by_rno: dict[int, dict[str, Any]] = {
        int(r["race_no"]): _build_race_snapshot_entry(
            r,
            captured_at_str=eff_hkt_str,
            captured_at_iso=eff_iso,
            meeting_date=m_date,
            now_dt=eff_ts,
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

            # Guard 3: Dynamic per-race lock (official result / pool closed / grace exceeded)
            if is_race_locked or new_r is None:
                was_locked = bool(old_r.get("locked"))
                if is_race_locked and not was_locked:
                    old_r["locked"] = True
                    old_r["lock_reason"] = lock_reason or "locked"
                    old_r["locked_at"] = eff_hkt_str
                    locked_transition_count += 1
                else:
                    old_r["locked"] = was_locked
                merged_races.append(old_r)
                preserved_count += 1
                continue

            old_scr_hash = old_r.get("scratched_hash") or compute_scratched_hash({rno: old_r.get("scratched_nos") or []})
            new_scr_hash = new_r.get("scratched_hash") or compute_scratched_hash({rno: new_r.get("scratched_nos") or []})
            scratched_changed = old_scr_hash != new_scr_hash

            # Guard 4: Never downgrade live-odds race to no-odds UNLESS scratchings changed
            if old_r.get("live_odds_available") and not new_r.get("live_odds_available") and not scratched_changed:
                merged_races.append(old_r)
                preserved_count += 1
                continue

            merge_race_odds_history(old_r, new_r, meeting_date=m_date)
            merge_race_going_history(old_r, new_r, captured_at_str=eff_hkt_str)
            new_r["first_captured_at"] = old_r.get("first_captured_at") or old_r.get("captured_at") or eff_hkt_str
            new_r["pre_race_updates"] = int(old_r.get("pre_race_updates") or 0) + 1
            if lock_reason:
                new_r["lock_reason"] = lock_reason
            if scratched_changed:
                new_r["scratched_refresh"] = True
                scratched_changed_races.append(rno)
            merged_races.append(new_r)
            updated_count += 1
        elif new_r is not None:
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
        return {"saved": False, "reason": "no_pre_race_races_eligible", "race_date": m_date}

    meeting_scr_hash = compute_scratched_hash(merged_races)
    snapshot_key = build_cache_key(m_date, m_venue_code, meeting_scr_hash)
    live_open = sum(1 for r in merged_races if r.get("live_odds_available"))
    all_locked = all(bool(r.get("locked")) for r in merged_races)
    wt = analyzed.get("weather_track") or {}
    wt_w = wt.get("weather") or {}
    wt_t = wt.get("track") or {}

    snapshot_doc: dict[str, Any] = {
        "snapshot_version": 2,
        "snapshot_key": snapshot_key,
        "scratched_hash": meeting_scr_hash,
        "snapshot_timestamp": eff_iso,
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
        "first_captured_at": (existing or {}).get("first_captured_at") or eff_hkt_str,
        "updated_at": eff_hkt_str,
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

    def _strip_volatile_pre_race(doc: dict[str, Any]) -> dict[str, Any]:
        out = {
            k: v
            for k, v in doc.items()
            if k not in ("snapshot_timestamp", "updated_at", "first_captured_at")
        }
        races_clean = []
        for r in doc.get("races") or []:
            if isinstance(r, dict):
                races_clean.append(
                    {
                        rk: rv
                        for rk, rv in r.items()
                        if rk not in ("captured_at", "first_captured_at", "pre_race_updates")
                    }
                )
        out["races"] = races_clean
        return out

    if existing is not None:
        if updated_count == 0 and locked_transition_count == 0 and snapshot_doc["locked"] == existing.get("locked"):
            return {
                "saved": False,
                "reason": "preserved_existing_snapshot",
                "race_date": m_date,
                "path": str(pre_race_path),
                "preserved_races": preserved_count,
                "scratched_hash": meeting_scr_hash,
                "snapshot_key": snapshot_key,
                "scratched_changed_races": [],
            }
        # Guard 5: Skip no-op rewrite & duplicate audit/ backups when substantive content is unchanged
        if (
            not scratched_changed_races
            and locked_transition_count == 0
            and _strip_volatile_pre_race(existing) == _strip_volatile_pre_race(snapshot_doc)
        ):
            return {
                "saved": False,
                "reason": "unchanged_content",
                "race_date": m_date,
                "path": str(pre_race_path),
                "preserved_races": len(merged_races),
                "scratched_hash": meeting_scr_hash,
                "snapshot_key": snapshot_key,
                "scratched_changed_races": [],
            }

    audit_path = ""
    if existing is not None:
        old_hash = existing.get("scratched_hash") or compute_scratched_hash(existing)
        if old_hash != meeting_scr_hash or scratched_changed_races or updated_count > 0:
            audit_path = _save_audit_copy(archive_dir, "pre_race", existing, eff_ts)

    _atomic_write_json(pre_race_path, snapshot_doc, compact=False)

    # Keep legacy prediction_snapshots/ in sync (respecting its own 4-layer guards too)
    if snapshots_dir is not None:
        save_prediction_snapshot(
            analyzed,
            recent_results=recent_results,
            snapshots_dir=snapshots_dir,
            now_hkt=now_dt,
            allow_settled_init=allow_settled_init,
            late_gate_grace_minutes=late_gate_grace_minutes,
        )

    return {
        "saved": True,
        "reason": (
            "created"
            if existing is None
            else ("updated_scratched_refresh" if scratched_changed_races else "updated_pre_race")
        ),
        "race_date": m_date,
        "venue_code": m_venue_code,
        "path": str(pre_race_path),
        "audit_path": audit_path,
        "races_count": len(merged_races),
        "updated_races": updated_count,
        "preserved_races": preserved_count,
        "live_odds_open_races": live_open,
        "scratched_hash": meeting_scr_hash,
        "snapshot_key": snapshot_key,
        "snapshot_timestamp": eff_iso,
        "scratched_changed_races": scratched_changed_races,
    }


def archive_latest_odds_snapshot(
    analyzed: dict[str, Any],
    odds_payload: dict[str, Any] | None = None,
    archives_dir: Path = ARCHIVES_DIR,
    now_hkt: datetime | None = None,
    snapshot_ts: datetime | str | None = None,
) -> dict[str, Any]:
    """
    Archive `archives/<race_date>/latest_odds_snapshot.json` with timestamp monotonicity,
    scratched_hash tracking, and audit preservation on scratching updates.
    """
    meeting = analyzed.get("meeting") or {}
    m_date = str(meeting.get("date") or "").strip()
    m_venue_code = str(meeting.get("venue_code") or "HK").strip().upper() or "HK"
    races = analyzed.get("races") or []
    if not m_date or not races:
        return {"saved": False, "reason": "empty_meeting", "race_date": m_date}

    now_dt = now_hkt or _now_hkt()
    eff_ts = (
        parse_snapshot_timestamp(snapshot_ts)
        or parse_snapshot_timestamp((odds_payload or {}).get("snapshot_timestamp"))
        or parse_snapshot_timestamp((odds_payload or {}).get("fetched_at"))
        or now_dt
    )
    eff_iso = eff_ts.isoformat()
    eff_hkt_str = _fmt_hkt(eff_ts)

    archive_dir = _archive_dir_for_date(m_date, archives_dir)
    out_path = archive_dir / "latest_odds_snapshot.json"
    existing = _read_json_safe(out_path)
    existing_ts = _extract_doc_timestamp(existing)

    # Guard against older-timestamp snapshot overwriting newer snapshot
    if existing is not None and is_stale_timestamp(eff_ts, existing_ts):
        return {
            "saved": False,
            "reason": "stale_timestamp_rejected",
            "race_date": m_date,
            "path": str(out_path),
            "existing_timestamp": existing.get("snapshot_timestamp") or existing.get("updated_at"),
            "incoming_timestamp": eff_iso,
            "scratched_hash": existing.get("scratched_hash"),
        }

    # Check whether meeting pre-race snapshot is already locked (post-race settled)
    pre_doc = _read_json_safe(archive_dir / "pre_race_snapshot.json")
    if existing is not None and (existing.get("locked") or (pre_doc and pre_doc.get("locked"))):
        return {
            "saved": False,
            "reason": "meeting_locked_settled",
            "race_date": m_date,
            "path": str(out_path),
            "scratched_hash": existing.get("scratched_hash"),
        }

    scr_hash = compute_scratched_hash(analyzed)
    cache_key = build_cache_key(m_date, m_venue_code, scr_hash)
    old_hash = (existing or {}).get("scratched_hash")
    scratched_changed = bool(old_hash and old_hash != scr_hash)

    pre_races_by_rno: dict[int, dict[str, Any]] = {
        int(pr["race_no"]): pr
        for pr in ((pre_doc or {}).get("races") or [])
        if isinstance(pr, dict) and pr.get("race_no") is not None
    }
    races_out: list[dict[str, Any]] = []
    open_races = 0
    for r in races:
        rno_int = int(r["race_no"])
        live_meta = r.get("live_odds_meta") or {}
        if live_meta.get("available"):
            open_races += 1
        rec = r.get("recommendations") or {}
        active_r, scr_r = filter_scratched_runners(r.get("runners") or [])
        pre_r = pre_races_by_rno.get(rno_int) or {}
        races_out.append(
            {
                "race_no": rno_int,
                "race_name": r.get("race_name", ""),
                "post_time": r.get("post_time", ""),
                "active_field_size": len(active_r),
                "place_spots": int(r.get("place_spots") or (3 if len(active_r) >= 8 else 2)),
                "scratched_nos": sorted(int(x["horse_no"]) for x in scr_r if x.get("horse_no") is not None),
                "scratched_hash": r.get("scratched_hash") or compute_scratched_hash(r),
                "needs_review": bool(r.get("needs_review") or rec.get("needs_review")),
                "banker_invalidated": bool(rec.get("banker_invalidated")),
                "review_alert": rec.get("review_alert", ""),
                "legs_replaced": bool(rec.get("legs_replaced")),
                "legs_replacement_note": rec.get("legs_replacement_note", ""),
                "live_odds_available": bool(live_meta.get("available")),
                "sell_status": live_meta.get("sell_status", ""),
                "pool_status": live_meta.get("pool_status", ""),
                "odds_updated_at": live_meta.get("updated_at", ""),
                "locked": bool(pre_r.get("locked")),
                "lock_reason": str(pre_r.get("lock_reason") or ""),
                "early_odds": pre_r.get("early_odds"),
                "last_pre_race_odds": pre_r.get("last_pre_race_odds"),
                "odds_snapshots": pre_r.get("odds_snapshots") or [],
                "win_overround": live_meta.get("win_overround"),
                "win_odds": live_meta.get("win_odds") or {},
                "place_odds": live_meta.get("place_odds") or {},
                "banker": rec.get("banker"),
                "legs": rec.get("legs") or [],
                "banker_legs_str": rec.get("banker_legs_str", ""),
                "quinella_top": (rec.get("quinella_top") or [])[:4],
                "qp_top": (rec.get("qp_top") or [])[:4],
                "runners": [
                    {
                        "horse_no": int(h["horse_no"]),
                        "horse_name": h.get("horse_name", ""),
                        "scratched": bool(h.get("scratched")),
                        "status": h.get("status", "SCRATCHED" if h.get("scratched") else "ACTIVE"),
                        "win_prob": float(h.get("win_prob") or 0.0),
                        "place_prob": float(h.get("place_prob") or 0.0),
                        "blended_win_prob_norm": h.get("blended_win_prob_norm"),
                        "blended_place_prob": h.get("blended_place_prob"),
                        "live_win_odds": h.get("live_win_odds"),
                        "live_place_odds": h.get("live_place_odds"),
                        "live_ev": h.get("live_ev"),
                        "live_kelly_pct": h.get("live_kelly_pct"),
                    }
                    for h in (r.get("runners") or [])
                ],
            }
        )

    # Guard against downgrading live odds to no-odds when scratchings did NOT change
    if existing is not None and int(existing.get("open_races") or 0) > 0 and open_races == 0 and not scratched_changed:
        return {
            "saved": False,
            "reason": "preserved_live_odds_no_downgrade",
            "race_date": m_date,
            "path": str(out_path),
            "scratched_hash": old_hash,
        }

    audit_path = ""
    if existing is not None and scratched_changed:
        audit_path = _save_audit_copy(archive_dir, "latest_odds", existing, eff_ts)

    doc: dict[str, Any] = {
        "schema_version": 1,
        "race_date": m_date,
        "venue": meeting.get("venue", ""),
        "venue_code": m_venue_code,
        "cache_key": cache_key,
        "scratched_hash": scr_hash,
        "snapshot_timestamp": eff_iso,
        "updated_at": eff_hkt_str,
        "open_races": open_races,
        "total_races": len(races_out),
        "locked": False,
        "value_picks": ((analyzed.get("live_odds_summary") or {}).get("value_picks") or [])[:8],
        "races": races_out,
    }
    _atomic_write_json(out_path, doc, compact=False)
    return {
        "saved": True,
        "reason": "updated_scratched_refresh" if scratched_changed else ("created" if existing is None else "updated"),
        "race_date": m_date,
        "path": str(out_path),
        "audit_path": audit_path,
        "open_races": open_races,
        "scratched_hash": scr_hash,
        "cache_key": cache_key,
        "snapshot_timestamp": eff_iso,
    }


def archive_scratched_runners(
    race_date: str,
    venue_code: str,
    analyzed: dict[str, Any],
    archives_dir: Path = ARCHIVES_DIR,
    now_hkt: datetime | None = None,
    snapshot_ts: datetime | str | None = None,
) -> dict[str, Any]:
    """
    Archive `archives/<race_date>/scratched_runners.json` with `scratched_hash`,
    per-race details, and chronological audit `history[]` of incremental scratching updates.
    """
    m_date = str(race_date or "").strip()
    m_venue_code = str(venue_code or "HK").strip().upper() or "HK"
    races = analyzed.get("races") or []
    if not m_date:
        return {"saved": False, "reason": "empty_date", "race_date": m_date}

    now_dt = now_hkt or _now_hkt()
    eff_ts = parse_snapshot_timestamp(snapshot_ts) or now_dt
    eff_iso = eff_ts.isoformat()
    eff_hkt_str = _fmt_hkt(eff_ts)

    archive_dir = _archive_dir_for_date(m_date, archives_dir)
    out_path = archive_dir / "scratched_runners.json"
    existing = _read_json_safe(out_path)
    existing_ts = _extract_doc_timestamp(existing)

    if existing is not None and is_stale_timestamp(eff_ts, existing_ts):
        return {
            "saved": False,
            "reason": "stale_timestamp_rejected",
            "race_date": m_date,
            "path": str(out_path),
            "existing_timestamp": existing.get("snapshot_timestamp") or existing.get("updated_at"),
            "incoming_timestamp": eff_iso,
            "scratched_hash": existing.get("scratched_hash"),
            "total_scratched": int(existing.get("total_scratched") or 0),
        }

    pre_doc = _read_json_safe(archive_dir / "pre_race_snapshot.json")
    if existing is not None and (existing.get("locked") or (pre_doc and pre_doc.get("locked"))):
        return {
            "saved": False,
            "reason": "meeting_locked_settled",
            "race_date": m_date,
            "path": str(out_path),
            "scratched_hash": existing.get("scratched_hash"),
            "total_scratched": int(existing.get("total_scratched") or 0),
        }

    by_race: dict[str, list[int]] = {}
    details_by_race: dict[str, list[dict[str, Any]]] = {}
    needs_review_races: list[int] = []
    legs_replaced_races: list[int] = []

    for r in races:
        rno = int(r["race_no"])
        rno_k = str(rno)
        rec = r.get("recommendations") or {}
        if r.get("needs_review") or rec.get("needs_review"):
            needs_review_races.append(rno)
        if rec.get("legs_replaced"):
            legs_replaced_races.append(rno)

        scr_list: list[dict[str, Any]] = []
        seen_hnos: set[int] = set()
        for runner in r.get("runners") or []:
            if is_runner_scratched(runner) and runner.get("horse_no") is not None:
                hno = int(runner["horse_no"])
                seen_hnos.add(hno)
                scr_list.append(
                    {
                        "horse_no": hno,
                        "horse_name": runner.get("horse_name", ""),
                        "brand_no": runner.get("brand_no", ""),
                        "reason": runner.get("scratched_reason") or "已退出",
                        "detected_at": eff_hkt_str,
                    }
                )
        for hno_raw in r.get("scratched_nos") or []:
            hno = int(hno_raw)
            if hno > 0 and hno not in seen_hnos:
                seen_hnos.add(hno)
                scr_list.append(
                    {
                        "horse_no": hno,
                        "horse_name": "",
                        "brand_no": "",
                        "reason": "已退出",
                        "detected_at": eff_hkt_str,
                    }
                )
        if scr_list:
            scr_list.sort(key=lambda x: x["horse_no"])
            by_race[rno_k] = [x["horse_no"] for x in scr_list]
            details_by_race[rno_k] = scr_list

    scr_hash = compute_scratched_hash({int(k): v for k, v in by_race.items()})
    cache_key = build_cache_key(m_date, m_venue_code, scr_hash)
    total_scratched = sum(len(v) for v in by_race.values())

    prev_hash = (existing or {}).get("scratched_hash")
    prev_by_race = (existing or {}).get("by_race") or {}
    history = list((existing or {}).get("history") or [])

    added_by_race: dict[str, list[int]] = {}
    for rno_k, nos in by_race.items():
        prev_set = set(int(x) for x in (prev_by_race.get(rno_k) or []))
        added = sorted(x for x in nos if x not in prev_set)
        if added:
            added_by_race[rno_k] = added

    changed = existing is None or prev_hash != scr_hash
    if changed:
        history.append(
            {
                "timestamp": eff_iso,
                "updated_at": eff_hkt_str,
                "prev_scratched_hash": prev_hash,
                "scratched_hash": scr_hash,
                "total_scratched": total_scratched,
                "added_by_race": added_by_race,
                "by_race": copy.deepcopy(by_race),
                "needs_review_races": sorted(set(needs_review_races)),
                "legs_replaced_races": sorted(set(legs_replaced_races)),
            }
        )

    doc: dict[str, Any] = {
        "schema_version": 1,
        "race_date": m_date,
        "venue_code": m_venue_code,
        "cache_key": cache_key,
        "scratched_hash": scr_hash,
        "snapshot_timestamp": eff_iso,
        "updated_at": eff_hkt_str,
        "locked": False,
        "total_scratched": total_scratched,
        "by_race": by_race,
        "details_by_race": details_by_race,
        "needs_review_races": sorted(set(needs_review_races)),
        "legs_replaced_races": sorted(set(legs_replaced_races)),
        "history": history,
    }
    _atomic_write_json(out_path, doc, compact=False)
    return {
        "saved": True,
        "changed": changed,
        "reason": "created" if existing is None else ("scratched_changed" if changed else "unchanged"),
        "race_date": m_date,
        "path": str(out_path),
        "scratched_hash": scr_hash,
        "total_scratched": total_scratched,
        "added_by_race": added_by_race,
    }


def archive_race_results(
    race_date: str,
    recent_results: list[dict[str, Any]],
    venue: str = "",
    venue_code: str = "",
    archives_dir: Path = ARCHIVES_DIR,
    now_hkt: datetime | None = None,
    snapshot_ts: datetime | str | None = None,
) -> dict[str, Any]:
    """
    Archive official HKJC race results for `race_date` into `archives/<race_date>/race_results.json`.
    Protects against stale-timestamp or empty-result overwrites and locks settled pre-race races.
    """
    m_date = str(race_date or "").strip()
    if not m_date:
        return {"saved": False, "reason": "empty_date", "race_date": m_date, "settled_races_count": 0}

    now_dt = now_hkt or _now_hkt()
    eff_ts = parse_snapshot_timestamp(snapshot_ts) or now_dt
    eff_iso = eff_ts.isoformat()
    eff_hkt_str = _fmt_hkt(eff_ts)

    archive_dir = _archive_dir_for_date(m_date, archives_dir)
    out_path = archive_dir / "race_results.json"
    existing = _read_json_safe(out_path)
    existing_ts = _extract_doc_timestamp(existing)

    if existing is not None and is_stale_timestamp(eff_ts, existing_ts):
        return {
            "saved": False,
            "reason": "stale_timestamp_rejected",
            "race_date": m_date,
            "path": str(out_path),
            "settled_races_count": int(existing.get("races_settled_count") or 0),
        }

    incoming_rows = [row for row in (recent_results or []) if str(row.get("date") or "").strip() == m_date]
    existing_rows = list((existing or {}).get("results") or [])

    if not incoming_rows:
        if existing is not None:
            return {
                "saved": False,
                "reason": "no_new_results_preserved_existing",
                "race_date": m_date,
                "path": str(out_path),
                "settled_races_count": int(existing.get("races_settled_count") or 0),
            }
        return {
            "saved": False,
            "reason": "no_results_for_date",
            "race_date": m_date,
            "path": str(out_path),
            "settled_races_count": 0,
        }

    # Replace per-race rows cleanly when incoming official results have a full race (>=4 runners)
    # so previously archived cross-date/fallback contaminants are purged instead of accumulated.
    incoming_by_rno: dict[int, list[dict[str, Any]]] = {}
    for row in incoming_rows:
        rn = int(row.get("race_no") or 0)
        if rn > 0:
            incoming_by_rno.setdefault(rn, []).append(row)
    replaced_rnos = {rn for rn, rlist in incoming_by_rno.items() if len(rlist) >= 4}

    merged_map: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in existing_rows:
        rn = int(row.get("race_no") or 0)
        if rn in replaced_rnos:
            continue
        key = (
            rn,
            int(row["horse_no"]) if row.get("horse_no") is not None else -1,
            str(row.get("brand_no") or "").strip().upper(),
            str(row.get("horse_name") or "").strip(),
        )
        merged_map[key] = row
    for row in incoming_rows:
        key = (
            int(row.get("race_no") or 0),
            int(row["horse_no"]) if row.get("horse_no") is not None else -1,
            str(row.get("brand_no") or "").strip().upper(),
            str(row.get("horse_name") or "").strip(),
        )
        merged_map[key] = row

    merged_rows = sorted(
        merged_map.values(),
        key=lambda x: (int(x.get("race_no") or 0), int(x.get("place") or 99), int(x.get("horse_no") or 99)),
    )
    races_settled_nos = sorted({int(r["race_no"]) for r in merged_rows if r.get("race_no") is not None})
    inferred_venue = (
        venue
        or next((str(r.get("venue") or "") for r in merged_rows if r.get("venue")), "")
        or str((existing or {}).get("venue") or "")
    )
    inferred_vc = (
        venue_code
        or next((str(r.get("venue_code") or "") for r in merged_rows if r.get("venue_code")), "")
        or str((existing or {}).get("venue_code") or "")
    )

    doc: dict[str, Any] = {
        "schema_version": 1,
        "race_date": m_date,
        "venue": inferred_venue,
        "venue_code": inferred_vc,
        "snapshot_timestamp": eff_iso,
        "updated_at": eff_hkt_str,
        "races_settled_count": len(races_settled_nos),
        "races_settled_nos": races_settled_nos,
        "rows_count": len(merged_rows),
        "results": merged_rows,
    }
    results_unchanged = bool(
        existing
        and existing.get("results") == merged_rows
        and existing.get("venue") == inferred_venue
        and existing.get("venue_code") == inferred_vc
    )
    if not results_unchanged:
        _atomic_write_json(out_path, doc, compact=False)

    # Lock settled races inside archived pre_race_snapshot.json & cascade lock to
    # latest_odds_snapshot.json / scratched_runners.json even when pre_race_snapshot.json is absent.
    settled_set = set(races_settled_nos)
    pre_path = archive_dir / "pre_race_snapshot.json"
    pre_doc = _read_json_safe(pre_path)
    meeting_all_settled = False

    if pre_doc and settled_set:
        changed_lock = False
        rnos_all = set()
        for r in pre_doc.get("races") or []:
            if r.get("race_no") is not None:
                rn = int(r["race_no"])
                rnos_all.add(rn)
                if rn in settled_set and not r.get("locked"):
                    r["locked"] = True
                    changed_lock = True
        if rnos_all and rnos_all.issubset(settled_set):
            meeting_all_settled = True
            if not pre_doc.get("locked"):
                pre_doc["locked"] = True
                changed_lock = True
        if changed_lock:
            _atomic_write_json(pre_path, pre_doc, compact=False)
    elif settled_set:
        # Fallback: infer expected race numbers from latest_odds_snapshot.json when pre_race_snapshot.json does not exist
        odds_doc = _read_json_safe(archive_dir / "latest_odds_snapshot.json")
        if isinstance(odds_doc, dict):
            odds_rnos = {
                int(r["race_no"])
                for r in (odds_doc.get("races") or [])
                if isinstance(r, dict) and r.get("race_no") is not None
            }
            total_races = int(odds_doc.get("total_races") or len(odds_rnos) or 0)
            if odds_rnos and odds_rnos.issubset(settled_set):
                meeting_all_settled = True
            elif total_races > 0 and len(settled_set) >= total_races:
                meeting_all_settled = True

    if meeting_all_settled:
        for aux_name in ("latest_odds_snapshot.json", "scratched_runners.json"):
            aux_p = archive_dir / aux_name
            aux_doc = _read_json_safe(aux_p)
            if aux_doc and not aux_doc.get("locked"):
                aux_doc["locked"] = True
                _atomic_write_json(aux_p, aux_doc, compact=False)

    return {
        "saved": True,
        "reason": "created" if existing is None else "updated",
        "race_date": m_date,
        "path": str(out_path),
        "settled_races_count": len(races_settled_nos),
        "races_settled_nos": races_settled_nos,
        "rows_count": len(merged_rows),
    }


def sync_race_day_archive(
    analyzed: dict[str, Any],
    odds_payload: dict[str, Any] | None = None,
    recent_results: list[dict[str, Any]] | None = None,
    archives_dir: Path = ARCHIVES_DIR,
    snapshots_dir: Path = SNAPSHOTS_DIR,
    now_hkt: datetime | None = None,
    snapshot_ts: datetime | str | None = None,
    allow_settled_init: bool = False,
) -> dict[str, Any]:
    """
    Unified race-day archival entrypoint:
    1. Compares incoming `scratched_hash` & timestamp against existing archive.
    2. Applies any new scratchings from `odds_payload` / `analyzed` (filtering active runners,
       re-normalizing probabilities & banker/legs).
    3. Saves `pre_race_snapshot.json`, `latest_odds_snapshot.json`, `scratched_runners.json`,
       and `race_results.json` under `archives/<race_date>/` with audit backup and 4-layer guards.
    """
    meeting = analyzed.get("meeting") or {}
    m_date = str(meeting.get("date") or "").strip()
    m_venue = str(meeting.get("venue") or "").strip()
    m_venue_code = str(meeting.get("venue_code") or "HK").strip().upper() or "HK"
    if not m_date:
        return {
            "ok": False,
            "reason": "empty_meeting_date",
            "race_date": "",
            "archived_races_count": 0,
            "scratched_count": 0,
            "settled_races_count": 0,
        }

    now_dt = now_hkt or _now_hkt()
    eff_ts = parse_snapshot_timestamp(snapshot_ts) or now_dt

    # If live odds payload carries scratchings not yet applied on `analyzed`, overlay them first
    if odds_payload and odds_payload.get("by_race"):
        incoming_odds_hash = odds_payload.get("scratched_hash") or compute_scratched_hash(odds_payload)
        cur_hash = analyzed.get("scratched_hash") or compute_scratched_hash(analyzed)
        if not (analyzed.get("live_odds_summary") or {}).get("available") or incoming_odds_hash != cur_hash:
            analyzed = enrich_meeting_with_live_odds(analyzed, odds_payload)

    pre_res = archive_pre_race_snapshot(
        analyzed,
        recent_results=recent_results,
        archives_dir=archives_dir,
        snapshots_dir=snapshots_dir,
        now_hkt=now_dt,
        snapshot_ts=eff_ts,
        allow_settled_init=allow_settled_init,
    )
    odds_res = archive_latest_odds_snapshot(
        analyzed,
        odds_payload=odds_payload,
        archives_dir=archives_dir,
        now_hkt=now_dt,
        snapshot_ts=eff_ts,
    )
    scr_res = archive_scratched_runners(
        m_date,
        m_venue_code,
        analyzed,
        archives_dir=archives_dir,
        now_hkt=now_dt,
        snapshot_ts=eff_ts,
    )
    res_archive = archive_race_results(
        m_date,
        recent_results or [],
        venue=m_venue,
        venue_code=m_venue_code,
        archives_dir=archives_dir,
        now_hkt=now_dt,
        snapshot_ts=eff_ts,
    )

    archive_dir = _archive_dir_for_date(m_date, archives_dir)
    pre_doc = _read_json_safe(archive_dir / "pre_race_snapshot.json")
    scr_doc = _read_json_safe(archive_dir / "scratched_runners.json")
    res_doc = _read_json_safe(archive_dir / "race_results.json")

    archived_races_count = len((pre_doc or {}).get("races") or []) or len(analyzed.get("races") or [])
    scratched_count = int((scr_doc or {}).get("total_scratched") or 0)
    settled_races_count = int((res_doc or {}).get("races_settled_count") or 0)

    return {
        "ok": True,
        "race_date": m_date,
        "venue": m_venue,
        "venue_code": m_venue_code,
        "archive_dir": str(archive_dir),
        "archived_races_count": archived_races_count,
        "scratched_count": scratched_count,
        "settled_races_count": settled_races_count,
        "scratched_hash": (scr_doc or {}).get("scratched_hash") or compute_scratched_hash(analyzed),
        "scratched_changed": bool(scr_res.get("changed")),
        "pre_race_result": pre_res,
        "latest_odds_result": odds_res,
        "scratched_result": scr_res,
        "results_archive_result": res_archive,
    }


def _write_github_outputs(summary: dict[str, Any]) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT", "").strip()
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"race_date={summary.get('race_date', '')}\n")
            f.write(f"archived_races_count={summary.get('archived_races_count', 0)}\n")
            f.write(f"scratched_count={summary.get('scratched_count', 0)}\n")
            f.write(f"settled_races_count={summary.get('settled_races_count', 0)}\n")
            f.write(f"scratched_hash={summary.get('scratched_hash', '')}\n")
    gh_sum = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if gh_sum:
        lines = [
            f"### 🏇 HKJC 賽日歸檔與復盤摘要（{summary.get('race_date') or '-'}）",
            "",
            "| 項目 | 數值 |",
            "|---|---|",
            f"| 賽日 / 場地 | `{summary.get('race_date') or '-'}` {summary.get('venue', '')} |",
            f"| 當日已歸檔場次 | **{summary.get('archived_races_count', 0)}** 場 |",
            f"| 退出馬數目 | **{summary.get('scratched_count', 0)}** 匹（`scratched_hash={summary.get('scratched_hash', '-')}`） |",
            f"| 已結算賽次數量 | **{summary.get('settled_races_count', 0)}** 場 |",
            "",
        ]
        with open(gh_sum, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC Race-Day Snapshot, Scratchings & Results Auto-Archiver")
    parser.add_argument("--date", default="", help="Target race date (YYYY-MM-DD) for results/review archive")
    parser.add_argument("--refresh", action="store_true", help="Fetch fresh HKJC racecard, live odds, weather & results")
    parser.add_argument("--refresh-results", action="store_true", help="Fetch latest official HKJC results")
    parser.add_argument("--max-meetings", type=int, default=16, help="Recent meetings to fetch (default 16)")
    parser.add_argument("--update-dist", default="", help="Optional dist/racing directory to update review JSON")
    parser.add_argument("--telegram-dry-run", action="store_true", help="Print Telegram review dry-run summary")
    args = parser.parse_args()

    if args.refresh:
        print(f"正在刷新馬會排位表與近 {args.max_meetings} 個賽日官方賽果...")
        refresh_racing_data(max_meetings=args.max_meetings)
    elif args.refresh_results:
        print(f"正在刷新馬會近 {args.max_meetings} 個賽日官方賽果...")
        fresh_res = fetch_recent_results(max_meetings=args.max_meetings)
        if fresh_res:
            _atomic_write_json(DATA_DIR / "recent_results.json", fresh_res, compact=False)

    racecard = load_racecard()
    results = load_recent_results()
    meeting = racecard.get("meeting") or {}
    m_date = str(meeting.get("date") or "").strip()
    m_venue = str(meeting.get("venue_code") or "").strip()
    race_nos = [int(r["race_no"]) for r in racecard.get("races", [])]

    wt_payload = load_weather_track_cache()
    if args.refresh and m_date and (not wt_payload or wt_payload.get("meeting_date") != m_date):
        try:
            wt_payload = fetch_meeting_weather_and_track(meeting, racecard.get("races", []))
            save_weather_track_cache(wt_payload)
        except Exception as exc:
            print(f"天氣／賽道資料抓取略過：{exc}")
    if not wt_payload or wt_payload.get("meeting_date") != m_date:
        races_list = racecard.get("races", [])
        turf_trks = [r.get("track") for r in races_list if r.get("surface") != "全天候跑道" and r.get("track")]
        dom_trk = turf_trks[0] if turf_trks else ("AWT" if any(r.get("surface") == "全天候跑道" for r in races_list) else "A")
        wt_payload = compile_weather_track_summary(
            venue_code=m_venue or "ST",
            meeting_date=m_date,
            dominant_track=dom_trk,
            has_awt_races=any(r.get("surface") == "全天候跑道" for r in races_list),
            racecard_turf_going=next((r.get("going") for r in races_list if r.get("surface") != "全天候跑道" and r.get("going")), ""),
            racecard_awt_going=next((r.get("going") for r in races_list if r.get("surface") == "全天候跑道" and r.get("going")), ""),
        )

    live_odds_payload: dict[str, Any] | None = None
    if args.refresh and m_date and m_venue and race_nos:
        try:
            cli = HKJCRacingOddsClient(request_delay_sec=0.35)
            live_odds_payload = cli.fetch_meeting_odds(m_date, m_venue, race_nos)
            save_live_odds_cache(live_odds_payload)
        except Exception as exc:
            print(f"馬會實盤賠率抓取略過：{exc}")
    else:
        cached_odds = load_live_odds_cache()
        if cached_odds and cached_odds.get("date") == m_date:
            live_odds_payload = cached_odds

    summary: dict[str, Any] = {
        "race_date": args.date.strip() or m_date,
        "venue": meeting.get("venue", ""),
        "archived_races_count": 0,
        "scratched_count": 0,
        "settled_races_count": 0,
        "scratched_hash": compute_scratched_hash({}),
    }

    if racecard.get("races") and m_date:
        analyzed = analyze_full_meeting(racecard, results, weather_track=wt_payload)
        analyzed = enrich_meeting_with_live_odds(analyzed, live_odds_payload)
        sync_res = sync_race_day_archive(analyzed, odds_payload=live_odds_payload, recent_results=results)
        if not args.date.strip() or args.date.strip() == m_date:
            summary.update(sync_res)

    target_date = args.date.strip() or m_date
    if target_date and target_date != m_date:
        res_only = archive_race_results(target_date, results)
        arch_dir = _archive_dir_for_date(target_date)
        pre_doc = _read_json_safe(arch_dir / "pre_race_snapshot.json")
        scr_doc = _read_json_safe(arch_dir / "scratched_runners.json")
        summary["race_date"] = target_date
        summary["venue"] = ((pre_doc or {}).get("meeting") or {}).get("venue", "")
        summary["archived_races_count"] = len((pre_doc or {}).get("races") or [])
        summary["scratched_count"] = int((scr_doc or {}).get("total_scratched") or 0)
        summary["scratched_hash"] = (scr_doc or {}).get("scratched_hash") or compute_scratched_hash({})
        summary["settled_races_count"] = int(res_only.get("settled_races_count") or 0)

    # Run post-race settlement & optionally update static site review JSON
    from post_race_review import review_for_date

    rev_summary = review_for_date(
        race_date=target_date or None,
        recent_results=results,
        dist_dir=Path(args.update_dist) if args.update_dist.strip() else None,
    )
    if not summary.get("race_date") and rev_summary.get("race_date"):
        summary["race_date"] = str(rev_summary["race_date"])
    daily_rev = rev_summary.get("daily_review") or {}
    if not summary.get("venue") and daily_rev.get("venue"):
        summary["venue"] = str(daily_rev["venue"])
    if rev_summary.get("settled_races_count", 0) > summary["settled_races_count"]:
        summary["settled_races_count"] = int(rev_summary["settled_races_count"])

    print(
        f"=== HKJC 賽日歸檔完成（{summary['race_date'] or '-'}）===\n"
        f"  - 當日已歸檔場次：{summary['archived_races_count']} 場\n"
        f"  - 退出馬數目：{summary['scratched_count']} 匹（scratched_hash={summary['scratched_hash']}）\n"
        f"  - 已結算賽次數量：{summary['settled_races_count']} 場"
    )
    _write_github_outputs(summary)

    if args.telegram_dry_run:
        from telegram_notifier import build_post_race_review_messages

        msgs = build_post_race_review_messages(
            review_date=target_date or None,
            review_data=rev_summary.get("review"),
        )
        if msgs:
            for idx, m_txt in enumerate(msgs, 1):
                print(f"--- TELEGRAM REVIEW DRY-RUN MSG {idx} ---")
                print(m_txt)
        else:
            print(f"賽日 {target_date or '-'} 暫未有已結算賽果可供推送 Telegram 檢討摘要。")


if __name__ == "__main__":
    main()
