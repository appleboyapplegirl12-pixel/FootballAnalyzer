"""Telegram daily briefing notifier for Football Quant Analyzer."""

from __future__ import annotations

import argparse
import html
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import DEFAULT_SETTINGS, LEAGUES
from data_fetcher import load_fixtures, load_league_matches, load_meta
from models import LeagueAnalyzer
from team_names_zh import to_zh

HKT = timezone(timedelta(hours=8))


def _esc(text: Any) -> str:
    return html.escape(str(text or ""))


def _collect_analyzed_fixtures(days_window: int = 5) -> list[dict[str, Any]]:
    raw_fixtures = load_fixtures()
    analyzers: dict[str, LeagueAnalyzer] = {}
    now_hkt = datetime.now(HKT)
    today_hkt = now_hkt.date()

    items: list[dict[str, Any]] = []
    for fx in raw_fixtures:
        lg = fx.get("league", "")
        if lg not in LEAGUES:
            continue
        date_str = fx.get("date", "")
        time_str = (fx.get("time", "") or "").strip()
        win = 10 if lg in ("UCL", "UEL", "FA", "EFL", "COPPA", "CDR", "DFB") else days_window
        cutoff = today_hkt + timedelta(days=win)
        try:
            fx_date = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
            if fx_date < today_hkt or fx_date > cutoff:
                continue
            # Exclude matches that already kicked off more than 30 minutes ago (HKT)
            if time_str and ":" in time_str:
                hh, mm = map(int, time_str.split(":")[:2])
                kickoff_hkt = datetime(
                    fx_date.year, fx_date.month, fx_date.day, hh, mm, tzinfo=HKT
                )
                if kickoff_hkt < now_hkt - timedelta(minutes=30):
                    continue
        except Exception:
            pass

        if lg not in analyzers:
            df = load_league_matches(lg)
            if df.empty:
                continue
            analyzers[lg] = LeagueAnalyzer(lg, df)

        an = analyzers[lg].analyze_match(
            home=fx["home_team"],
            away=fx["away_team"],
            odds_h=fx.get("odds_h"),
            odds_d=fx.get("odds_d"),
            odds_a=fx.get("odds_a"),
            odds_o25=fx.get("odds_o25"),
            odds_u25=fx.get("odds_u25"),
            ah_line=fx.get("ah_line"),
            odds_ahh=fx.get("odds_ahh"),
            odds_aha=fx.get("odds_aha"),
            corner_line=fx.get("corner_line"),
            odds_co=fx.get("odds_co"),
            odds_cu=fx.get("odds_cu"),
            odds_ht_h=fx.get("odds_ht_h"),
            odds_ht_d=fx.get("odds_ht_d"),
            odds_ht_a=fx.get("odds_ht_a"),
            ht_ou_line=fx.get("ht_ou_line"),
            odds_ht_o=fx.get("odds_ht_o"),
            odds_ht_u=fx.get("odds_ht_u"),
            match_date=date_str,
        )
        items.append(
            {
                "league": lg,
                "league_zh": LEAGUES[lg]["name_zh"],
                "date": date_str,
                "time": fx.get("time", ""),
                "odds": {
                    "H": fx.get("odds_h"),
                    "D": fx.get("odds_d"),
                    "A": fx.get("odds_a"),
                    "O25": fx.get("odds_o25"),
                    "U25": fx.get("odds_u25"),
                    "HT_H": fx.get("odds_ht_h"),
                    "HT_D": fx.get("odds_ht_d"),
                    "HT_A": fx.get("odds_ht_a"),
                    "HT_OU_LINE": fx.get("ht_ou_line"),
                    "HT_O": fx.get("odds_ht_o"),
                    "HT_U": fx.get("odds_ht_u"),
                },
                "analysis": an,
            }
        )

    items.sort(
        key=lambda x: (
            1 if x["analysis"]["best_value_bet"] is not None else 0,
            x["analysis"]["best_value_bet"]["ev"]
            if x["analysis"]["best_value_bet"] is not None
            else -1.0,
            x["analysis"]["rules"]["signal_score"],
        ),
        reverse=True,
    )
    return items


