"""Build a self-contained static mobile Web Dashboard for GitHub Pages."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from backtester import run_walkforward_backtest
from config import DEFAULT_SETTINGS, LEAGUES, STATIC_DIR
from data_fetcher import load_fixtures, load_league_matches, load_meta, refresh_all_data
from lineup_updater import (
    ensure_pre_lineup_baseline,
    make_fixture_key,
    update_snapshot_with_lineups,
)
from models import LeagueAnalyzer
from team_names_zh import TEAM_ZH

HKT = timezone(timedelta(hours=8))

PWA_MANIFEST = {
    "name": "Football Quant Analyzer",
    "short_name": "FootballQuant",
    "description": "足球自動分析與回測系統 — Elo + Dixon-Coles Poisson + ML + 規則評分",
    "start_url": "./",
    "display": "standalone",
    "background_color": "#0b1120",
    "theme_color": "#0b1120",
    "icons": [
        {
            "src": "icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
}

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#10b981"/>
      <stop offset="100%" stop-color="#0ea5e9"/>
    </linearGradient>
  </defs>
  <rect width="128" height="128" rx="28" fill="url(#g)"/>
  <circle cx="64" cy="64" r="36" fill="none" stroke="#04131c" stroke-width="7"/>
  <polygon points="64,42 82,55 75,77 53,77 46,55" fill="#04131c"/>
</svg>
"""


