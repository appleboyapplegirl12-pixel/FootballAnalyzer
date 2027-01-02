"""Telegram Race-Day Briefing Notifier for HKJC Racing Quant."""

from __future__ import annotations

import argparse
import html
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
from post_race_review import (
    _find_ev_bucket_key,
    _merge_result_rows,
    attach_review_insights_to_meeting,
    build_and_save_post_race_review,
    build_review_insights_index,
    evaluate_post_race_review,
    is_review_already_notified,
    load_all_prediction_snapshots,
    load_archived_race_results,
    load_archived_scratched_by_date,
    load_last_review_notified_date,
    load_post_race_review,
    mark_review_notified_date,
)
from weather_track import classify_hko_warnings, load_weather_track_cache

HKT = timezone(timedelta(hours=8))


def _esc(s: Any) -> str:
    return html.escape(str(s or ""))


def _chunk_telegram_lines(lines: list[str], limit: int = 3800) -> list[str]:
    full = "\n".join(lines)
    if len(full) <= limit + 100:
        return [full]
    chunks: list[str] = []
    cur = ""
    for ln in lines:
        if len(cur) + len(ln) + 1 > limit:
            if cur.strip():
                chunks.append(cur.strip())
            cur = ln + "\n"
        else:
            cur += ln + "\n"
    if cur.strip():
        chunks.append(cur.strip())
    return chunks


def _normalize_racing_dashboard_url(url: str | None) -> str | None:
    """
    Normalize a GitHub Pages racing dashboard URL so Telegram buttons never hit 404:
    - Redirects legacy `/AutoStockScreener/racing...` (where Pages only serves stocks `docs/`)
      to `/{RACING_PAGES_REPO}/racing/...` (default `FootballAnalyzer`).
    - Ensures path ends with `/index.html` (avoiding bare `/racing` directory redirects).
    """
    if not url or not str(url).strip():
        return None
    raw = str(url).strip()
    parts = urlsplit(raw)
    path = parts.path or "/"
    pages_repo = (os.environ.get("RACING_PAGES_REPO") or "FootballAnalyzer").strip().strip("/")
    if parts.netloc.lower().endswith(".github.io") and pages_repo:
        path = re.sub(r"^/AutoStockScreener(?=/racing(?:/|$))", f"/{pages_repo}", path, flags=re.IGNORECASE)
    if path.endswith("/racing"):
        path = f"{path}/index.html"
    elif path.endswith("/"):
        path = f"{path}index.html"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def _build_review_dashboard_url(url: str | None, tab: str = "review") -> str | None:
    """
    Build a reliable GitHub Pages URL for the Post-Race Review tab:
    normalizes path to `.../racing/index.html`, preserves query params (e.g. `r=<run_id>`),
    adds `tab=review` (survives redirects / Telegram in-app browser), and sets `#review`.
    """
    norm = _normalize_racing_dashboard_url(url)
    if not norm:
        return None
    parts = urlsplit(norm)
    q_pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "tab"]
    q_pairs.append(("tab", tab))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q_pairs), tab))


def _append_url_hash(url: str | None, fragment: str) -> str | None:
    if not url:
        return None
    if fragment == "review":
        return _build_review_dashboard_url(url, tab="review")
    base = url.split("#", 1)[0]
    return f"{base}#{fragment}"


