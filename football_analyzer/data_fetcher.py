"""Automatic free football data & odds fetcher (football-data.co.uk + ESPN)."""

from __future__ import annotations

import difflib
import io
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from config import DATA_DIR, LEAGUES, TEAM_NAME_ALIASES, get_recent_seasons

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,text/plain,*/*",
}

FOOTBALL_DATA_SEASON_URL = "https://www.football-data.co.uk/mmz4281/{season}/{league}.csv"
FOOTBALL_DATA_FIXTURES_URL = "https://www.football-data.co.uk/fixtures.csv"
ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
)

KEEP_NUMERIC_COLS = [
    "FTHG", "FTAG", "HTHG", "HTAG",
    "HS", "AS", "HST", "AST", "HC", "AC", "HF", "AF", "HY", "AY", "HR", "AR",
    "B365H", "B365D", "B365A",
    "PSH", "PSD", "PSA",
    "AvgH", "AvgD", "AvgA",
    "MaxH", "MaxD", "MaxA",
    "B365>2.5", "B365<2.5",
    "P>2.5", "P<2.5",
    "Avg>2.5", "Avg<2.5",
    "Max>2.5", "Max<2.5",
]


def _safe_float(val: Any) -> float | None:
    try:
        if val is None or val == "" or pd.isna(val):
            return None
        f = float(val)
        return f if np.isfinite(f) and f > 1.0 else None
    except Exception:
        return None


def _parse_date_series(series: pd.Series) -> pd.Series:
    """Parse football-data.co.uk mixed date formats (dd/mm/yy, dd/mm/yyyy)."""
    s = series.astype(str).str.strip()
    parsed = pd.to_datetime(s, format="%d/%m/%Y", errors="coerce")
    mask = parsed.isna()
    if mask.any():
        parsed.loc[mask] = pd.to_datetime(s.loc[mask], format="%d/%m/%y", errors="coerce")
    mask = parsed.isna()
    if mask.any():
        parsed.loc[mask] = pd.to_datetime(s.loc[mask], dayfirst=True, errors="coerce")
    return parsed


def _read_csv_bytes(content: bytes) -> pd.DataFrame:
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            text = content.decode(enc)
            df = pd.read_csv(io.StringIO(text), on_bad_lines="skip")
            if not df.empty and ("HomeTeam" in df.columns or "Home" in df.columns):
                return df
        except Exception:
            continue
    return pd.DataFrame()


def _normalize_match_df(df: pd.DataFrame, league: str, season: str) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()

    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    # Drop empty rows
    if "HomeTeam" not in df.columns or "AwayTeam" not in df.columns:
        return pd.DataFrame()

    df = df.dropna(subset=["HomeTeam", "AwayTeam", "FTHG", "FTAG"]).copy()
    if df.empty:
        return pd.DataFrame()

    df["Date"] = _parse_date_series(df["Date"])
    df = df.dropna(subset=["Date"]).copy()
    df["HomeTeam"] = df["HomeTeam"].astype(str).str.strip()
    df["AwayTeam"] = df["AwayTeam"].astype(str).str.strip()
    df["League"] = league
    df["Season"] = season

    if "FTR" not in df.columns:
        df["FTR"] = np.where(
            df["FTHG"] > df["FTAG"], "H", np.where(df["FTHG"] < df["FTAG"], "A", "D")
        )
    else:
        df["FTR"] = df["FTR"].astype(str).str.strip()
        df = df[df["FTR"].isin(["H", "D", "A"])].copy()

    for col in KEEP_NUMERIC_COLS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        else:
            df[col] = np.nan

    # Unified best-available odds columns (Priority: Avg -> B365 -> Pinnacle)
    df["OddsH"] = df["AvgH"].combine_first(df["B365H"]).combine_first(df["PSH"])
    df["OddsD"] = df["AvgD"].combine_first(df["B365D"]).combine_first(df["PSD"])
    df["OddsA"] = df["AvgA"].combine_first(df["B365A"]).combine_first(df["PSA"])
    df["OddsO25"] = (
        df["Avg>2.5"].combine_first(df["B365>2.5"]).combine_first(df["P>2.5"])
    )
    df["OddsU25"] = (
        df["Avg<2.5"].combine_first(df["B365<2.5"]).combine_first(df["P<2.5"])
    )

    keep_cols = (
        ["League", "Season", "Date", "HomeTeam", "AwayTeam", "FTR"]
        + KEEP_NUMERIC_COLS
        + ["OddsH", "OddsD", "OddsA", "OddsO25", "OddsU25"]
    )
    return df[keep_cols].copy()


def normalize_team_name(raw_name: str, known_teams: set[str] | list[str]) -> str:
    """Map an external team name (e.g. from ESPN) to football-data.co.uk naming."""
    if not raw_name:
        return ""
    clean = re.sub(r"\s+", " ", raw_name.strip())
    known_list = sorted(set(known_teams))
    if clean in known_list:
        return clean

    lower = clean.lower()
    if lower in TEAM_NAME_ALIASES:
        mapped = TEAM_NAME_ALIASES[lower]
        if not known_list or mapped in known_list:
            return mapped

    # Case-insensitive exact match
    lower_map = {t.lower(): t for t in known_list}
    if lower in lower_map:
        return lower_map[lower]

    # Substring containment match
    for k_low, k_orig in lower_map.items():
        if len(k_low) >= 4 and (k_low in lower or lower in k_low):
            return k_orig

    # Fuzzy match
    if known_list:
        matches = difflib.get_close_matches(clean, known_list, n=1, cutoff=0.62)
        if matches:
            return matches[0]
    return clean


def fetch_league_history(
    league: str,
    target_seasons: int = 3,
    session: requests.Session | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Fetch up to `target_seasons` of historical matches for a league."""
    sess = session or requests.Session()
    # Probe 5 candidate seasons so it works even across year boundaries / clock drift
    candidates = get_recent_seasons(count=5)
    frames: list[pd.DataFrame] = []
    loaded_seasons: list[str] = []

    for season in candidates:
        if len(loaded_seasons) >= target_seasons:
            break
        url = FOOTBALL_DATA_SEASON_URL.format(season=season, league=league)
        try:
            resp = sess.get(url, headers=HEADERS, timeout=15)
            if resp.status_code == 200 and len(resp.content) > 200:
                raw_df = _read_csv_bytes(resp.content)
                norm = _normalize_match_df(raw_df, league, season)
                if not norm.empty:
                    frames.append(norm)
                    loaded_seasons.append(season)
        except Exception:
            continue

    if not frames:
        return pd.DataFrame(), []

    combined = pd.concat(frames, ignore_index=True)
    combined = combined.sort_values(["Date", "HomeTeam"]).drop_duplicates(
        subset=["Date", "HomeTeam", "AwayTeam"], keep="last"
    )
    combined = combined.reset_index(drop=True)
    return combined, loaded_seasons


def fetch_football_data_fixtures(
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Fetch upcoming fixtures + bookmaker odds from football-data.co.uk/fixtures.csv."""
    sess = session or requests.Session()
    fixtures: list[dict[str, Any]] = []
    try:
        resp = sess.get(FOOTBALL_DATA_FIXTURES_URL, headers=HEADERS, timeout=15)
        if resp.status_code != 200 or len(resp.content) < 100:
            return []
        df = _read_csv_bytes(resp.content)
        if df.empty or "Div" not in df.columns:
            return []
        df.columns = [str(c).strip() for c in df.columns]
        df = df[df["Div"].isin(LEAGUES.keys())].copy()
        if df.empty:
            return []
        df["DateParsed"] = _parse_date_series(df["Date"])
        for _, row in df.iterrows():
            league = str(row["Div"]).strip()
            home = str(row.get("HomeTeam", "")).strip()
            away = str(row.get("AwayTeam", "")).strip()
            if not home or not away:
                continue
            dt = row["DateParsed"]
            date_str = dt.strftime("%Y-%m-%d") if pd.notna(dt) else str(row.get("Date", ""))
            time_str = str(row.get("Time", "")).strip() if pd.notna(row.get("Time")) else ""

            odd_h = (
                _safe_float(row.get("AvgH"))
                or _safe_float(row.get("B365H"))
                or _safe_float(row.get("PSH"))
            )
            odd_d = (
                _safe_float(row.get("AvgD"))
                or _safe_float(row.get("B365D"))
                or _safe_float(row.get("PSD"))
            )
            odd_a = (
                _safe_float(row.get("AvgA"))
                or _safe_float(row.get("B365A"))
                or _safe_float(row.get("PSA"))
            )
            odd_o25 = (
                _safe_float(row.get("Avg>2.5"))
                or _safe_float(row.get("B365>2.5"))
                or _safe_float(row.get("P>2.5"))
            )
            odd_u25 = (
                _safe_float(row.get("Avg<2.5"))
                or _safe_float(row.get("B365<2.5"))
                or _safe_float(row.get("P<2.5"))
            )
            fixtures.append(
                {
                    "league": league,
                    "date": date_str,
                    "time": time_str,
                    "home_team": home,
                    "away_team": away,
                    "odds_h": odd_h,
                    "odds_d": odd_d,
                    "odds_a": odd_a,
                    "odds_o25": odd_o25,
                    "odds_u25": odd_u25,
                    "b365_h": _safe_float(row.get("B365H")),
                    "b365_d": _safe_float(row.get("B365D")),
                    "b365_a": _safe_float(row.get("B365A")),
                    "source": "football-data.co.uk",
                }
            )
    except Exception:
        return []
    return fixtures


def fetch_espn_upcoming_fixtures(
    league: str,
    known_teams: set[str],
    days_ahead: int = 10,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Fetch upcoming fixtures from ESPN public scoreboard API (no key needed)."""
    info = LEAGUES.get(league)
    if not info:
        return []
    slug = info["espn_slug"]
    sess = session or requests.Session()
    now = datetime.now()
    start_str = (now - timedelta(days=1)).strftime("%Y%m%d")
    end_str = (now + timedelta(days=days_ahead)).strftime("%Y%m%d")

    url = f"{ESPN_SCOREBOARD_URL.format(slug=slug)}?dates={start_str}-{end_str}"
    fixtures: list[dict[str, Any]] = []
    try:
        resp = sess.get(url, headers=HEADERS, timeout=12)
        if resp.status_code != 200:
            return []
        data = resp.json()
        for event in data.get("events", []):
            status_type = (
                event.get("status", {}).get("type", {}).get("state", "").lower()
            )
            # Only upcoming / scheduled or live matches
            if status_type == "post":
                continue
            comps = event.get("competitions", [])
            if not comps:
                continue
            comp = comps[0]
            competitors = comp.get("competitors", [])
            home_raw, away_raw = "", ""
            for c in competitors:
                name = c.get("team", {}).get("displayName") or c.get("team", {}).get("shortDisplayName", "")
                if c.get("homeAway") == "home":
                    home_raw = name
                elif c.get("homeAway") == "away":
                    away_raw = name
            if not home_raw or not away_raw:
                continue

            home_norm = normalize_team_name(home_raw, known_teams)
            away_norm = normalize_team_name(away_raw, known_teams)

            iso_dt = event.get("date", "")
            date_str, time_str = "", ""
            if iso_dt:
                try:
                    dt_obj = datetime.fromisoformat(iso_dt.replace("Z", "+00:00"))
                    # Convert to local system time
                    local_dt = dt_obj.astimezone()
                    date_str = local_dt.strftime("%Y-%m-%d")
                    time_str = local_dt.strftime("%H:%M")
                except Exception:
                    date_str = iso_dt[:10]

            # Try reading ESPN odds if available
            odd_h = odd_d = odd_a = None
            odds_list = comp.get("odds", [])
            if odds_list and isinstance(odds_list[0], dict):
                o0 = odds_list[0]
                for key, target in [
                    ("homeTeamOdds", "h"),
                    ("awayTeamOdds", "a"),
                    ("drawOdds", "d"),
                ]:
                    ml = o0.get(key, {}).get("moneyLine")
                    if ml is not None:
                        try:
                            ml_val = float(ml)
                            dec = (1.0 + ml_val / 100.0) if ml_val > 0 else (1.0 + 100.0 / abs(ml_val))
                            if dec > 1.01:
                                if target == "h":
                                    odd_h = round(dec, 2)
                                elif target == "a":
                                    odd_a = round(dec, 2)
                                else:
                                    odd_d = round(dec, 2)
                        except Exception:
                            pass

            fixtures.append(
                {
                    "league": league,
                    "date": date_str,
                    "time": time_str,
                    "home_team": home_norm,
                    "away_team": away_norm,
                    "odds_h": odd_h,
                    "odds_d": odd_d,
                    "odds_a": odd_a,
                    "odds_o25": None,
                    "odds_u25": None,
                    "b365_h": None,
                    "b365_d": None,
                    "b365_a": None,
                    "source": "ESPN",
                }
            )
    except Exception:
        return []
    return fixtures


def refresh_all_data(leagues: list[str] | None = None) -> dict[str, Any]:
    """Download fresh historical match datasets and upcoming fixtures, caching locally."""
    target_leagues = leagues or list(LEAGUES.keys())
    sess = requests.Session()
    summary: dict[str, Any] = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "leagues": {},
        "fixtures_count": 0,
        "errors": [],
    }
    known_teams_by_league: dict[str, set[str]] = {}

    for code in target_leagues:
        if code not in LEAGUES:
            continue
        df, seasons = fetch_league_history(code, target_seasons=3, session=sess)
        if not df.empty:
            out_path = DATA_DIR / f"matches_{code}.csv"
            df.to_csv(out_path, index=False, encoding="utf-8-sig")
            teams = set(df["HomeTeam"].unique()) | set(df["AwayTeam"].unique())
            known_teams_by_league[code] = teams
            summary["leagues"][code] = {
                "matches": int(len(df)),
                "seasons": seasons,
                "latest_match_date": df["Date"].max().strftime("%Y-%m-%d"),
                "teams_count": len(teams),
            }
        else:
            # Keep existing cache metadata if available
            existing = load_league_matches(code)
            if not existing.empty:
                teams = set(existing["HomeTeam"].unique()) | set(existing["AwayTeam"].unique())
                known_teams_by_league[code] = teams
                summary["leagues"][code] = {
                    "matches": int(len(existing)),
                    "seasons": sorted(existing["Season"].astype(str).unique().tolist(), reverse=True),
                    "latest_match_date": existing["Date"].max().strftime("%Y-%m-%d"),
                    "teams_count": len(teams),
                    "cached_fallback": True,
                }
            summary["errors"].append(f"{code}: 無法連線下載最新歷史數據")

    # Fetch upcoming fixtures from football-data.co.uk first (has Bet365/Avg odds!)
    fd_fixtures = fetch_football_data_fixtures(session=sess)
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}

    for fx in fd_fixtures:
        lg = fx["league"]
        known = known_teams_by_league.get(lg, set())
        fx["home_team"] = normalize_team_name(fx["home_team"], known)
        fx["away_team"] = normalize_team_name(fx["away_team"], known)
        key = (lg, fx["home_team"], fx["away_team"])
        merged[key] = fx

    # Supplement with ESPN upcoming fixtures
    for code in target_leagues:
        known = known_teams_by_league.get(code, set())
        espn_fxs = fetch_espn_upcoming_fixtures(code, known_teams=known, days_ahead=10, session=sess)
        for fx in espn_fxs:
            key = (fx["league"], fx["home_team"], fx["away_team"])
            if key not in merged:
                merged[key] = fx
            else:
                # Enrich kickoff time if missing in football-data
                if not merged[key].get("time") and fx.get("time"):
                    merged[key]["time"] = fx["time"]

    fixtures_list = sorted(
        merged.values(),
        key=lambda x: (x.get("date", "9999-99-99"), x.get("time", ""), x.get("league", "")),
    )

    with open(DATA_DIR / "fixtures.json", "w", encoding="utf-8") as f:
        json.dump(fixtures_list, f, ensure_ascii=False, indent=2)

    summary["fixtures_count"] = len(fixtures_list)

    with open(DATA_DIR / "meta.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    return summary


def load_league_matches(league: str) -> pd.DataFrame:
    """Load cached historical matches for a league."""
    path = DATA_DIR / f"matches_{league}.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, encoding="utf-8-sig")
    if "Date" in df.columns:
        df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        df = df.dropna(subset=["Date"]).sort_values(["Date", "HomeTeam"]).reset_index(drop=True)
    return df


def load_fixtures(league: str | None = None) -> list[dict[str, Any]]:
    """Load cached upcoming fixtures."""
    path = DATA_DIR / "fixtures.json"
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if league and league != "ALL":
            return [x for x in data if x.get("league") == league]
        return data
    except Exception:
        return []


def load_meta() -> dict[str, Any]:
    """Load cache metadata."""
    path = DATA_DIR / "meta.json"
    if not path.exists():
        return {"updated_at": None, "leagues": {}, "fixtures_count": 0, "errors": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"updated_at": None, "leagues": {}, "fixtures_count": 0, "errors": []}
