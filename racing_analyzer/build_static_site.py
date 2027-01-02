"""Build static mobile HKJC Racing Dashboard into dist directory (e.g. football_analyzer/dist/racing)."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from backtester import run_walkforward_backtest
from data_fetcher import (
    DATA_DIR,
    HKT,
    STATIC_DIR,
    apply_going_update_to_racecard,
    evaluate_pre_race_window,
    fetch_live_track_going,
    fetch_recent_results,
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
from models import analyze_full_meeting
from post_race_review import (
    DEFAULT_LATE_GATE_GRACE_MINUTES,
    SNAPSHOTS_DIR,
    _atomic_write_json,
    _find_existing_snapshot_path,
    attach_review_insights_to_meeting,
    build_and_save_post_race_review,
    save_prediction_snapshot,
)
from race_day_archive import sync_race_day_archive
from weather_track import (
    apply_live_going_to_weather_track,
    compile_weather_track_summary,
    fetch_meeting_weather_and_track,
    is_placeholder_going,
    load_weather_track_cache,
    normalize_going_label,
    save_weather_track_cache,
)


def _parse_iso_date(date_str: Any) -> date | None:
    s = str(date_str or "").strip()[:10]
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _load_locked_races_from_snapshot(
    m_date: str,
    m_venue: str,
    snapshots_dir: Path = SNAPSHOTS_DIR,
) -> tuple[set[int], dict[int, str]]:
    """Return `(locked_race_nos, locked_going_by_race)` from the persisted snapshot for `m_date`."""
    if not m_date:
        return set(), {}
    snap_path = _find_existing_snapshot_path(m_date, m_venue, snapshots_dir)
    if not snap_path or not snap_path.exists():
        return set(), {}
    try:
        snap_doc = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception:
        return set(), {}
    locked_rnos: set[int] = set()
    locked_going: dict[int, str] = {}
    for sr in snap_doc.get("races") or []:
        if not isinstance(sr, dict) or sr.get("race_no") is None:
            continue
        if sr.get("locked"):
            rno = int(sr["race_no"])
            locked_rnos.add(rno)
            g = str(sr.get("going") or "").strip()
            if g:
                locked_going[rno] = g
    return locked_rnos, locked_going


def _hydrate_snapshot_state_onto_meeting(
    analyzed: dict[str, Any],
    snapshots_dir: Path = SNAPSHOTS_DIR,
) -> dict[str, Any] | None:
    """
    Attach persisted per-race `early_odds`, `last_pre_race_odds`, `odds_snapshots`,
    `locked`, `lock_reason`, `sell_status`, and `pool_status` onto `analyzed["races"]`
    so static site exports never lose early odds or dynamic lock metadata.
    """
    meeting = analyzed.get("meeting") or {}
    m_date = str(meeting.get("date") or "").strip()
    m_venue = str(meeting.get("venue_code") or "HK").strip().upper() or "HK"
    if not m_date:
        return None
    snap_path = _find_existing_snapshot_path(m_date, m_venue, snapshots_dir)
    if not snap_path or not snap_path.exists():
        return None
    try:
        snap_doc = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    by_rno = {
        int(r["race_no"]): r
        for r in (snap_doc.get("races") or [])
        if isinstance(r, dict) and r.get("race_no") is not None
    }
    for race in analyzed.get("races") or []:
        rno = race.get("race_no")
        if rno is None:
            continue
        sr = by_rno.get(int(rno))
        if not sr:
            continue
        race["locked"] = bool(sr.get("locked"))
        race["lock_reason"] = str(sr.get("lock_reason") or "")
        race["early_odds"] = sr.get("early_odds")
        race["last_pre_race_odds"] = sr.get("last_pre_race_odds")
        race["odds_snapshots"] = list(sr.get("odds_snapshots") or [])
        if isinstance(sr.get("going_history"), list):
            race["going_history"] = list(sr["going_history"])
        # Preserve locked race's recorded going so mid-meeting going changes never retroactively mutate it
        if sr.get("locked") and sr.get("going"):
            race["going"] = str(sr["going"])
            tp = race.get("track_profile")
            if isinstance(tp, dict):
                tp["going_label"] = str(sr["going"])
                if sr.get("going_source"):
                    tp["going_source"] = str(sr["going_source"])
        live_meta = race.setdefault("live_odds_meta", {})
        if sr.get("sell_status") and not live_meta.get("sell_status"):
            live_meta["sell_status"] = sr["sell_status"]
        if sr.get("pool_status") and not live_meta.get("pool_status"):
            live_meta["pool_status"] = sr["pool_status"]
        live_meta["locked"] = bool(sr.get("locked"))
        live_meta["lock_reason"] = str(sr.get("lock_reason") or "")
        live_meta["odds_snapshots_count"] = len(race["odds_snapshots"])
    # Sync locked races' preserved going into best_bets cards too
    locked_going_map = {
        int(sr["race_no"]): str(sr["going"])
        for sr in (snap_doc.get("races") or [])
        if isinstance(sr, dict) and sr.get("race_no") is not None and sr.get("locked") and sr.get("going")
    }
    for b in analyzed.get("best_bets") or []:
        if isinstance(b, dict) and b.get("race_no") is not None and int(b["race_no"]) in locked_going_map:
            b["going"] = locked_going_map[int(b["race_no"])]
    analyzed["snapshot_locked"] = bool(snap_doc.get("locked"))
    return snap_doc


def _fetch_live_odds_no_downgrade(
    m_date: str,
    m_venue: str,
    race_nos: list[int],
    request_delay_sec: float = 0.35,
    odds_client: HKJCRacingOddsClient | None = None,
) -> dict[str, Any] | None:
    """
    Fetch fresh HKJC live WIN/PLA odds for `race_nos`, preserving cached live odds for the
    same meeting date if the upstream fetch fails or returns 0 open races (no downgrade).
    """
    cached_odds = load_live_odds_cache()
    cached_same_day = (
        cached_odds
        if isinstance(cached_odds, dict) and str(cached_odds.get("date") or "") == m_date
        else None
    )
    if not (m_date and m_venue and race_nos):
        return cached_same_day

    try:
        print(f"正在連線馬會 GraphQL 檢查 {m_date} {m_venue} 實盤獨贏／位置賠率...")
        cli = odds_client or HKJCRacingOddsClient(request_delay_sec=request_delay_sec)
        fetched = cli.fetch_meeting_odds(m_date, m_venue, race_nos)
        if fetched.get("ok") and int(fetched.get("open_races") or 0) > 0:
            # Merge into cached same-day payload if only a subset of races was queried
            if cached_same_day and isinstance(cached_same_day.get("by_race"), dict) and len(race_nos) < int(
                cached_same_day.get("total_races_queried") or 0
            ):
                merged_by_race = dict(cached_same_day["by_race"])
                for rno, r_info in (fetched.get("by_race") or {}).items():
                    merged_by_race[rno] = r_info
                fetched["by_race"] = merged_by_race
                fetched["open_races"] = sum(
                    1 for v in merged_by_race.values() if isinstance(v, dict) and v.get("available")
                )
            save_live_odds_cache(fetched)
            print(
                f"馬會賽馬實盤賠率同步完成：已開售 {fetched.get('open_races', 0)}/"
                f"{fetched.get('total_races_queried', 0)} 場"
            )
            return fetched

        # Even if open_races == 0, keep explicit closed/STOP_SELL pool statuses so dynamic lock can trigger!
        has_closed_status = any(
            str((v or {}).get("sell_status") or "").upper() in ("STOP_SELL", "STOPSELL", "CLOSED", "FINAL", "SETTLED")
            or str((v or {}).get("pool_status") or "").upper() in ("STOP_SELL", "STOPSELL", "CLOSED", "FINAL", "SETTLED")
            for v in (fetched.get("by_race") or {}).values()
            if isinstance(v, dict)
        )
        if has_closed_status:
            print("偵測到馬會彩池已封盤／截飛狀態，交由動態鎖定規則處理。")
            return fetched

        if cached_same_day and int(cached_same_day.get("open_races") or 0) > 0:
            print(
                f"本次未取得新開售實盤賠率（open_races=0），保留同日緩存實盤賠率"
                f"（{cached_same_day.get('open_races', 0)} 場）避免降級。"
            )
            return cached_same_day
        return fetched
    except Exception as exc:
        print(f"馬會實盤賠率抓取略過（不影響排位分析）：{exc}")
        if cached_same_day and int(cached_same_day.get("open_races") or 0) > 0:
            print("改用同日已緩存實盤賠率以避免降級。")
            return cached_same_day
        return None


def export_racing_site(
    output_dir: Path,
    refresh: bool = False,
    max_meetings: int = 16,
    skip_archive: bool = False,
    odds_only: bool = False,
    reuse_racecard: bool = False,
    snapshots_only: bool = False,
    late_gate_grace_minutes: int = DEFAULT_LATE_GATE_GRACE_MINUTES,
    now_hkt: datetime | None = None,
    odds_client: HKJCRacingOddsClient | None = None,
    snapshots_dir: Path = SNAPSHOTS_DIR,
    going_fetcher: Any = None,
    racecard_path: Path | None = None,
) -> dict[str, Any]:
    refreshed_races_count: int | None = None
    if refresh and not odds_only:
        if reuse_racecard and (DATA_DIR / "racecard.json").exists():
            print(f"沿用已同步之 racecard.json，僅補充近 {max_meetings} 次賽馬日官方賽果...")
            fresh_res = fetch_recent_results(max_meetings=max_meetings)
            if fresh_res:
                _atomic_write_json(DATA_DIR / "recent_results.json", fresh_res, compact=False)
        else:
            print(f"正在抓取香港賽馬會最新排位表與近 {max_meetings} 次賽馬日官方賽果...")
            summary = refresh_racing_data(max_meetings=max_meetings)
            refreshed_races_count = int(summary.get("races_count") or 0)
            print(
                f"賽馬數據同步完成：場數 {refreshed_races_count}，"
                f"參賽馬 {summary.get('runners_count', 0)} 匹，"
                f"歷史賽果 {summary.get('history_starts', 0)} 匹次。"
            )
    elif odds_only:
        if not (DATA_DIR / "racecard.json").exists():
            print("odds-only 模式未見 racecard.json，自動刷新排位表與近期賽果...")
            summary = refresh_racing_data(max_meetings=max_meetings)
            refreshed_races_count = int(summary.get("races_count") or 0)
        elif not (DATA_DIR / "recent_results.json").exists():
            print("odds-only 模式未見 recent_results.json，補充抓取近期官方賽果...")
            fresh_res = fetch_recent_results(max_meetings=max_meetings)
            if fresh_res:
                _atomic_write_json(DATA_DIR / "recent_results.json", fresh_res, compact=False)

    racecard = load_racecard()
    results = load_recent_results()

    now_dt = now_hkt.astimezone(HKT) if now_hkt is not None else datetime.now(HKT)
    today_hkt = now_dt.date()
    meeting = racecard.get("meeting") or {}
    m_date = str(meeting.get("date") or "").strip()[:10]
    m_dt = _parse_iso_date(m_date)
    stale_racecard_skipped = False
    skipped_stale_date = ""
    if refreshed_races_count == 0 and (
        not racecard.get("races") or (m_dt is not None and m_dt < today_hkt)
    ):
        stale_racecard_skipped = True
        skipped_stale_date = m_date
        if m_dt is not None and m_dt < today_hkt:
            print(
                f"⚠️ 馬會最新排位表抓取為 0 場，且現有 racecard.json 為過期賽日"
                f"（{m_date} < 今日 {today_hkt.isoformat()} HKT），"
                "略過過期排位建置、天氣掛牌、實盤抓飛與歸檔，僅更新賽後檢討與回測。"
            )
        else:
            print("ℹ️ 馬會最新排位表目前為 0 場，略過排位建置與歸檔，僅更新賽後檢討與回測。")
        racecard = {
            "ok": False,
            "stale_racecard_skipped": True,
            "skipped_stale_date": skipped_stale_date,
            "meeting": {
                "date": "",
                "weekday": "",
                "venue": "",
                "venue_code": "",
                "total_races": 0,
                "status": "no_upcoming_meeting",
                "updated_at": now_dt.strftime("%Y-%m-%d %H:%M HKT"),
            },
            "races": [],
        }

    meeting = racecard.get("meeting") or {}
    m_date = meeting.get("date") or ""
    m_venue = meeting.get("venue_code") or ""
    race_nos = [int(r["race_no"]) for r in racecard.get("races", [])]

    # Sync latest HKJC official track going for unlocked races (preserving locked races' going!)
    locked_rnos, locked_going_map = _load_locked_races_from_snapshot(m_date, m_venue, snapshots_dir=snapshots_dir)
    unlocked_rnos = [rno for rno in race_nos if rno not in locked_rnos]
    live_going_info: dict[str, Any] = {}
    if (refresh or odds_only) and m_date and m_venue and unlocked_rnos:
        surf_by_rno = {int(r["race_no"]): str(r.get("surface") or "草地") for r in racecard.get("races", []) if r.get("race_no")}
        try:
            g_fn = going_fetcher or fetch_live_track_going
            live_going_info = g_fn(
                m_date,
                venue_code=m_venue,
                race_nos=unlocked_rnos,
                surface_by_race=surf_by_rno,
            ) or {}
        except Exception as exc:
            print(f"即時場地掛牌同步略過：{exc}")

    going_apply = apply_going_update_to_racecard(
        racecard,
        going_info=live_going_info,
        locked_race_nos=locked_rnos,
        locked_going_by_race=locked_going_map,
    )
    if going_apply.get("changed"):
        changed_desc = ", ".join(
            f"R{c['race_no']}:{c['old_going'] or '待掛牌'}→{c['new_going']}"
            for c in going_apply["changed_races"][:6]
        )
        print(f"偵測到馬會場地掛牌更新（僅更新未鎖定場次）：{changed_desc}")
        rc_write_path = racecard_path or (DATA_DIR / "racecard.json")
        if rc_write_path.parent.exists() and (racecard_path is not None or (DATA_DIR / "racecard.json").exists()):
            try:
                _atomic_write_json(rc_write_path, racecard, compact=False)
            except Exception as exc:
                print(f"寫回 racecard.json 場地掛牌略過：{exc}")

    weather_track_payload = load_weather_track_cache() if (m_date and race_nos) else None
    wt_has_placeholder = bool(
        weather_track_payload
        and is_placeholder_going(((weather_track_payload.get("track") or {}).get("turf_going")))
    )
    if (refresh or odds_only) and m_date and race_nos and (
        not weather_track_payload
        or weather_track_payload.get("meeting_date") != m_date
        or (refresh and wt_has_placeholder)
    ):
        try:
            print(f"正在抓取天文台／Open-Meteo 馬場天氣與馬會賽道狀況 ({m_date} {m_venue})...")
            weather_track_payload = fetch_meeting_weather_and_track(meeting, racecard.get("races", []))
            save_weather_track_cache(weather_track_payload)
        except Exception as exc:
            print(f"天氣／賽道資料抓取略過（使用賽道規格庫）：{exc}")

    # Guarantee structured track specs even in offline/cached builds (only when there is an active meeting)
    if m_date and race_nos and (not weather_track_payload or weather_track_payload.get("meeting_date") != m_date):
        races_list = racecard.get("races", [])
        turf_trks = [r.get("track") for r in races_list if r.get("surface") != "全天候跑道" and r.get("track")]
        dom_trk = turf_trks[0] if turf_trks else ("AWT" if any(r.get("surface") == "全天候跑道" for r in races_list) else "A")
        weather_track_payload = compile_weather_track_summary(
            venue_code=m_venue or "ST",
            meeting_date=m_date,
            dominant_track=dom_trk,
            has_awt_races=any(r.get("surface") == "全天候跑道" for r in races_list),
            racecard_turf_going=next(
                (
                    normalize_going_label(r.get("going"), surface="草地")
                    for r in races_list
                    if r.get("surface") != "全天候跑道" and not is_placeholder_going(r.get("going"))
                ),
                "",
            ),
            racecard_awt_going=next(
                (
                    normalize_going_label(r.get("going"), surface="全天候跑道")
                    for r in races_list
                    if r.get("surface") == "全天候跑道" and not is_placeholder_going(r.get("going"))
                ),
                "",
            ),
        )

    # Always overlay latest live going onto weather_track_payload so cached '待掛牌' or stale going updates immediately
    live_turf_g = going_apply.get("turf_going") or live_going_info.get("turf_going") or ""
    live_awt_g = going_apply.get("awt_going") or live_going_info.get("awt_going") or ""
    if weather_track_payload and (
        live_turf_g
        or live_awt_g
        or live_going_info.get("penetrometer") is not None
        or live_going_info.get("clegg_hammer") is not None
    ):
        weather_track_payload, wt_changed = apply_live_going_to_weather_track(
            weather_track_payload,
            turf_going=live_turf_g,
            awt_going=live_awt_g,
            penetrometer=live_going_info.get("penetrometer"),
            clegg_hammer=live_going_info.get("clegg_hammer"),
            going_source=live_going_info.get("source") or going_apply.get("source") or "馬會掛牌",
        )
        if wt_changed and (refresh or odds_only):
            try:
                save_weather_track_cache(weather_track_payload)
            except Exception:
                pass

    analyzed = analyze_full_meeting(racecard, results, weather_track=weather_track_payload)
    if stale_racecard_skipped:
        analyzed["stale_racecard_skipped"] = True
        analyzed["skipped_stale_date"] = skipped_stale_date

    # Fetch or load live HKJC WIN/PLA odds (non-blocking & no-downgrade if pools haven't opened yet)
    live_odds_payload: dict[str, Any] | None = None

    if (refresh or odds_only) and m_date and m_venue and race_nos:
        live_odds_payload = _fetch_live_odds_no_downgrade(
            m_date=m_date,
            m_venue=m_venue,
            race_nos=race_nos,
            request_delay_sec=0.35,
            odds_client=odds_client,
        )
    elif m_date and race_nos:
        cached_odds = load_live_odds_cache()
        if cached_odds and cached_odds.get("date") == m_date:
            rc_scr_hash = analyzed.get("scratched_hash")
            odds_scr_hash = cached_odds.get("scratched_hash")
            if rc_scr_hash and odds_scr_hash and rc_scr_hash != odds_scr_hash:
                print(
                    f"偵測到退出馬指紋變更（排位 {rc_scr_hash} vs 緩存賠率 {odds_scr_hash}），"
                    "合併最新退出馬並重新歸一化機率與推薦..."
                )
            live_odds_payload = cached_odds

    analyzed = enrich_meeting_with_live_odds(analyzed, live_odds_payload)
    analyzed["backtest"] = run_walkforward_backtest(results)

    # Save immutable-safe pre-race snapshot (dynamic pool/result locking + early/last/snapshots odds)
    if not race_nos or not m_date:
        snap_save_res = {"reason": "skipped_no_upcoming_meeting"}
    elif skip_archive:
        snap_save_res = {"reason": "skipped_already_archived"}
    elif snapshots_only:
        snap_save_res = save_prediction_snapshot(
            analyzed,
            recent_results=results,
            snapshots_dir=snapshots_dir,
            now_hkt=now_hkt,
            late_gate_grace_minutes=late_gate_grace_minutes,
        )
    else:
        archive_res = sync_race_day_archive(
            analyzed,
            odds_payload=live_odds_payload,
            recent_results=results,
            snapshots_dir=snapshots_dir,
            now_hkt=now_hkt,
        )
        snap_save_res = archive_res.get("pre_race_result") or save_prediction_snapshot(
            analyzed,
            recent_results=results,
            snapshots_dir=snapshots_dir,
            now_hkt=now_hkt,
            late_gate_grace_minutes=late_gate_grace_minutes,
        )

    persisted_snap = _hydrate_snapshot_state_onto_meeting(analyzed, snapshots_dir=snapshots_dir)
    # If any race just transitioned to locked during this run, reconcile its preserved going back to racecard.json
    if isinstance(persisted_snap, dict):
        post_locked_going = {
            int(sr["race_no"]): str(sr["going"])
            for sr in (persisted_snap.get("races") or [])
            if isinstance(sr, dict) and sr.get("race_no") is not None and sr.get("locked") and sr.get("going")
        }
        rc_reconciled = False
        for rc_r in racecard.get("races") or []:
            rno_i = int(rc_r.get("race_no") or 0)
            if rno_i in post_locked_going and rc_r.get("going") != post_locked_going[rno_i]:
                rc_r["going"] = post_locked_going[rno_i]
                rc_reconciled = True
        if rc_reconciled:
            rc_write_path = racecard_path or (DATA_DIR / "racecard.json")
            if rc_write_path.parent.exists() and (racecard_path is not None or (DATA_DIR / "racecard.json").exists()):
                try:
                    _atomic_write_json(rc_write_path, racecard, compact=False)
                except Exception:
                    pass
    post_race_review = build_and_save_post_race_review(recent_results=results)
    analyzed["post_race_review"] = post_race_review
    attach_review_insights_to_meeting(analyzed, post_race_review)

    output_dir.mkdir(parents=True, exist_ok=True)
    static_out = output_dir / "static"
    data_out = output_dir / "data"
    static_out.mkdir(parents=True, exist_ok=True)
    data_out.mkdir(parents=True, exist_ok=True)

    shutil.copy2(STATIC_DIR / "index.html", output_dir / "index.html")
    shutil.copy2(STATIC_DIR / "app.js", static_out / "app.js")

    # Bundle shared stylesheet locally so standalone dist/ works identically to nested /racing/
    shared_css = BASE_DIR.parent / "football_analyzer" / "static" / "styles.css"
    if shared_css.exists():
        shutil.copy2(shared_css, static_out / "styles.css")
    else:
        print(f"⚠️ 找不到共用樣式表：{shared_css}（靜態頁將缺少 styles.css）", file=sys.stderr)

    snap_path = data_out / "racing_snapshot.json"
    _atomic_write_json(snap_path, analyzed, compact=True)
    review_out_path = data_out / "post_race_review.json"
    _atomic_write_json(review_out_path, post_race_review, compact=True)
    size_kb = snap_path.stat().st_size / 1024.0
    bt_ok = analyzed.get("backtest", {}).get("ok")
    bt_races = analyzed.get("backtest", {}).get("summary", {}).get("races_evaluated", 0) if bt_ok else 0
    open_r = analyzed.get("live_odds_summary", {}).get("open_races", 0)
    scr_summ = analyzed.get("scratched_summary") or {}
    pr_cum = post_race_review.get("cumulative") or {}
    print(
        f"香港賽馬靜態網頁生成完成：{output_dir}\n"
        f"  - racing_snapshot.json 大小：{size_kb:.1f} KB\n"
        f"  - 賽馬日：{analyzed.get('meeting', {}).get('date', '-')} "
        f"{analyzed.get('meeting', {}).get('venue', '')}（共 {len(analyzed.get('races', []))} 場，實盤開售 {open_r} 場）\n"
        f"  - 退出馬同步：{scr_summ.get('total_scratched', 0)} 匹（scratched_hash={analyzed.get('scratched_hash', '-')}）\n"
        f"  - 賽前預測快照：{snap_save_res.get('reason', '-')}\n"
        f"  - 賽後檢討結算：累計 {pr_cum.get('meetings_settled', 0)} 個賽日 / {pr_cum.get('races_settled', 0)} 場"
        f"（待結算 {pr_cum.get('pending_meetings_count', 0)} 個）\n"
        f"  - Walk-Forward 回測：{bt_races} 場歷史驗證已嵌入"
    )
    return analyzed


def run_pre_race_odds_poll(
    output_dir: Path,
    max_meetings: int = 16,
    poll_cycles: int = 3,
    poll_interval_sec: int = 90,
    pre_window_minutes: int = 35,
    post_grace_minutes: int = DEFAULT_LATE_GATE_GRACE_MINUTES,
    snapshots_only: bool = True,
    snapshots_dir: Path = SNAPSHOTS_DIR,
    odds_client: HKJCRacingOddsClient | None = None,
    going_fetcher: Any = None,
    racecard_path: Path | None = None,
    sleep_fn: Any = time.sleep,
    now_fn: Any = None,
) -> dict[str, Any]:
    """
    Short-interval pre-race odds & live going capture loop (for race-day windows from T-35m to post_time+5m).
    - Each cycle runs `export_racing_site(odds_only=True, snapshots_only=snapshots_only)` to capture
      live HKJC going updates (unlocked races only) and early/latest pre-race odds with dynamic
      pool/result-based locking.
    - Stops early if all in-window races are already locked (pool closed / official result / grace exceeded)
      or if no race is inside the `[post_time - 35m, post_time + 5m]` window.
    """
    total_cycles = max(1, int(poll_cycles))
    interval_sec = max(0, int(poll_interval_sec))
    cycles_run = 0
    last_analyzed: dict[str, Any] = {}
    stop_reason = "completed_cycles"

    for cycle in range(1, total_cycles + 1):
        cur_now = now_fn() if callable(now_fn) else datetime.now(HKT)
        cycles_run = cycle
        print(f"[Pre-Race Odds Poll] 第 {cycle}/{total_cycles} 輪抓飛＋場地掛牌 ({cur_now.strftime('%H:%M:%S HKT')})...")
        last_analyzed = export_racing_site(
            output_dir=output_dir,
            refresh=False,
            max_meetings=max_meetings,
            skip_archive=False,
            odds_only=True,
            reuse_racecard=True,
            snapshots_only=snapshots_only,
            late_gate_grace_minutes=post_grace_minutes,
            now_hkt=cur_now,
            odds_client=odds_client,
            snapshots_dir=snapshots_dir,
            going_fetcher=going_fetcher,
            racecard_path=racecard_path,
        )
        m_date = str((last_analyzed.get("meeting") or {}).get("date") or "")
        races = last_analyzed.get("races") or []
        win_info = evaluate_pre_race_window(
            races,
            meeting_date=m_date,
            now_hkt=cur_now,
            pre_window_minutes=pre_window_minutes,
            post_grace_minutes=post_grace_minutes,
        )
        in_win_set = set(win_info.get("in_window_races") or [])
        unlocked_in_win = [
            int(r["race_no"])
            for r in races
            if int(r["race_no"]) in in_win_set and not r.get("locked")
        ]
        if not in_win_set:
            stop_reason = "outside_pre_race_window"
            print("[Pre-Race Odds Poll] 目前無場次處於開跑前視窗，完成單次快照後結束輪詢。")
            break
        if not unlocked_in_win:
            stop_reason = "all_in_window_races_locked"
            print("[Pre-Race Odds Poll] 視窗內所有場次已依彩池／賽果狀態鎖定，提早結束輪詢。")
            break
        if cycle < total_cycles and interval_sec > 0:
            print(
                f"[Pre-Race Odds Poll] 視窗內尚有未鎖定場次 {unlocked_in_win}，等待 {interval_sec} 秒後再抓飛..."
            )
            sleep_fn(interval_sec)

    return {
        "cycles_run": cycles_run,
        "stop_reason": stop_reason,
        "meeting_date": str((last_analyzed.get("meeting") or {}).get("date") or ""),
        "open_races": int((last_analyzed.get("live_odds_summary") or {}).get("open_races") or 0),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Build static mobile HKJC Racing Dashboard")
    parser.add_argument("--refresh", action="store_true", help="Fetch fresh HKJC data first")
    parser.add_argument("--odds-only", action="store_true", help="Fast pre-race mode: reuse cached racecard/results and only refresh live odds")
    parser.add_argument("--reuse-racecard", action="store_true", help="Reuse synced racecard.json instead of re-scraping RaceCard.aspx")
    parser.add_argument("--snapshots-only", action="store_true", help="Persist only prediction_snapshots/ and post_race_review.json")
    parser.add_argument("--pre-race-poll", action="store_true", help="Run short-interval pre-race odds polling loop within T-35m..T+5m window")
    parser.add_argument("--poll-cycles", type=int, default=3, help="Number of polling cycles for --pre-race-poll (default 3)")
    parser.add_argument("--poll-interval-sec", type=int, default=90, help="Seconds between --pre-race-poll cycles (default 90)")
    parser.add_argument("--pre-window-min", type=int, default=35, help="Pre-race window start in minutes before post_time (default 35)")
    parser.add_argument("--post-grace-min", type=int, default=DEFAULT_LATE_GATE_GRACE_MINUTES, help="Late-gate grace minutes after post_time (default 5)")
    parser.add_argument("--max-meetings", type=int, default=16, help="Number of past meetings for stats")
    parser.add_argument("--output", default=str(BASE_DIR / "dist"), help="Output directory")
    parser.add_argument(
        "--skip-archive",
        action="store_true",
        help="Skip sync_race_day_archive() when already executed in the same job",
    )
    args = parser.parse_args()
    if args.pre_race_poll:
        res = run_pre_race_odds_poll(
            output_dir=Path(args.output),
            max_meetings=args.max_meetings,
            poll_cycles=args.poll_cycles,
            poll_interval_sec=args.poll_interval_sec,
            pre_window_minutes=args.pre_window_min,
            post_grace_minutes=args.post_grace_min,
            snapshots_only=args.snapshots_only or True,
        )
        print(f"Pre-Race Odds Poll 完成：{res}")
        return

    export_racing_site(
        Path(args.output),
        refresh=args.refresh,
        max_meetings=args.max_meetings,
        skip_archive=args.skip_archive,
        odds_only=args.odds_only,
        reuse_racecard=args.reuse_racecard,
        snapshots_only=args.snapshots_only,
        late_gate_grace_minutes=args.post_grace_min,
    )


if __name__ == "__main__":
    main()
