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
from weather_track import load_weather_track_cache

HKT = timezone(timedelta(hours=8))


def _esc(s: Any) -> str:
    return html.escape(str(s or ""))


def build_racing_telegram_messages(dashboard_url: str | None = None) -> list[str]:
    racecard = load_racecard()
    results = load_recent_results()
    m_date = (racecard.get("meeting") or {}).get("date")
    cached_wt = load_weather_track_cache()
    wt_arg = cached_wt if (cached_wt and cached_wt.get("meeting_date") == m_date) else None
    analyzed = analyze_full_meeting(racecard, results, weather_track=wt_arg)
    cached_odds = load_live_odds_cache()
    if cached_odds and cached_odds.get("date") == m_date:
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
        lines.append(f"📱 <a href=\"{_esc(dashboard_url)}\">打開手機版香港賽馬 Dashboard（睇天氣賽道／步速圖／算 EV）</a>")

    wt = analyzed.get("weather_track") or {}
    w_info = wt.get("weather") or {}
    t_info = wt.get("track") or {}
    c_spec = t_info.get("course_spec") or {}
    env_parts: list[str] = []
    if w_info.get("temp_c") is not None:
        env_parts.append(f"{float(w_info['temp_c']):.1f}°C")
    elif w_info.get("forecast_temp_min_c") is not None and w_info.get("forecast_temp_max_c") is not None:
        env_parts.append(f"{w_info['forecast_temp_min_c']}–{w_info['forecast_temp_max_c']}°C")
    if w_info.get("humidity_pct") is not None:
        env_parts.append(f"濕度{int(round(float(w_info['humidity_pct'])))}%")
    if w_info.get("rain_prob_pct") is not None:
        env_parts.append(f"降雨率{int(round(float(w_info['rain_prob_pct'])))}%")
    elif w_info.get("psr"):
        env_parts.append(f"顯著降雨:{w_info['psr']}")
    if w_info.get("wind_speed_kmh") is not None:
        wind_s = f"{w_info.get('wind_dir_zh', '')}{int(round(float(w_info['wind_speed_kmh'])))}km/h"
        if w_info.get("wind_effect") and w_info.get("wind_effect") not in ("不明", "微風"):
            wind_s += f"({w_info['wind_effect']})"
        env_parts.append(wind_s)

    trk_parts: list[str] = []
    if c_spec.get("label"):
        dim_s = f"{c_spec['label']}（闊{c_spec['width_m']}m/直路{c_spec['straight_m']}m）" if c_spec.get("width_m") else c_spec["label"]
        trk_parts.append(dim_s)
    if t_info.get("turf_going"):
        trk_parts.append(f"掛牌:{t_info['turf_going']}")
    if t_info.get("penetrometer") is not None:
        trk_parts.append(f"度地儀{float(t_info['penetrometer']):.2f}")
    if t_info.get("clegg_hammer") is not None:
        trk_parts.append(f"泥硬度{float(t_info['clegg_hammer']):.1f}")

    if env_parts or trk_parts:
        lines.append("")
        if env_parts:
            lines.append(f"🌤️ <b>天氣</b>：{_esc(' ｜ '.join(env_parts))}")
        if w_info.get("active_warnings"):
            wnames = "、".join(x.get("name", "") for x in w_info["active_warnings"] if x.get("name"))
            if wnames:
                lines.append(f"⚠️ <b>天文台警告</b>：{_esc(wnames)}")
        if trk_parts:
            lines.append(f"🌿 <b>賽道</b>：{_esc(' ｜ '.join(trk_parts))}")
        if t_info.get("rain_alert"):
            lines.append(f"🌧️ <i>{_esc(t_info['rain_alert'])}</i>")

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
        going_s = r.get("going") or ""
        going_note = f", {_esc(going_s)}" if (going_s and "待掛牌" not in going_s) else ""
        qp_top = (rec.get("qp_top") or [])[:1]
        qp_str = f" ｜ 位置Q：{ _esc(qp_top[0]['pair']) } ({qp_top[0]['prob']*100:.0f}%)" if qp_top else ""
        lines.append(
            f"• <b>R{r['race_no']}</b> ({_esc(r['post_time'])}, {r['distance']}m{going_note}, {_esc(r['pace']['type'])}{comp_str})\n"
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