def build_snapshot(include_backtests: bool = True) -> dict[str, Any]:
    """Compute complete static snapshot JSON for serverless mobile browsing."""
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    meta = load_meta()
    raw_fixtures = load_fixtures()
    upcoming_teams_by_lg: dict[str, set[str]] = {}
    for fx in raw_fixtures:
        lg_k = fx.get("league", "")
        if lg_k:
            upcoming_teams_by_lg.setdefault(lg_k, set()).update(
                [fx.get("home_team", ""), fx.get("away_team", "")]
            )
    analyzers: dict[str, LeagueAnalyzer] = {}

    leagues_status: list[dict[str, Any]] = []
    rankings_by_league: dict[str, list[dict[str, Any]]] = {}
    sim_models: dict[str, dict[str, Any]] = {}
    backtests: dict[str, dict[str, Any]] = {}

    for code, info in LEAGUES.items():
        df = load_league_matches(code)
        if df.empty:
            leagues_status.append({**info, "matches": 0, "seasons": [], "latest_match_date": None, "ready": False})
            continue

        analyzer = LeagueAnalyzer(code, df)
        analyzers[code] = analyzer

        seasons = sorted(df["Season"].astype(str).unique().tolist(), reverse=True)
        latest_dt = df["Date"].max().strftime("%Y-%m-%d")
        leagues_status.append(
            {
                **info,
                "matches": int(len(df)),
                "seasons": seasons,
                "latest_match_date": latest_dt,
                "ready": True,
            }
        )
        rankings = analyzer.get_team_rankings()
        # For domestic cups that inherit parent leagues (e.g. FA/EFL), keep top 50 active teams in rankings/sim_models so mobile JSON stays fast
        if info.get("parent_leagues") and len(rankings) > 50:
            own_df = load_league_matches(code, include_parents=False)
            own_teams = set(own_df["HomeTeam"].unique()) | set(own_df["AwayTeam"].unique()) if not own_df.empty else set()
            up_teams = upcoming_teams_by_lg.get(code, set())
            # Keep top 46 Elo teams (E0+E1/I1) + upcoming cup teams + recent cup teams in top 80
            top_set = {r["team"] for r in rankings[:46]} | up_teams | (own_teams & {r["team"] for r in rankings[:80]})
            rankings = [r for r in rankings if r["team"] in top_set]
            for idx_r, r_item in enumerate(rankings, start=1):
                r_item["rank"] = idx_r
        rankings_by_league[code] = rankings

        # Export compact model params so the phone browser can simulate ANY matchup & custom odds offline
        active_teams = [r["team"] for r in rankings]
        team_details: dict[str, Any] = {}
        for t in active_teams:
            ts = analyzer.tracker.get_team_summary(t)
            team_details[t] = {
                "elo": round(analyzer.elo.get(t), 1),
                "att": round(analyzer.poisson.attack.get(t, 1.0), 4),
                "def": round(analyzer.poisson.defense.get(t, 1.0), 4),
                "form5": ts["form5"],
                "recent5_matches": ts["recent5_matches"],
                "ppg5": ts["ppg5"],
                "gf5": ts["gf5"],
                "ga5": ts["ga5"],
                "sot_ratio5": ts["sot_ratio5"],
                "home_ppg": ts["home_ppg"],
                "away_ppg": ts["away_ppg"],
                "cf": round(analyzer.corners.cf.get(t, 1.0), 4) if analyzer.corners.is_fitted else None,
                "ca": round(analyzer.corners.ca.get(t, 1.0), 4) if analyzer.corners.is_fitted else None,
                "cf5": ts["cf5"],
                "ca5": ts["ca5"],
                "co95_rate10": ts["co95_rate10"],
                "ht_att": round(analyzer.halftime.attack.get(t, 1.0), 4) if analyzer.halftime.is_fitted else None,
                "ht_def": round(analyzer.halftime.defense.get(t, 1.0), 4) if analyzer.halftime.is_fitted else None,
                "ht_gf5": ts.get("ht_gf5"),
                "ht_ga5": ts.get("ht_ga5"),
                "ht_o05_rate10": ts.get("ht_o05_rate10"),
                "ht_o15_rate10": ts.get("ht_o15_rate10"),
                "ht_goal_share": ts.get("ht_goal_share"),
            }

        # Compact H2H map for active teams
        h2h_map: dict[str, list[dict[str, Any]]] = {}
        active_set = set(active_teams)
        for pair, recs in analyzer.tracker.h2h.items():
            if pair[0] in active_set and pair[1] in active_set:
                h2h_map[f"{pair[0]}|||{pair[1]}"] = list(reversed(recs[-5:]))

        sim_models[code] = {
            "avg_home_goals": round(analyzer.poisson.avg_home_goals, 4),
            "avg_away_goals": round(analyzer.poisson.avg_away_goals, 4),
            "rho": analyzer.poisson.rho,
            "elo_home_adv": analyzer.elo.home_adv,
            "corners_available": analyzer.corners.is_fitted,
            "avg_home_corners": round(analyzer.corners.avg_home_corners, 4) if analyzer.corners.is_fitted else None,
            "avg_away_corners": round(analyzer.corners.avg_away_corners, 4) if analyzer.corners.is_fitted else None,
            "corner_r": analyzer.corners.dispersion_r,
            "ht_fitted": analyzer.halftime.is_fitted,
            "avg_ht_home_goals": round(analyzer.halftime.avg_ht_home_goals, 4) if analyzer.halftime.is_fitted else None,
            "avg_ht_away_goals": round(analyzer.halftime.avg_ht_away_goals, 4) if analyzer.halftime.is_fitted else None,
            "ht_rho": analyzer.halftime.rho,
            "teams": team_details,
            "h2h": h2h_map,
        }

        # Skip duplicating parent-league backtests inside cups
        if include_backtests and not info.get("parent_leagues"):
            for mkt in ("1X2", "OU25", "AH"):
                bt = run_walkforward_backtest(
                    df=df,
                    market=mkt,
                    min_ev=0.04,
                    min_odds=1.45,
                    max_odds=4.20,
                    staking="flat",
                )
                if bt.get("ok"):
                    # Keep recent 60 bets to keep JSON compact for mobile loading
                    bt["recent_bets"] = bt.get("recent_bets", [])[:60]
                    bt["league"] = code
                    bt["league_zh"] = info["name_zh"]
                    backtests[f"{code}_{mkt}"] = bt

    # Enrich upcoming fixtures
    enriched_fixtures: list[dict[str, Any]] = []
    for fx in raw_fixtures:
        lg = fx.get("league", "")
        analyzer = analyzers.get(lg)
        if analyzer is None:
            continue
        an = analyzer.analyze_match(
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
            match_date=fx.get("date"),
        )
        item_obj = {
            "league": lg,
            "league_zh": LEAGUES.get(lg, {}).get("name_zh", lg),
            "gender": fx.get("gender") or "male",
            "date": fx.get("date", ""),
            "time": fx.get("time", ""),
            "source": fx.get("source", ""),
            "odds": {
                "H": fx.get("odds_h"),
                "D": fx.get("odds_d"),
                "A": fx.get("odds_a"),
                "OU_LINE": fx.get("ou_line"),
                "O25": fx.get("odds_o25"),
                "U25": fx.get("odds_u25"),
                "AH_LINE": fx.get("ah_line"),
                "AHH": fx.get("odds_ahh"),
                "AHA": fx.get("odds_aha"),
                "CORNER_LINE": fx.get("corner_line"),
                "CO": fx.get("odds_co"),
                "CU": fx.get("odds_cu"),
                "HT_H": fx.get("odds_ht_h"),
                "HT_D": fx.get("odds_ht_d"),
                "HT_A": fx.get("odds_ht_a"),
                "HT_OU_LINE": fx.get("ht_ou_line"),
                "HT_O": fx.get("odds_ht_o"),
                "HT_U": fx.get("odds_ht_u"),
            },
            "analysis": an,
        }
        ensure_pre_lineup_baseline(item_obj, now_hkt)
        enriched_fixtures.append(item_obj)

    enriched_fixtures.sort(
        key=lambda x: (
            1 if x["analysis"]["best_value_bet"] is not None else 0,
            x["analysis"]["best_value_bet"]["ev"]
            if x["analysis"]["best_value_bet"] is not None
            else -1.0,
            x["analysis"]["rules"]["signal_score"],
        ),
        reverse=True,
    )

    return {
        "mode": "static",
        "generated_at_hkt": now_hkt,
        "lineup_updated_at_hkt": None,
        "lineup_confirmed_count": 0,
        "team_zh": TEAM_ZH,
        "risk_settings": {
            "draw_odds_min": DEFAULT_SETTINGS["draw_odds_min"],
            "draw_odds_max": DEFAULT_SETTINGS["draw_odds_max"],
            "longshot_odds_threshold": DEFAULT_SETTINGS["longshot_odds_threshold"],
            "prob_gap_warning_threshold": DEFAULT_SETTINGS["prob_gap_warning_threshold"],
            "extreme_ev_warning_threshold": DEFAULT_SETTINGS["extreme_ev_warning_threshold"],
            "parlay_anchor_min_prob": DEFAULT_SETTINGS["parlay_anchor_min_prob"],
            "parlay_anchor_min_ev": DEFAULT_SETTINGS["parlay_anchor_min_ev"],
            "parlay_anchor_max_odds": DEFAULT_SETTINGS["parlay_anchor_max_odds"],
            "high_odds_kelly_threshold": DEFAULT_SETTINGS["high_odds_kelly_threshold"],
            "high_odds_kelly_discount": DEFAULT_SETTINGS["high_odds_kelly_discount"],
            "high_odds_max_stake_pct": DEFAULT_SETTINGS["high_odds_max_stake_pct"],
            "extreme_warn_max_stake_pct": DEFAULT_SETTINGS["extreme_warn_max_stake_pct"],
            "mismatch_elo_gap": DEFAULT_SETTINGS["mismatch_elo_gap"],
            "mismatch_xg_gap": DEFAULT_SETTINGS["mismatch_xg_gap"],
        },
        "status": {
            "ok": True,
            "updated_at": now_hkt,
            "fixtures_count": len(enriched_fixtures),
            "errors": meta.get("errors", []),
            "leagues": leagues_status,
            "team_zh": TEAM_ZH,
        },
        "fixtures": enriched_fixtures,
        "rankings": rankings_by_league,
        "sim_models": sim_models,
        "backtests": backtests,
    }