def _parse_iso_date(date_str: Any) -> date | None:
    s = str(date_str or "").strip()[:10]
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def build_racing_telegram_messages(
    dashboard_url: str | None = None,
    include_review_snippet: bool = True,
    now_hkt: datetime | None = None,
    racecard_override: dict[str, Any] | None = None,
) -> list[str]:
    racecard = racecard_override if racecard_override is not None else load_racecard()
    now_dt = now_hkt.astimezone(HKT) if now_hkt is not None else datetime.now(HKT)
    today_hkt = now_dt.date()
    raw_races = racecard.get("races") or []
    m_date = str((racecard.get("meeting") or {}).get("date") or "").strip()[:10]
    m_dt = _parse_iso_date(m_date)
    if not raw_races:
        print("⏭️ 排位表為空（0 場），跳過發送賽馬排位簡報。")
        return []
    if m_dt is None:
        print(f"⏭️ 排位表缺少有效賽日（date={m_date!r}），跳過發送賽馬排位簡報。")
        return []
    if m_dt < today_hkt:
        print(
            f"⏭️ 排位表賽日 {m_date} 已過期（早於今日 {today_hkt.isoformat()} HKT），"
            "跳過發送舊賽日簡報。"
        )
        return []

    results = load_recent_results()
    cached_wt = load_weather_track_cache()
    wt_arg = cached_wt if (cached_wt and cached_wt.get("meeting_date") == m_date) else None
    analyzed = analyze_full_meeting(racecard, results, weather_track=wt_arg)
    cached_odds = load_live_odds_cache()
    if cached_odds and cached_odds.get("date") == m_date:
        analyzed = enrich_meeting_with_live_odds(analyzed, cached_odds)
    races = analyzed.get("races", [])
    if not races:
        print("⏭️ 分析後無有效場次（0 場），跳過發送賽馬排位簡報。")
        return []

    rev_data = load_post_race_review()
    attach_review_insights_to_meeting(analyzed, rev_data)
    review_insights = analyzed.get("review_insights") or build_review_insights_index(rev_data)
    ev_buckets_idx = review_insights.get("ev_buckets") or {}

    m = analyzed.get("meeting", {})
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    norm_dash_url = _normalize_racing_dashboard_url(dashboard_url)

    lines: list[str] = [
        f"🏇 <b>HKJC 香港賽馬量化排位簡報</b>",
        f"📅 賽日：<b>{_esc(m.get('date'))} {_esc(m.get('weekday'))} · {_esc(m.get('venue'))}</b>（共 {len(races)} 場）",
        f"🕒 更新：<code>{_esc(now_hkt)}</code>",
    ]
    if norm_dash_url:
        lines.append(f"📱 <a href=\"{_esc(norm_dash_url)}\">打開手機版香港賽馬 Dashboard（睇天氣賽道／步速圖／算 EV）</a>")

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
            w_cls = classify_hko_warnings(w_info["active_warnings"])
            wet_names = "、".join(x["name"] for x in w_cls["wet_warnings"] if x.get("name"))
            wind_names = "、".join(x["name"] for x in w_cls["wind_warnings"] if x.get("name"))
            if wet_names:
                lines.append(f"⚠️ <b>暴雨／風暴警告</b>：{_esc(wet_names)}（變化地／大雨變數）")
            if wind_names:
                lines.append(f"💨 <b>強風提示</b>：{_esc(wind_names)}（吹強風／留意直路風向，不屬變化地）")
        if trk_parts:
            lines.append(f"🌿 <b>賽道</b>：{_esc(' ｜ '.join(trk_parts))}")
        if t_info.get("rain_alert"):
            lines.append(f"🌧️ <i>{_esc(t_info['rain_alert'])}</i>")

    scr_summ = analyzed.get("scratched_summary") or {}
    if scr_summ.get("total_scratched"):
        scr_parts = [
            f"R{rno} #{','.join(str(x) for x in nos)}"
            for rno, nos in sorted((scr_summ.get("by_race") or {}).items(), key=lambda kv: int(kv[0]))
            if nos
        ]
        if scr_parts:
            lines.append("")
            lines.append(
                f"🚫 <b>退出馬同步（已剔除並重算機率）</b>：{_esc(' ｜ '.join(scr_parts))}"
            )
            if scr_summ.get("needs_review_races"):
                nr_s = "、".join(f"R{x}" for x in scr_summ["needs_review_races"])
                lines.append(f"⚠️ <b>原重心膽退出需重審</b>：{_esc(nr_s)}（請勿沿用舊飛）")

    live_summ = analyzed.get("live_odds_summary") or {}
    live_picks = live_summ.get("value_picks") or []
    if live_summ.get("available") and live_picks:
        lines.append("")
        lines.append(f"<b>💎 馬會實盤 35/65 融合值博馬（已抓 {live_summ.get('open_races', 0)} 場即時獨贏）</b>")
        for idx, vp in enumerate(live_picks[:4], 1):
            pla_s = f" / 位置 @{vp['place_odds']:.1f}" if vp.get("place_odds") else ""
            drop_s = f" 🔥落飛-{vp['odds_drop_value']:.0f}%" if vp.get("odds_drop_value") else ""
            ev_bkt_info = ev_buckets_idx.get(_find_ev_bucket_key(float(vp.get("ev") or 0.0))) or {}
            ev_hist_s = f" ｜ 📊 {_esc(ev_bkt_info['compact_text'])}" if ev_bkt_info.get("compact_text") else ""
            lines.append(
                f"{idx}. <b>R{vp['race_no']} #{vp['horse_no']} {_esc(vp['horse_name'])}</b> "
                f"獨贏 @{vp['win_odds']:.1f}{pla_s} ｜ <b>EV +{vp['ev']*100:.1f}%</b> ｜ 凱利 {vp['kelly_pct']:.1f}%{drop_s}{ev_hist_s}"
            )

    lines.append("")
    best_bets = analyzed.get("best_bets", [])[:3]
    if best_bets:
        lines.append("<b>🔥 全日 Top 3 重心場次</b>")
        for idx, b in enumerate(best_bets, 1):
            review_tag = " ⚠️原膽退出需重審" if b.get("needs_review") else ""
            gate_tag = (
                f" 🚫OVERBET_NO_EDGE"
                if b.get("gate_status") == "OVERBET_NO_EDGE"
                else (" ⚠️多項降級風險" if b.get("gate_status") == "DOWNGRADED_MULTI_RISK" else "")
            )
            tier_code = b.get("review_tier") or "C"
            tier_hist = b.get("tier_history") or {}
            tier_hist_s = f" ｜ 📊 {tier_code}級 {_esc(tier_hist.get('compact_text', ''))}" if tier_hist.get("compact_text") else ""
            soft_adv = b.get("soft_risk_advisory") or {}
            soft_adv_note = (
                f"\n   {_esc(soft_adv['badge_text'])}"
                if soft_adv.get("triggered") and soft_adv.get("badge_text")
                else ""
            )
            leg_note = f"\n   🔄 {_esc(b['legs_replacement_note'])}" if b.get("legs_replacement_note") else ""
            lines.append(
                f"{idx}. <b>R{b['race_no']} {_esc(b['race_name'])}</b> ({_esc(b['post_time'])} HKT, {b['distance']}m, {_esc(b.get('competitiveness', ''))}){review_tag}{gate_tag}\n"
                f"   🛡️ 重心膽：<b>#{b['horse_no']} {_esc(b['horse_name'])}</b> "
                f"(獨贏 {b['win_prob']*100:.0f}% / 位置 {b['place_prob']*100:.0f}% / 公平 {b['fair_win_odds']}){tier_hist_s}{soft_adv_note}\n"
                f"   🎯 {_esc(b['legs_str'])}{leg_note}"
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
        scr_nos = r.get("scratched_nos") or []
        scr_note = f" ｜ 🚫退出#{','.join(str(x) for x in scr_nos)}" if scr_nos else ""
        review_prefix = "⚠️原膽退出需重審｜候補 " if rec.get("needs_review") else ""
        soft_r = rec.get("soft_risk_advisory") or {}
        soft_r_tag = f" ｜ ⚠️軟性風控({'+'.join(soft_r.get('active_codes') or [])}:避重注獨贏)" if soft_r.get("triggered") else ""
        leg_rep = f"\n  🔄 {_esc(rec['legs_replacement_note'])}" if rec.get("legs_replacement_note") else ""
        lines.append(
            f"• <b>R{r['race_no']}</b> ({_esc(r['post_time'])}, {r['distance']}m{going_note}, {_esc(r['pace']['type'])}{comp_str}{scr_note})\n"
            f"  🛡️ {review_prefix}<b>#{bk['horse_no']} {_esc(bk['horse_name'])}</b> ({bk['win_prob']*100:.0f}%){dk_str}{_esc(soft_r_tag)}\n"
            f"  🎯 {_esc(rec.get('banker_legs_str', ''))}{qp_str}{leg_rep}"
        )

    if include_review_snippet:
        rev = rev_data
        if rev and rev.get("has_settled_reviews"):
            latest_day = (rev.get("daily_reviews") or [None])[0]
            cum = rev.get("cumulative") or {}
            if latest_day:
                ds = latest_day.get("summary") or {}
                lines.append("")
                lines.append(
                    f"<b>📋 賽後檢討速報</b>（最近結算：{_esc(latest_day.get('date'))} {_esc(latest_day.get('venue'))}）"
                )
                lines.append(
                    f"• 上賽日：獨贏 {ds.get('banker_wins', 0)}/{latest_day.get('races_settled', 0)} ｜ "
                    f"位置 {ds.get('banker_places', 0)}/{latest_day.get('races_settled', 0)} ｜ "
                    f"入Q {ds.get('banker_3legs_q_hits', 0)} ｜ 位置Q {ds.get('banker_3legs_qp_hits', 0)}"
                )
                lines.append(
                    f"• 累計（{cum.get('meetings_settled', 0)}賽日/{cum.get('races_settled', 0)}場）："
                    f"位置 {cum.get('banker_place_rate', 0)*100:.1f}% ｜ "
                    f"值博平注 ROI {cum.get('flat_roi_pct', 0):+.1f}% ｜ 1/4凱利 {cum.get('kelly_roi_pct', 0):+.1f}%"
                )

    lines.append("")
    lines.append("<i>⚠️ 數據模型僅供分析參考，臨場請配合馬會獨贏賠率與閘前動態理性參與。</i>")

    return _chunk_telegram_lines(lines)


def build_post_race_review_messages(
    dashboard_url: str | None = None,
    review_date: str | None = None,
    review_data: dict[str, Any] | None = None,
) -> list[str]:
    """Build Telegram HTML summary messages for a settled post-race review day."""
    rev = review_data if review_data is not None else load_post_race_review()
    if rev is None:
        rev = build_and_save_post_race_review()
    if not rev or not rev.get("has_settled_reviews"):
        return []

    daily_list = rev.get("daily_reviews") or []
    if review_date:
        target = next((d for d in daily_list if d.get("date") == review_date), None)
    else:
        target = daily_list[0] if daily_list else None
    if not target:
        return []

    ds = target.get("summary") or {}
    cum = rev.get("cumulative") or {}
    n_races = int(target.get("races_settled") or 0)
    review_url = _build_review_dashboard_url(dashboard_url)
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    going_s = f" · {target['going']}" if target.get("going") else ""

    lines: list[str] = [
        "📋 <b>HKJC 賽後檢討報告（完場結算）</b>",
        f"📅 賽日：<b>{_esc(target.get('date'))} {_esc(target.get('weekday'))} · {_esc(target.get('venue'))}</b>"
        f"（已結算 {n_races}/{target.get('races_total', n_races)} 場{_esc(going_s)}）",
        f"🕒 結算：<code>{_esc(now_hkt)}</code>",
    ]
    if review_url:
        lines.append(f"📱 <a href=\"{_esc(review_url)}\">打開手機版「賽後檢討」分頁查看逐場明細</a>")

    lines.append("")
    lines.append("<b>🎯 本日命中率與回報</b>")
    lines.append(
        f"• 重心膽：獨贏 <b>{ds.get('banker_wins', 0)}/{n_races}</b> ({ds.get('banker_win_rate', 0)*100:.1f}%) ｜ "
        f"位置 <b>{ds.get('banker_places', 0)}/{n_races}</b> ({ds.get('banker_place_rate', 0)*100:.1f}%)"
    )
    lines.append(
        f"• 組合命中：前三含頭馬 <b>{ds.get('top3_winner_hits', 0)}/{n_races}</b> ({ds.get('top3_winner_rate', 0)*100:.1f}%) ｜ "
        f"膽拖入Q <b>{ds.get('banker_3legs_q_hits', 0)}/{n_races}</b> ({ds.get('banker_3legs_q_rate', 0)*100:.1f}%) ｜ "
        f"位置Q <b>{ds.get('banker_3legs_qp_hits', 0)}/{n_races}</b> ({ds.get('banker_3legs_qp_rate', 0)*100:.1f}%)"
    )
    if ds.get("value_bets", 0) > 0:
        lines.append(
            f"• 值博注單（{ds['value_bets']} 注中 {ds.get('value_wins', 0)} 場）："
            f"平注 <b>{ds.get('flat_profit', 0):+.2f}u</b> (ROI <b>{ds.get('flat_roi_pct', 0):+.1f}%</b>) ｜ "
            f"1/4 凱利 <b>{ds.get('kelly_roi_pct', 0):+.1f}%</b>"
        )
    lines.append(
        f"• 重心膽平注獨贏：<b>{ds.get('banker_flat_profit', 0):+.2f}u</b> "
        f"(ROI <b>{ds.get('banker_flat_roi_pct', 0):+.1f}%</b>)"
    )

    # Highlight winning value picks if any
    win_vbs = [vb for vb in (target.get("value_bets") or []) if vb.get("won")]
    if win_vbs:
        lines.append("")
        lines.append("<b>💎 本日命中值博馬</b>")
        for vb in win_vbs[:5]:
            lines.append(
                f"• <b>R{vb['race_no']} #{vb['horse_no']} {_esc(vb['horse_name'])}</b> "
                f"@{vb['official_odds']:.1f}（EV {vb['ev']*100:+.1f}%）→ <b>+{vb['flat_profit']:.2f}u</b>"
            )

    # Per-race concise breakdown
    races_list = target.get("races") or []
    if races_list:
        lines.append("")
        lines.append("<b>🏇 本日逐場比對</b>")
        for r in races_list:
            bk = r.get("banker") or {}
            hits = r.get("hits") or {}
            badges: list[str] = []
            if hits.get("banker_win"):
                badges.append("🏆獨贏")
            elif hits.get("banker_place"):
                badges.append("✅位置")
            if hits.get("banker_3legs_q"):
                badges.append("🎯入Q")
            elif hits.get("banker_3legs_qp"):
                badges.append("🎯位Q")
            badge_str = " ".join(badges) if badges else "—"
            pla_s = f"第{bk['actual_place']}名" if bk.get("actual_place") else "未入位"
            odd_s = f" @{bk['official_odds']:.1f}" if bk.get("official_odds") else ""
            hl = r.get("hot_banker_loss") or {}
            cause_s = f" [{','.join(hl['causes'])}]" if hl.get("causes") else ""
            lines.append(
                f"• <b>R{r['race_no']}</b> [{_esc(r.get('tier', 'C'))}] "
                f"#{bk.get('horse_no', '-')} {_esc(bk.get('horse_name', '-'))}{odd_s} → {pla_s} ｜ {badge_str}{_esc(cause_s)}"
            )

    day_losses = [x for x in (target.get("hot_banker_loss_breakdown") or []) if x.get("win_losses", 0) > 0]
    if day_losses:
        dl_parts = [f"{x['code']}:{x['win_losses']}場(位失{x['place_losses']})" for x in day_losses]
        lines.append(f"• 本日熱膽敗因：{_esc(' ｜ '.join(dl_parts))}")

    # Cumulative metrics + Tier / EV breakdown
    lines.append("")
    lines.append(
        f"<b>📊 累計戰績（{cum.get('meetings_settled', 0)} 個賽日 / {cum.get('races_settled', 0)} 場）</b>"
    )
    lines.append(
        f"• 命中率：獨贏 {cum.get('banker_win_rate', 0)*100:.1f}% ｜ 位置 {cum.get('banker_place_rate', 0)*100:.1f}% ｜ "
        f"入Q {cum.get('banker_3legs_q_rate', 0)*100:.1f}% ｜ 位置Q {cum.get('banker_3legs_qp_rate', 0)*100:.1f}%"
    )
    lines.append(
        f"• 值博總計（{cum.get('value_bets', 0)} 注）：平注 <b>{cum.get('flat_profit', 0):+.2f}u</b> "
        f"(ROI <b>{cum.get('flat_roi_pct', 0):+.1f}%</b>) ｜ "
        f"1/4 凱利期末 <b>{cum.get('kelly_final_bankroll', 100.0):.1f}</b> "
        f"(ROI <b>{cum.get('kelly_roi_pct', 0):+.1f}%</b>, 回撤 {cum.get('kelly_max_drawdown_pct', 0):.1f}%)"
    )

    active_tiers = [t for t in (rev.get("tier_breakdown") or []) if t.get("races", 0) > 0]
    if active_tiers:
        t_parts = [
            f"{t['tier']}級({t['races']}場): 位{t['banker_place_rate']*100:.0f}%/膽ROI {t['banker_flat_roi_pct']:+.0f}%"
            for t in active_tiers
        ]
        lines.append(f"• 評級表現：{_esc(' ｜ '.join(t_parts))}")

    pos_evs = [
        e for e in (rev.get("ev_breakdown") or [])
        if e.get("count", 0) > 0 and e.get("key") in ("mid", "high", "ultra")
    ]
    if pos_evs:
        e_parts = [
            f"{e['bucket']}({e['count']}注): 勝{e['actual_win_pct']:.0f}%/ROI {e['flat_roi_pct']:+.0f}%"
            for e in pos_evs
        ]
        lines.append(f"• 正EV表現：{_esc(' ｜ '.join(e_parts))}")

    cum_losses = [x for x in (rev.get("hot_banker_loss_breakdown") or []) if x.get("win_losses", 0) > 0]
    if cum_losses:
        cl_parts = [f"{x['code']}:{x['win_losses']}場({x['share_pct']:.0f}%)" for x in cum_losses]
        lines.append(f"• 累計熱膽敗因：{_esc(' ｜ '.join(cl_parts))}")

    lines.append("")
    lines.append("<i>📌 所有賽後檢討均以賽前鎖定預測快照對照官方賽果結算，絕不事後覆蓋。</i>")
    return _chunk_telegram_lines(lines)


def send_telegram_messages(
    messages: list[str],
    bot_token: str,
    chat_id: str,
    dashboard_url: str | None = None,
    button_text: str = "🏇 打開手機版香港賽馬 Dashboard",
) -> bool:
    if requests is None:
        print("Telegram send failed: Python 'requests' package is not installed.", file=sys.stderr)
        return False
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
                    [{"text": button_text, "url": dashboard_url}]
                ]
            }
        try:
            resp = requests.post(url, json=payload, timeout=20)
        except Exception as exc:
            print(f"Telegram send exception on chunk {idx + 1}/{len(messages)}: {exc}", file=sys.stderr)
            all_ok = False
            continue
        if resp.status_code != 200:
            print(f"Telegram send failed ({resp.status_code}): {resp.text}", file=sys.stderr)
            all_ok = False
            continue
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("ok") is False:
                print(f"Telegram API error (ok=false): {body}", file=sys.stderr)
                all_ok = False
        except Exception:
            pass
    return all_ok


