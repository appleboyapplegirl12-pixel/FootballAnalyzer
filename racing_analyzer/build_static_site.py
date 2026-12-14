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

from data_fetcher import STATIC_DIR, load_racecard, load_recent_results, refresh_racing_data
from models import analyze_full_meeting


def export_racing_site(output_dir: Path, refresh: bool = False, max_meetings: int = 10) -> dict[str, Any]:
    if refresh:
        print("正在抓取香港賽馬會最新排位表與近 10 次賽馬日官方賽果...")
        summary = refresh_racing_data(max_meetings=max_meetings)
        print(
            f"賽馬數據同步完成：場數 {summary.get('races_count', 0)}，"
            f"參賽馬 {summary.get('runners_count', 0)} 匹，"
            f"歷史賽果 {summary.get('history_starts', 0)} 匹次。"
        )

    racecard = load_racecard()
    results = load_recent_results()
    analyzed = analyze_full_meeting(racecard, results)

    output_dir.mkdir(parents=True, exist_ok=True)
    static_out = output_dir / "static"
    data_out = output_dir / "data"
    static_out.mkdir(parents=True, exist_ok=True)
    data_out.mkdir(parents=True, exist_ok=True)

    shutil.copy2(STATIC_DIR / "index.html", output_dir / "index.html")
    shutil.copy2(STATIC_DIR / "app.js", static_out / "app.js")

    snap_path = data_out / "racing_snapshot.json"
    snap_path.write_text(
        json.dumps(analyzed, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    size_kb = snap_path.stat().st_size / 1024.0
    print(
        f"香港賽馬靜態網頁生成完成：{output_dir}\n"
        f"  - racing_snapshot.json 大小：{size_kb:.1f} KB\n"
        f"  - 賽馬日：{analyzed.get('meeting', {}).get('date', '-')} "
        f"{analyzed.get('meeting', {}).get('venue', '')}（共 {len(analyzed.get('races', []))} 場）"
    )
    return analyzed


def main() -> None:
    parser = argparse.ArgumentParser(description="Build static mobile HKJC Racing Dashboard")
    parser.add_argument("--refresh", action="store_true", help="Fetch fresh HKJC data first")
    parser.add_argument("--max-meetings", type=int, default=10, help="Number of past meetings for stats")
    parser.add_argument("--output", default=str(BASE_DIR / "dist"), help="Output directory")
    args = parser.parse_args()
    export_racing_site(Path(args.output), refresh=args.refresh, max_meetings=args.max_meetings)


if __name__ == "__main__":
    main()