def build_telegram_messages(
    min_ev: float = 0.06,
    max_picks: int = 8,
    days_window: int = 4,
    dashboard_url: str | None = None,
    draw_odds_min: float | None = None,
    draw_odds_max: float | None = None,
) -> list[str]:
    """Build concise, mobile-readable HTML Telegram briefing message(s)."""
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    items = _collect_analyzed_fixtures(days_window=days_window)
    meta = load_meta()

    d_min = float(draw_odds_min if draw_odds_min is not None else DEFAULT_SETTINGS["draw_odds_min"])
    d_max = float(draw_odds_max if draw_odds_max is not None else DEFAULT_SETTINGS["draw_odds_max"])

    # Collect positive-EV picks meeting min_ev, separating strict Parlay Anchors vs High-Volatility/Warning picks
    parlay_picks: list[dict[str, Any]] = []
    regular_value_picks: list[dict[str, Any]] = []
    volatile_picks: list[dict[str, Any]] = []

    for it in items:
        an = it["analysis"]
        bv = an.get("best_value_bet")
        if bv is None or bv.get("ev") is None or bv.get("book_odds") is None:
            continue
        if float(bv["ev"]) < min_ev or float(bv["book_odds"]) < 1.30:
            continue

        is_draw = bv.get("market") == "1X2" and bv.get("selection") == "D"
        draw_out = is_draw and (float(bv["book_odds"]) < d_min or float(bv["book_odds"]) > d_max)
        is_warned = bool(
            bv.get("high_odds_draw_or_longshot_warning")
            or bv.get("high_volatility_warning")
            or draw_out
            or an.get("contrarian", {}).get("is_volatile", False)
        )

        if an.get("is_parlay_anchor", False) and not is_warned:
            parlay_picks.append(it)
        elif is_warned:
            volatile_picks.append(it)
        elif float(bv["book_odds"]) <= 5.00:
            regular_value_picks.append(it)
        else:
            volatile_picks.append(it)

    lines: list[str] = [
        f"⚽ <b>Football Quant 每日賽前簡報</b>",
        f"🕒 更新時間：<code>{_esc(now_hkt)}</code>",
        f"📊 未來賽程：<b>{len(items)}</b> 場 ｜ 🛡️ 過關穩膽：<b>{len(parlay_picks)}</b> 場 ｜ 💎 單場價值：<b>{len(regular_value_picks)}</b> 場 ｜ ⚠️ 高波幅/覆核：<b>{len(volatile_picks)}</b> 場",
    ]
    if dashboard_url:
        lines.append(f"📱 <a href=\"{_esc(dashboard_url)}\">打開手機版互動 Dashboard（查波膽／讓球／角球／自訂馬會賠率）</a>")

    lines.append("")

    def _format_pick_line(idx: int, it: dict[str, Any], is_vol: bool = False) -> str:
        an = it["analysis"]
        bv = an["best_value_bet"]
        ens = an["ensemble"]
        g = an["goals"]
        top_sc = g["top_scores"][0]["score"] if g["top_scores"] else "-"
        tags = " / ".join(t["text"] for t in an["rules"]["tags"][:3])
        dt_label = f"{it['date'][5:]} {it['time']} HKT".strip() if it.get("time") else it["date"][5:]
        h_zh = to_zh(an["home_team"])
        a_zh = to_zh(an["away_team"])
        kelly_tag = f"凱利 {bv['kelly_pct']:.1f}%" + (" (高賠折減)" if bv.get("kelly_discounted") else "")
        warn_parts: list[str] = []
        if bv.get("high_odds_draw_or_longshot_warning"):
            warn_parts.append("高賠和局／冷門極端EV，請人工覆核賠率來源與非線性高估")
        elif is_vol and an.get("contrarian", {}).get("reason"):
            warn_parts.append(f"逆向高波動（僅宜單場）：{an['contrarian']['reason']}")
        elif bv.get("risk_warnings"):
            warn_parts.append(bv["risk_warnings"][0])
        mr = an.get("match_risk") or {}
        if mr.get("cup_or_mismatch_warning") and mr.get("note"):
            warn_parts.append(mr["note"])
        warn_txt = f"\n   ⚠️ <i>{_esc('；'.join(warn_parts))}</i>" if warn_parts else ""
        return (
            f"{idx}. <b>[{_esc(it['league_zh'])}] {_esc(h_zh)} vs {_esc(a_zh)}</b> "
            f"<i>({_esc(dt_label)})</i>\n"
            f"   🎯 <b>{_esc(bv['label'])}</b> @{bv['book_odds']:.2f} "
            f"(勝率 {bv['model_prob']*100:.0f}% / 公平 {bv['fair_odds']:.2f}) ｜ <b>EV +{bv['ev']*100:.1f}%</b> ｜ {kelly_tag}\n"
            f"   📈 勝平負 {ens['H']*100:.0f}%/{ens['D']*100:.0f}%/{ens['A']*100:.0f}% ｜ "
            f"xG {g['xg_home']}-{g['xg_away']} ｜ 大2.5 {g['over_25']*100:.0f}% ｜ 波膽 {top_sc}\n"
            f"   🏷️ {_esc(tags)}{warn_txt}"
        )

    if parlay_picks:
        lines.append(f"<b>🛡️ 過關穩膽推薦（勝率 ≥55%、EV ≥+{min_ev*100:.0f}%、已排除高賠和局與逆向波動）</b>")
        for idx, it in enumerate(parlay_picks[:max_picks], start=1):
            lines.append(_format_pick_line(idx, it, is_vol=False))
    else:
        lines.append(f"目前未來數日暫無符合嚴格過關穩膽條件（勝率 ≥55%、EV ≥+{min_ev*100:.0f}%、非高賠和局/冷門）的賽事。")

    if regular_value_picks:
        lines.append("")
        lines.append(f"<b>💎 單場價值參考（和局區間 {d_min:.2f}–{d_max:.2f}，未達過關穩膽門檻）</b>")
        for idx, it in enumerate(regular_value_picks[:4], start=1):
            lines.append(_format_pick_line(idx, it, is_vol=False))

    if volatile_picks:
        lines.append("")
        lines.append("<b>⚠️ 高波幅／高賠冷門覆核清單（嚴禁過關，已套用 0.5x 凱利折減）</b>")
        for idx, it in enumerate(volatile_picks[:3], start=1):
            lines.append(_format_pick_line(idx, it, is_vol=True))

    # Add up to 3 high-confidence model picks (strictly excluding volatile/cup-mismatch high-risk draws)
    shown_keys = {
        (x["analysis"]["home_team"], x["analysis"]["away_team"])
        for x in (parlay_picks[:max_picks] + regular_value_picks[:4] + volatile_picks[:3])
    }
    conf_picks = [
        x for x in items
        if (x["analysis"]["home_team"], x["analysis"]["away_team"]) not in shown_keys
        and not x["analysis"].get("contrarian", {}).get("is_volatile", False)
        and x["analysis"]["top_pick"]["selection"] != "D"
        and x["analysis"]["top_pick"]["prob"] >= 0.55
    ]
    conf_picks.sort(key=lambda x: x["analysis"]["top_pick"]["prob"], reverse=True)
    if conf_picks:
        lines.append("")
        lines.append("<b>🔥 高確定性焦點（主/客勝模型機率 ≥ 55%）</b>")
        for it in conf_picks[:3]:
            an = it["analysis"]
            g = an["goals"]
            mr = an.get("match_risk") or {}
            cup_note = " ｜ ⚠️ 盃賽/懸殊留意輪換" if mr.get("cup_or_mismatch_warning") else ""
            dt_label = f"{it['date'][5:]} {it['time']} HKT".strip() if it.get("time") else it["date"][5:]
            h_zh = to_zh(an["home_team"])
            a_zh = to_zh(an["away_team"])
            lines.append(
                f"• <b>[{_esc(it['league_zh'])}] {_esc(h_zh)} vs {_esc(a_zh)}</b> ({_esc(dt_label)})\n"
                f"  傾向：<b>{_esc(an['top_pick']['label'])}</b> ({an['top_pick']['prob']*100:.0f}%) ｜ "
                f"xG {g['xg_home']}-{g['xg_away']} ｜ 大2.5 {g['over_25']*100:.0f}%{cup_note}"
            )

    # Half-Time Value Picks (standalone FHA / FHL single-match opportunities, never replacing full-time anchors)
    ht_picks: list[dict[str, Any]] = []
    for it in items:
        ht = (it["analysis"].get("halftime") or {})
        hbv = ht.get("best_ht_bet")
        if not hbv or hbv.get("ev") is None or hbv.get("book_odds") is None:
            continue
        if float(hbv["ev"]) < min_ev or float(hbv["book_odds"]) < 1.35:
            continue
        if hbv.get("high_odds_draw_or_longshot_warning"):
            continue
        ht_picks.append(it)
    ht_picks.sort(key=lambda x: float(x["analysis"]["halftime"]["best_ht_bet"]["ev"]), reverse=True)
    if ht_picks:
        lines.append("")
        lines.append(f"<b>⏱️ 半場精選值博（FHA 半場主客和／FHL 半場大細 · 50/50 融合 EV ≥+{min_ev*100:.0f}%，僅宜單場）</b>")
        for idx, it in enumerate(ht_picks[:4], start=1):
            an = it["analysis"]
            ht = an["halftime"]
            hbv = ht["best_ht_bet"]
            dt_label = f"{it['date'][5:]} {it['time']} HKT".strip() if it.get("time") else it["date"][5:]
            h_zh = to_zh(an["home_team"])
            a_zh = to_zh(an["away_team"])
            tempo_s = " / ".join(t["text"] for t in (ht.get("tempo_tags") or [])[:2])
            tempo_part = f" ｜ {_esc(tempo_s)}" if tempo_s else ""
            lines.append(
                f"{idx}. <b>[{_esc(it['league_zh'])}] {_esc(h_zh)} vs {_esc(a_zh)}</b> <i>({_esc(dt_label)})</i>\n"
                f"   🎯 <b>{_esc(hbv['label'])}</b> @{hbv['book_odds']:.2f} "
                f"(勝率 {hbv['model_prob']*100:.0f}% / 公平 {hbv['fair_odds']:.2f}) ｜ <b>EV +{hbv['ev']*100:.1f}%</b> ｜ 凱利 {hbv['kelly_pct']:.1f}%\n"
                f"   ⏱️ 半場 xG {ht['xg_home']}-{ht['xg_away']} ｜ 半大0.5 {ht['over_05']*100:.0f}% · 半大1.5 {ht['over_15']*100:.0f}%{tempo_part}"
            )

    lines.append("")
    lines.append("<i>⚠️ 數據模型僅供分析參考，請理性參與。</i>")

    full_text = "\n".join(lines)
    # Chunk safely under Telegram's 4096-char limit
    if len(full_text) <= 3900:
        return [full_text]

    chunks: list[str] = []
    cur = ""
    for line in lines:
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur.strip())
            cur = line + "\n"
        else:
            cur += line + "\n"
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
        # Attach inline button on the final message if dashboard_url is provided
        if dashboard_url and idx == len(messages) - 1:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": "📱 打開手機版足球分析 Dashboard", "url": dashboard_url}]
                ]
            }
        sent = False
        for attempt in range(1, 5):
            try:
                resp = requests.post(url, json=payload, timeout=25)
                if resp.status_code == 200:
                    sent = True
                    break
                print(
                    f"Telegram send attempt {attempt}/4 failed ({resp.status_code}): {resp.text}",
                    file=sys.stderr,
                )
                if resp.status_code not in (429, 500, 502, 503, 504):
                    break
            except requests.RequestException as exc:
                print(
                    f"Telegram network error attempt {attempt}/4: {exc}",
                    file=sys.stderr,
                )
            if attempt < 4:
                time.sleep(attempt * 2)
        if not sent:
            all_ok = False
    return all_ok