def main() -> None:
    parser = argparse.ArgumentParser(description="Send HKJC Racing briefing / post-race review to Telegram")
    parser.add_argument("--dashboard-url", default=os.environ.get("DASHBOARD_URL", ""), help="Mobile Racing URL")
    parser.add_argument(
        "--mode",
        choices=("briefing", "review", "both"),
        default="briefing",
        help="Message mode: pre-race briefing, post-race review, or both",
    )
    parser.add_argument("--review-date", "--date", dest="review_date", default="", help="Specific settled meeting date (YYYY-MM-DD) for review")
    parser.add_argument("--force-review", action="store_true", help="Send review even if already notified")
    parser.add_argument("--dry-run", action="store_true", help="Print without sending")
    args = parser.parse_args()

    url = args.dashboard_url.strip() or None
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if args.mode in ("briefing", "both"):
        msgs = build_racing_telegram_messages(dashboard_url=url)
        if not msgs:
            print("目前未有可推送的賽馬排位資料。")
        elif args.dry_run:
            for i, m in enumerate(msgs, 1):
                print(f"--- RACING BRIEFING MSG {i} ({len(m)} chars) ---")
                print(m)
        elif not token or not chat_id:
            print("未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，跳過發送賽前簡報。")
        else:
            ok = send_telegram_messages(msgs, token, chat_id, dashboard_url=_normalize_racing_dashboard_url(url))
            if not ok:
                sys.exit(1)
            print(f"已成功發送 {len(msgs)} 則香港賽馬 Telegram 簡報。")

    if args.mode in ("review", "both"):
        requested_date = args.review_date.strip()
        rev = load_post_race_review()
        has_requested = bool(
            requested_date
            and isinstance(rev, dict)
            and any(d.get("date") == requested_date for d in (rev.get("daily_reviews") or []))
        )
        need_compute = (not isinstance(rev, dict)) or (bool(requested_date) and not has_requested)
        if need_compute:
            if args.dry_run:
                # Strict read-only dry-run: evaluate in-memory without modifying snapshots or JSON files
                merged_res = _merge_result_rows(load_recent_results(), load_archived_race_results())
                rev = evaluate_post_race_review(
                    snapshots=load_all_prediction_snapshots(),
                    recent_results=merged_res,
                    archived_scratched=load_archived_scratched_by_date(),
                )
            else:
                rev = build_and_save_post_race_review()

        target_date = requested_date or (rev.get("latest_settled_date") or "")
        daily_list = rev.get("daily_reviews") or []
        target_day = (
            next((d for d in daily_list if d.get("date") == target_date), None)
            if target_date
            else (daily_list[0] if daily_list else None)
        )
        review_msgs = build_post_race_review_messages(
            dashboard_url=url,
            review_date=target_date or None,
            review_data=rev,
        )
        if not review_msgs:
            print("目前未有已結算的賽後檢討報告可供推送。")
            return

        if args.dry_run:
            for i, m in enumerate(review_msgs, 1):
                print(f"--- POST-RACE REVIEW MSG {i} ({len(m)} chars) ---")
                print(m)
            return

        races_settled = int((target_day or {}).get("races_settled") or 0)
        races_total = int((target_day or {}).get("races_total") or 0)
        races_pending = int((target_day or {}).get("races_pending") or max(0, races_total - races_settled))
        if target_date and races_pending > 0 and not args.force_review:
            print(
                f"賽日 {target_date} 目前僅結算 {races_settled}/{races_total} 場（尚有 {races_pending} 場未完場），"
                "暫緩推送 Telegram 檢討報告以避免不完整早推鎖死（可用 --force-review 強制發送）。"
            )
            return

        if target_date and not args.force_review and is_review_already_notified(
            target_date,
            races_settled=races_settled,
            races_total=races_total,
        ):
            print(f"賽日 {target_date} 的賽後檢討已推送過，略過重複發送（可用 --force-review 強制重發）。")
            return

        if not token or not chat_id:
            print("未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，跳過發送賽後檢討。")
            return

        ok = send_telegram_messages(
            review_msgs,
            token,
            chat_id,
            dashboard_url=_build_review_dashboard_url(url),
            button_text="📋 打開手機版賽後檢討分頁",
        )
        if not ok:
            sys.exit(1)
        if target_date:
            mark_review_notified_date(
                target_date,
                races_settled=races_settled,
                races_total=races_total,
            )
        print(f"已成功發送 {len(review_msgs)} 則香港賽馬完場檢討摘要（{target_date}）。")


if __name__ == "__main__":
    main()
