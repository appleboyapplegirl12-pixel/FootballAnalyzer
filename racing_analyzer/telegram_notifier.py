"""Telegram Race-Day Briefing Notifier for HKJC Racing Quant."""

from __future__ import annotations

import argparse
import html
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:  # pragma: no cover - allows --dry-run without requests
    requests = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from data_fetcher import load_racecard, load_recent_results
from hkjc_racing_odds import enrich_meeting_with_live_odds, load_live_odds_cache
from models import analyze_full_meeting

HKT = timezone(timedelta(hours=8))


def _esc(s: Any) -> str:
    return html.escape(str(s or ""))


def build_racing_telegram_messages(dashboard_url: str | None = None) -> list[str]:
    racecard = load_racecard()
    results = load_recent_results()
    analyzed = analyze_full_meeting(racecard, results)
    cached_odds = load_live_odds_cache()
    if cached_odds and cached_odds.get("date") == (racecard.get("meeting") or {}).get("date"):
        analyzed = enrich_meeting_with_live_odds(analyzed, cached_odds)
    races = analyzed.get("races", [])
    if not races:
        return []

    m = analyzed.get("meeting", {})
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")

    lines: list[str] = [
        f"🏇 <b>HKJC 香港賽馬量化排位簡報</b>",
        f"📅 賽日：<b>{_esc(m.get('date'))} {_esc(m.get('weekday'))} · {_esc(m.get('venue'))}</b>（共 {len(races)} 場）",
        f"🕒 更新：<code>{_esc(now_hkt)}</code>",
    ]
    if dashboard_url:
        lines.append(f"📱 <a href=\"{_esc(dashboard_url)}\">打開手機版香港賽馬 Dashboard（睇步速圖／輸入臨場獨贏算 EV）</a>")

    live_summ = analyzed.get("live_odds_summary") or {}
    live_picks = live_summ.get("value_picks") or []
    if live_summ.get("available") and live_picks:
        lines.append("")
        lines.append(f"<b>💎 馬會實盤 35/65 融合值博馬（已抓 {live_summ.get('open_races', 0)} 場即時獨贏）</b>")
        for idx, vp in enumerate(live_picks[:4], 1):
            pla_s = f" / 位置 @{vp['place_odds']:.1f}" if vp.get("place_odds") else ""
            drop_s = f" 🔥落飛-{vp['odds_drop_value']:.0f}%" if vp.get("odds_drop_value") else ""
            lines.append(
                f"{idx}. <b>R{vp['race_no']} #{vp['horse_no']} {_esc(vp['horse_name'])}</b> "
                f"獨贏 @{vp['win_odds']:.1f}{pla_s} ｜ <b>EV +{vp['ev']*100:.1f}%</b> ｜ 凱利 {vp['kelly_pct']:.1f}%{drop_s}"
            )

    lines.append("")
    best_bets = analyzed.get("best_bets", [])[:3]
    if best_bets:
        lines.append("<b>🔥 全日 Top 3 重心場次</b>")
        for idx, b in enumerate(best_bets, 1):
            lines.append(
                f"{idx}. <b>R{b['race_no']} {_esc(b['race_name'])}</b> ({_esc(b['post_time'])} HKT, {b['distance']}m, {_esc(b.get('competitiveness', ''))})\n"
                f"   🛡️ 重心膽：<b>#{b['horse_no']} {_esc(b['horse_name'])}</b> "
                f"(獨贏 {b['win_prob']*100:.0f}% / 位置 {b['place_prob']*100:.0f}% / 公平 {b['fair_win_odds']})\n"
                f"   🎯 {_esc(b['legs_str'])}"
            )

    lines.append("")
    lines.append("<b>📋 逐場速覽（R1–R{}）</b>".format(len(races)))
    for r in races:
        rec = r.get("recommendations", {})
        bk = rec.get("banker")
        dk = rec.get("dark_horse")
        if not bk:
            continue
        dk_str = f" ｜ 💎 冷腳：#{dk['horse_no']} {_esc(dk['horse_name'])}" if dk else ""
        comp_str = f", {_esc(r.get('competitiveness', ''))}" if r.get("competitiveness") else ""
        qp_top = (rec.get("qp_top") or [])[:1]
        qp_str = f" ｜ 位置Q：{ _esc(qp_top[0]['pair']) } ({qp_top[0]['prob']*100:.0f}%)" if qp_top else ""
        lines.append(
            f"• <b>R{r['race_no']}</b> ({_esc(r['post_time'])}, {r['distance']}m, {_esc(r['pace']['type'])}{comp_str})\n"
            f"  🛡️ <b>#{bk['horse_no']} {_esc(bk['horse_name'])}</b> ({bk['win_prob']*100:.0f}%){dk_str}\n"
            f"  🎯 {_esc(rec.get('banker_legs_str', ''))}{qp_str}"
        )

    lines.append("")
    lines.append("<i>⚠️ 數據模型僅供分析參考，臨場請配合馬會獨贏賠率與閘前動態理性參與。</i>")

    full = "\n".join(lines)
    if len(full) <= 3900:
        return [full]

    chunks: list[str] = []
    cur = ""
    for ln in lines:
        if len(cur) + len(ln) + 1 > 3800:
            chunks.append(cur.strip())
            cur = ln + "\n"
        else:
            cur += ln + "\n"
    if cur.strip():
        chunks.append(cur.strip())
    return chunks


def send_telegram_messages(
    messages: list[str],
    bot_token: str,
    chat_id: str,
    dashboard_url: str | None = None,
) -> bool:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    all_ok = True
    for idx, text in enumerate(messages):
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if dashboard_url and idx == len(messages) - 1:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": "🏇 打開手機版香港賽馬 Dashboard", "url": dashboard_url}]
                ]
            }
        resp = requests.post(url, json=payload, timeout=20)
        if resp.status_code != 200:
            print(f"Telegram send failed ({resp.status_code}): {resp.text}", file=sys.stderr)
            all_ok = False
    return all_ok


def main() -> None:
    parser = argparse.ArgumentParser(description="Send HKJC Racing briefing to Telegram")
    parser.add_argument("--dashboard-url", default=os.environ.get("DASHBOARD_URL", ""), help="Mobile Racing URL")
    parser.add_argument("--dry-run", action="store_true", help="Print without sending")
    args = parser.parse_args()

    url = args.dashboard_url.strip() or None
    msgs = build_racing_telegram_messages(dashboard_url=url)
    if not msgs:
        print("目前未有可推送的賽馬排位資料。")
        return

    if args.dry_run:
        for i, m in enumerate(msgs, 1):
            print(f"--- RACING MSG {i} ({len(m)} chars) ---")
            print(m)
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，跳過發送。")
        return

    ok = send_telegram_messages(msgs, token, chat_id, dashboard_url=url)
    if not ok:
        sys.exit(1)
    print(f"已成功發送 {len(msgs)} 則香港賽馬 Telegram 簡報。")


if __name__ == "__main__":
    main()