def export_static_site(
    output_dir: Path,
    refresh: bool = False,
    check_lineups: bool = True,
    lineup_window_minutes: int = 90,
) -> dict[str, Any]:
    if refresh:
        print("正在下載全部 16 項聯賽及盃賽最新歷史戰績與賽程...")
        refresh_all_data()

    output_dir.mkdir(parents=True, exist_ok=True)
    static_out = output_dir / "static"
    data_out = output_dir / "data"
    static_out.mkdir(parents=True, exist_ok=True)
    data_out.mkdir(parents=True, exist_ok=True)

    # Preserve existing pre_lineup baselines if snapshot.json already exists
    snap_path = data_out / "snapshot.json"
    prev_pre_map: dict[str, dict[str, Any]] = {}
    if snap_path.exists():
        try:
            old_snap = json.loads(snap_path.read_text(encoding="utf-8"))
            for old_item in old_snap.get("fixtures") or []:
                lm = old_item.get("lineup_meta") or {}
                if isinstance(lm.get("pre_lineup"), dict):
                    prev_pre_map[make_fixture_key(old_item)] = lm["pre_lineup"]
        except Exception:
            pass

    # Copy index.html to root of dist/, and styles.css / app.js into dist/static/
    shutil.copy2(STATIC_DIR / "index.html", output_dir / "index.html")
    shutil.copy2(STATIC_DIR / "styles.css", static_out / "styles.css")
    shutil.copy2(STATIC_DIR / "app.js", static_out / "app.js")

    # Write PWA manifest, icon, and .nojekyll (so GitHub Pages skips Jekyll processing)
    (output_dir / "manifest.json").write_text(
        json.dumps(PWA_MANIFEST, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "icon.svg").write_text(ICON_SVG, encoding="utf-8")
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")

    print("正在生成手機版靜態分析與回測資料包 (snapshot.json)...")
    snapshot = build_snapshot(include_backtests=True)

    # Restore preserved pre_lineup baselines from earlier pre-match builds
    if prev_pre_map:
        for item in snapshot.get("fixtures") or []:
            fk = make_fixture_key(item)
            if fk in prev_pre_map and isinstance(item.get("lineup_meta"), dict):
                item["lineup_meta"]["pre_lineup"] = prev_pre_map[fk]

    # Check official starting XIs for any fixtures already inside pre-kickoff window
    if check_lineups:
        try:
            snapshot, lu_sum = update_snapshot_with_lineups(
                snapshot,
                minutes_before=lineup_window_minutes,
                fetch_hkjc=False,  # Daily refresh already fetched HKJC odds
            )
            if lu_sum.get("window_matches", 0) > 0:
                print(
                    f"  - 賽前正選檢查：開波窗內 {lu_sum['window_matches']} 場｜"
                    f"已確認正選 {lu_sum['confirmed_count']} 場｜未確認 {lu_sum['unconfirmed_count']} 場"
                )
        except Exception as exc:
            print(f"  - 賽前正選檢查略過（不影響主快照）：{exc}")

    snap_path.write_text(
        json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    size_kb = snap_path.stat().st_size / 1024.0
    print(
        f"靜態手機版網頁生成完成：{output_dir}\n"
        f"  - snapshot.json 大小：{size_kb:.1f} KB\n"
        f"  - 賽程場數：{len(snapshot['fixtures'])}\n"
        f"  - 已確認正選：{snapshot.get('lineup_confirmed_count', 0)} 場\n"
        f"  - 預跑回測組數：{len(snapshot['backtests'])}"
    )
    return snapshot


def main() -> None:
    parser = argparse.ArgumentParser(description="Build static mobile site for GitHub Pages")
    parser.add_argument("--refresh", action="store_true", help="Fetch latest data before building")
    parser.add_argument("--no-lineups", action="store_true", help="Skip ESPN pre-kickoff lineup check")
    parser.add_argument("--output", default=str(BASE_DIR / "dist"), help="Output directory (default: dist)")
    args = parser.parse_args()
    export_static_site(Path(args.output), refresh=args.refresh, check_lineups=not args.no_lineups)


if __name__ == "__main__":
    main()
