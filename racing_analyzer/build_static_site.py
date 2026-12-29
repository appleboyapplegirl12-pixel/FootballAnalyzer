"""Build static mobile HKJC Racing Dashboard into dist directory (e.g. football_analyzer/dist/racing)."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from backtester import run_walkforward_backtest
from data_fetcher import STATIC_DIR, load_racecard, load_recent_results, refresh_racing_data
from hkjc_racing_odds import (
    HKJCRacingOddsClient,
    enrich_meeting_with_live_odds,
    load_live_odds_cache,
    save_live_odds_cache,
)
from models import analyze_full_meeting
from post_race_review import (
    _atomic_write_json,
    attach_review_insights_to_meeting,
    build_and_save_post_race_review,
    save_prediction_snapshot,
)
from race_day_archive import sync_race_day_archive
from weather_track import (
    compile_weather_track_summary,
    fetch_meeting_weather_and_track,
    load_weather_track_cache,
    save_weather_track_cache,
)


def export_racing_site(
    output_dir: Path,
    refresh: bool = False,
    max_meetings: int = 16,
    skip_archive: bool = False,
) -> dict[str, Any]:
    if refresh:
        print(f"正在抓取香港賽馬會最新排位表與近 {max_meetings} 次賽馬日官方賽果...")
        summary = refresh_racing_data(max_meetings=max_meetings)
        print(
            f"賽馬數據同步完成：場數 {summary.get('races_count', 0)}，"
            f"參賽馬 {summary.get('runners_count', 0)} 匹，"
            f"歷史賽果 {summary.get('history_starts', 0)} 匹次。"
        )

    racecard = load_racecard()
    results = load_recent_results()

    meeting = racecard.get("meeting") or {}
    m_date = meeting.get("date") or ""
    m_venue = meeting.get("venue_code") or ""
    race_nos = [int(r["race_no"]) for r in racecard.get("races", [])]

    weather_track_payload = load_weather_track_cache()
    if refresh and (not weather_track_payload or weather_track_payload.get("meeting_date") != m_date):
        try:
            print(f"正在抓取天文台／Open-Meteo 馬場天氣與馬會賽道狀況 ({m_date} {m_venue})...")
            weather_track_payload = fetch_meeting_weather_and_track(meeting, racecard.get("races", []))
            save_weather_track_cache(weather_track_payload)
        except Exception as exc:
            print(f"天氣／賽道資料抓取略過（使用賽道規格庫）：{exc}")

    # Guarantee structured track specs even in offline/cached builds
    if not weather_track_payload or weather_track_payload.get("meeting_date") != m_date:
        races_list = racecard.get("races", [])
        turf_trks = [r.get("track") for r in races_list if r.get("surface") != "全天候跑道" and r.get("track")]
        dom_trk = turf_trks[0] if turf_trks else ("AWT" if any(r.get("surface") == "全天候跑道" for r in races_list) else "A")
        weather_track_payload = compile_weather_track_summary(
            venue_code=m_venue or "ST",
            meeting_date=m_date,
            dominant_track=dom_trk,
            has_awt_races=any(r.get("surface") == "全天候跑道" for r in races_list),
            racecard_turf_going=next((r.get("going") for r in races_list if r.get("surface") != "全天候跑道" and r.get("going")), ""),
            racecard_awt_going=next((r.get("going") for r in races_list if r.get("surface") == "全天候跑道" and r.get("going")), ""),
        )

    analyzed = analyze_full_meeting(racecard, results, weather_track=weather_track_payload)

    # Fetch or load live HKJC WIN/PLA odds (non-blocking if pools haven't opened yet)
    live_odds_payload: dict[str, Any] | None = None

    if refresh and m_date and m_venue and race_nos:
        try:
            print(f"正在連線馬會 GraphQL 檢查 {m_date} {m_venue} 實盤獨贏／位置賠率...")
            cli = HKJCRacingOddsClient(request_delay_sec=0.35)
            live_odds_payload = cli.fetch_meeting_odds(m_date, m_venue, race_nos)
            save_live_odds_cache(live_odds_payload)
            print(
                f"馬會賽馬實盤賠率同步完成：已開售 {live_odds_payload.get('open_races', 0)}/"
                f"{live_odds_payload.get('total_races_queried', 0)} 場"
            )
        except Exception as exc:
            print(f"馬會實盤賠率抓取略過（不影響排位分析）：{exc}")
    else:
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

    # Save immutable-safe pre-race snapshot, per-date race archive & reconcile post_race_review.json
    if skip_archive:
        snap_save_res = {"reason": "skipped_already_archived"}
    else:
        archive_res = sync_race_day_archive(
            analyzed,
            odds_payload=live_odds_payload,
            recent_results=results,
        )
        snap_save_res = archive_res.get("pre_race_result") or save_prediction_snapshot(analyzed, recent_results=results)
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Build static mobile HKJC Racing Dashboard")
    parser.add_argument("--refresh", action="store_true", help="Fetch fresh HKJC data first")
    parser.add_argument("--max-meetings", type=int, default=16, help="Number of past meetings for stats")
    parser.add_argument("--output", default=str(BASE_DIR / "dist"), help="Output directory")
    parser.add_argument(
        "--skip-archive",
        action="store_true",
        help="Skip sync_race_day_archive() when already executed in the same job",
    )
    args = parser.parse_args()
    export_racing_site(
        Path(args.output),
        refresh=args.refresh,
        max_meetings=args.max_meetings,
        skip_archive=args.skip_archive,
    )


if __name__ == "__main__":
    main()
