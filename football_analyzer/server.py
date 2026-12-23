"""Local HTTP server & JSON API for Football Auto Analyzer & Backtester."""

from __future__ import annotations

import argparse
import json
import mimetypes
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backtester import run_walkforward_backtest
from config import DEFAULT_SETTINGS, LEAGUES, STATIC_DIR
from data_fetcher import (
    load_fixtures,
    load_league_matches,
    load_meta,
    refresh_all_data,
)
from models import LeagueAnalyzer
from team_names_zh import TEAM_ZH, to_zh


class AnalyzerRegistry:
    """Thread-safe cache of fitted LeagueAnalyzer instances."""

    def __init__(self):
        self._lock = threading.Lock()
        self._analyzers: dict[str, LeagueAnalyzer] = {}

    def clear(self) -> None:
        with self._lock:
            self._analyzers.clear()

    def get(self, league: str) -> LeagueAnalyzer | None:
        if league not in LEAGUES:
            return None
        with self._lock:
            if league in self._analyzers:
                return self._analyzers[league]
        df = load_league_matches(league)
        if df.empty:
            return None
        analyzer = LeagueAnalyzer(league, df)
        with self._lock:
            self._analyzers[league] = analyzer
        return analyzer


REGISTRY = AnalyzerRegistry()


def _parse_opt_float(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if f > 1.0 else None
    except Exception:
        return None


def _parse_opt_line(val: str | None) -> float | None:
    if val is None or val == "" or val == "AUTO":
        return None
    try:
        f = float(val)
        return round(f, 2) if -5.0 <= f <= 5.0 else None
    except Exception:
        return None


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "FootballAnalyzer/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console output clean
        pass

    def _send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        ctype, _ = mimetypes.guess_type(str(path))
        ctype = ctype or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        raw = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            return self._send_file(STATIC_DIR / "index.html")
        if path == "/manifest.json":
            from build_static_site import PWA_MANIFEST
            return self._send_json(PWA_MANIFEST)
        if path == "/icon.svg":
            from build_static_site import ICON_SVG
            raw = ICON_SVG.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            target = (STATIC_DIR / rel).resolve()
            if STATIC_DIR.resolve() not in target.parents:
                return self.send_error(HTTPStatus.FORBIDDEN)
            return self._send_file(target)

        if path == "/api/status":
            return self._handle_status()
        if path == "/api/fixtures":
            return self._handle_fixtures(qs)
        if path == "/api/match_analyze":
            return self._handle_match_analyze(qs)
        if path == "/api/teams":
            return self._handle_teams(qs)

        self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/refresh":
            return self._handle_refresh()
        if path == "/api/backtest":
            return self._handle_backtest()

        self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")

    def _handle_status(self) -> None:
        meta = load_meta()
        leagues_info = []
        for code, info in LEAGUES.items():
            lmeta = meta.get("leagues", {}).get(code, {})
            df = load_league_matches(code)
            matches_n = int(len(df)) if not df.empty else 0
            seasons = (
                sorted(df["Season"].astype(str).unique().tolist(), reverse=True)
                if not df.empty and "Season" in df.columns
                else lmeta.get("seasons", [])
            )
            latest_dt = (
                df["Date"].max().strftime("%Y-%m-%d")
                if not df.empty
                else lmeta.get("latest_match_date")
            )
            leagues_info.append(
                {
                    **info,
                    "matches": matches_n,
                    "seasons": seasons,
                    "latest_match_date": latest_dt,
                    "ready": matches_n > 0,
                }
            )
        fixtures = load_fixtures()
        self._send_json(
            {
                "ok": True,
                "updated_at": meta.get("updated_at"),
                "fixtures_count": len(fixtures),
                "errors": meta.get("errors", []),
                "leagues": leagues_info,
                "team_zh": TEAM_ZH,
            }
        )

    def _handle_refresh(self) -> None:
        body = self._read_json_body()
        leagues = body.get("leagues")
        summary = refresh_all_data(leagues=leagues)
        REGISTRY.clear()
        self._send_json({"ok": True, "summary": summary})

    def _handle_fixtures(self, qs: dict[str, list[str]]) -> None:
        league = (qs.get("league") or ["ALL"])[0]
        min_ev_pct = float((qs.get("min_ev") or ["-100"])[0])
        search = ((qs.get("q") or [""])[0]).strip().lower()
        only_odds = (qs.get("only_odds") or ["0"])[0] == "1"
        parlay_only = (qs.get("parlay_only") or ["0"])[0] == "1"
        draw_min = float((qs.get("draw_min") or [str(DEFAULT_SETTINGS["draw_odds_min"])])[0])
        draw_max = float((qs.get("draw_max") or [str(DEFAULT_SETTINGS["draw_odds_max"])])[0])
        exclude_high_vol = (qs.get("exclude_high_vol") or ["0"])[0] == "1"

        raw_fixtures = load_fixtures(league=league)
        results = []

        for fx in raw_fixtures:
            lg = fx.get("league", "")
            analyzer = REGISTRY.get(lg)
            if analyzer is None:
                continue
            home = fx["home_team"]
            away = fx["away_team"]
            if search and (
                search not in home.lower()
                and search not in away.lower()
                and search not in to_zh(home).lower()
                and search not in to_zh(away).lower()
            ):
                continue
            if only_odds and not (fx.get("odds_h") and fx.get("odds_d") and fx.get("odds_a")):
                continue

            analysis = analyzer.analyze_match(
                home=home,
                away=away,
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
            best_bet = analysis["best_value_bet"]
            best_ev_pct = (best_bet["ev"] * 100.0) if (best_bet and best_bet["ev"] is not None) else -999.0
            if min_ev_pct > -50 and best_ev_pct < min_ev_pct:
                continue
            if parlay_only and not analysis.get("is_parlay_anchor", False):
                continue
            if exclude_high_vol and best_bet:
                is_draw_bet = best_bet.get("market") == "1X2" and best_bet.get("selection") == "D"
                b_odd = best_bet.get("book_odds")
                if best_bet.get("high_odds_draw_or_longshot_warning"):
                    continue
                if is_draw_bet and b_odd is not None and (b_odd < draw_min or b_odd > draw_max):
                    continue

            results.append(
                {
                    "league": lg,
                    "league_zh": LEAGUES.get(lg, {}).get("name_zh", lg),
                    "date": fx.get("date", ""),
                    "time": fx.get("time", ""),
                    "source": fx.get("source", ""),
                    "odds": {
                        "H": fx.get("odds_h"),
                        "D": fx.get("odds_d"),
                        "A": fx.get("odds_a"),
                        "O25": fx.get("odds_o25"),
                        "U25": fx.get("odds_u25"),
                        "AH_LINE": fx.get("ah_line"),
                        "AHH": fx.get("odds_ahh"),
                        "AHA": fx.get("odds_aha"),
                    },
                    "analysis": analysis,
                }
            )

        # Sort: value bets with highest EV first, then by signal score and date
        results.sort(
            key=lambda x: (
                1 if (x["analysis"]["best_value_bet"] is not None) else 0,
                x["analysis"]["best_value_bet"]["ev"]
                if x["analysis"]["best_value_bet"] is not None
                else -1.0,
                x["analysis"]["rules"]["signal_score"],
            ),
            reverse=True,
        )
        self._send_json({"ok": True, "count": len(results), "fixtures": results})

    def _handle_match_analyze(self, qs: dict[str, list[str]]) -> None:
        league = (qs.get("league") or ["E0"])[0]
        home = (qs.get("home") or [""])[0]
        away = (qs.get("away") or [""])[0]
        if not home or not away:
            return self._send_json({"ok": False, "error": "請選擇主隊及客隊"}, status=400)

        analyzer = REGISTRY.get(league)
        if analyzer is None:
            return self._send_json(
                {"ok": False, "error": f"聯賽 {league} 尚未下載數據，請先按「更新數據」"},
                status=400,
            )

        ou_line_raw = (qs.get("ou_line") or [None])[0]
        try:
            ou_line = round(float(ou_line_raw), 2) if (ou_line_raw and 0.5 <= float(ou_line_raw) <= 6.5) else None
        except Exception:
            ou_line = None

        c_line_raw = (qs.get("corner_line") or [None])[0]
        try:
            corner_line = round(float(c_line_raw), 2) if (c_line_raw and c_line_raw != "AUTO" and 4.5 <= float(c_line_raw) <= 18.5) else None
        except Exception:
            corner_line = None

        ht_line_raw = (qs.get("ht_ou_line") or [None])[0]
        try:
            ht_ou_line = round(float(ht_line_raw), 2) if (ht_line_raw and ht_line_raw != "AUTO" and 0.5 <= float(ht_line_raw) <= 3.0) else None
        except Exception:
            ht_ou_line = None

        res = analyzer.analyze_match(
            home=home,
            away=away,
            odds_h=_parse_opt_float((qs.get("odds_h") or [None])[0]),
            odds_d=_parse_opt_float((qs.get("odds_d") or [None])[0]),
            odds_a=_parse_opt_float((qs.get("odds_a") or [None])[0]),
            odds_o25=_parse_opt_float((qs.get("odds_o25") or [None])[0]),
            odds_u25=_parse_opt_float((qs.get("odds_u25") or [None])[0]),
            ou_line=ou_line,
            ah_line=_parse_opt_line((qs.get("ah_line") or [None])[0]),
            odds_ahh=_parse_opt_float((qs.get("odds_ahh") or [None])[0]),
            odds_aha=_parse_opt_float((qs.get("odds_aha") or [None])[0]),
            corner_line=corner_line,
            odds_co=_parse_opt_float((qs.get("odds_co") or [None])[0]),
            odds_cu=_parse_opt_float((qs.get("odds_cu") or [None])[0]),
            odds_ht_h=_parse_opt_float((qs.get("odds_ht_h") or [None])[0]),
            odds_ht_d=_parse_opt_float((qs.get("odds_ht_d") or [None])[0]),
            odds_ht_a=_parse_opt_float((qs.get("odds_ht_a") or [None])[0]),
            ht_ou_line=ht_ou_line,
            odds_ht_o=_parse_opt_float((qs.get("odds_ht_o") or [None])[0]),
            odds_ht_u=_parse_opt_float((qs.get("odds_ht_u") or [None])[0]),
        )
        self._send_json({"ok": True, "analysis": res})

    def _handle_teams(self, qs: dict[str, list[str]]) -> None:
        league = (qs.get("league") or ["E0"])[0]
        analyzer = REGISTRY.get(league)
        if analyzer is None:
            return self._send_json(
                {"ok": False, "error": f"聯賽 {league} 尚未下載數據", "teams": []}
            )
        rankings = analyzer.get_team_rankings()
        self._send_json(
            {
                "ok": True,
                "league": league,
                "league_zh": LEAGUES.get(league, {}).get("name_zh", league),
                "teams": rankings,
                "all_teams": analyzer.teams,
            }
        )

    def _handle_backtest(self) -> None:
        body = self._read_json_body()
        league = body.get("league", "E0")
        df = load_league_matches(league)
        if df.empty:
            return self._send_json(
                {"ok": False, "error": f"聯賽 {league} 尚未有歷史數據，請先更新數據"},
                status=400,
            )

        res = run_walkforward_backtest(
            df=df,
            market=str(body.get("market", "1X2")),
            min_ev=float(body.get("min_ev", 0.04)),
            min_odds=float(body.get("min_odds", 1.40)),
            max_odds=float(body.get("max_odds", 4.50)),
            staking=str(body.get("staking", "flat")),
            kelly_fraction=float(body.get("kelly_fraction", 0.25)),
            season_filter=str(body.get("season_filter", "ALL")),
        )
        res["league"] = league
        res["league_zh"] = LEAGUES.get(league, {}).get("name_zh", league)
        self._send_json(res)


def main() -> None:
    parser = argparse.ArgumentParser(description="Football Auto Analyzer & Backtester Web Server")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to bind (default: 8765)")
    parser.add_argument("--refresh", action="store_true", help="Fetch latest football data on startup")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open web browser")
    args = parser.parse_args()

    if args.refresh:
        print("正在自動更新五大聯賽及英冠數據與最新賽程...")
        summary = refresh_all_data()
        print(
            f"更新完成！賽程數：{summary.get('fixtures_count', 0)}，"
            f"聯賽數：{len(summary.get('leagues', {}))}"
        )

    url = f"http://{args.host}:{args.port}"
    httpd = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print(f"Football Auto Analyzer Web Dashboard 已啟動：{url}")
    print("按 Ctrl+C 即可停止伺服器。")

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n伺服器已停止。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