def main() -> None:
    parser = argparse.ArgumentParser(description="Send Football Quant daily briefing to Telegram")
    parser.add_argument("--min-ev", type=float, default=0.06, help="Minimum EV threshold (default: 0.06)")
    parser.add_argument("--draw-min", type=float, default=DEFAULT_SETTINGS["draw_odds_min"], help="Reasonable Draw min odds")
    parser.add_argument("--draw-max", type=float, default=DEFAULT_SETTINGS["draw_odds_max"], help="Reasonable Draw max odds")
    parser.add_argument("--max-picks", type=int, default=8, help="Max value picks to list")
    parser.add_argument("--days", type=int, default=4, help="Upcoming days window")
    parser.add_argument("--dashboard-url", default=os.environ.get("DASHBOARD_URL", ""), help="Mobile dashboard URL")
    parser.add_argument("--dry-run", action="store_true", help="Print message without sending")
    args = parser.parse_args()

    dash_url = args.dashboard_url.strip() or None
    messages = build_telegram_messages(
        min_ev=args.min_ev,
        max_picks=args.max_picks,
        days_window=args.days,
        dashboard_url=dash_url,
        draw_odds_min=args.draw_min,
        draw_odds_max=args.draw_max,
    )

    if args.dry_run:
        for i, m in enumerate(messages, 1):
            print(f"--- MESSAGE {i} ({len(m)} chars) ---")
            print(m)
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，跳過發送（可用 --dry-run 預覽）。")
        return

    ok = send_telegram_messages(messages, token, chat_id, dashboard_url=dash_url)
    if not ok:
        sys.exit(1)
    print(f"已成功發送 {len(messages)} 則 Telegram 足球分析簡報。")


if __name__ == "__main__":
    main()
