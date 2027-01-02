"""Automatic free football data & odds fetcher (football-data.co.uk + ESPN)."""

from __future__ import annotations

import difflib
import io
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

from config import DATA_DIR, LEAGUES, TEAM_NAME_ALIASES, get_recent_seasons

HKT = timezone(timedelta(hours=8))
try:
    TZ_UK = ZoneInfo("Europe/London")
    TZ_HK = ZoneInfo("Asia/Hong_Kong")
except Exception:
    TZ_UK = timezone.utc
    TZ_HK = HKT


def _uk_to_hkt(date_str: str, time_str: str) -> tuple[str, str]:
    """Convert football-data.co.uk UK kickoff date/time (GMT/BST) to HKT (UTC+8)."""
    if not date_str or not time_str:
        return date_str, time_str
    t_clean = time_str.strip()
    if ":" not in t_clean:
        return date_str, t_clean
    try:
        parts = t_clean.split(":")
        hh, mm = int(parts[0]), int(parts[1])
        dt_naive = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(hour=hh, minute=mm)
        dt_uk = dt_naive.replace(tzinfo=TZ_UK)
        dt_hk = dt_uk.astimezone(TZ_HK)
        return dt_hk.strftime("%Y-%m-%d"), dt_hk.strftime("%H:%M")
    except Exception:
        return date_str, t_clean

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,text/plain,*/*",
}

FOOTBALL_DATA_SEASON_URL = "https://www.football-data.co.uk/mmz4281/{season}/{league}.csv"
FOOTBALL_DATA_NEW_LEAGUE_URL = "https://www.football-data.co.uk/new/{code}.csv"
FOOTBALL_DATA_FIXTURES_URL = "https://www.football-data.co.uk/fixtures.csv"
FOOTBALL_DATA_NEW_FIXTURES_URL = "https://www.football-data.co.uk/new_league_fixtures.csv"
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
    "AHh", "AvgAHH", "AvgAHA", "B365AHH", "B365AHA", "PAHH", "PAHA",
]

OUTPUT_COLS = (
    ["League", "Season", "Date", "HomeTeam", "AwayTeam", "FTR"]
    + KEEP_NUMERIC_COLS
    + ["OddsH", "OddsD", "OddsA", "OddsO25", "OddsU25", "AHLine", "OddsAHH", "OddsAHA"]
)


def _safe_float(val: Any) -> float | None:
    try:
        if val is None or val == "" or pd.isna(val):
            return None
        f = float(val)
        return f if np.isfinite(f) and f > 1.0 else None
    except Exception:
        return None


def _safe_line(val: Any) -> float | None:
    """Parse an Asian Handicap line (can be negative, 0, or positive, e.g. -0.75)."""
    try:
        if val is None or val == "" or pd.isna(val):
            return None
        f = float(val)
        return round(f, 2) if np.isfinite(f) and -5.0 <= f <= 5.0 else None
    except Exception:
        return None


def _parse_moneyline_to_dec(ml: Any) -> float | None:
    if ml is None:
        return None
    try:
        s = str(ml).strip().upper()
        if s == "EVEN":
            return 2.0
        val = float(s)
        dec = (1.0 + val / 100.0) if val > 0 else (1.0 + 100.0 / abs(val))
        return round(dec, 2) if 1.01 < dec < 50.0 else None
    except Exception:
        return None


def _parse_date_series(series: pd.Series) -> pd.Series:
    """Parse football-data.co.uk mixed date formats (dd/mm/yy, dd/mm/yyyy, yyyy-mm-dd)."""
    s = series.astype(str).str.strip()
    parsed = pd.to_datetime(s, format="%d/%m/%Y", errors="coerce")
    mask = parsed.isna()
    if mask.any():
        parsed.loc[mask] = pd.to_datetime(s.loc[mask], format="%d/%m/%y", errors="coerce")
    mask = parsed.isna()
    if mask.any():
        parsed.loc[mask] = pd.to_datetime(s.loc[mask], format="%Y-%m-%d", errors="coerce")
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

    df["OddsH"] = df["AvgH"].combine_first(df["B365H"]).combine_first(df["PSH"])
    df["OddsD"] = df["AvgD"].combine_first(df["B365D"]).combine_first(df["PSD"])
    df["OddsA"] = df["AvgA"].combine_first(df["B365A"]).combine_first(df["PSA"])
    df["OddsO25"] = (
        df["Avg>2.5"].combine_first(df["B365>2.5"]).combine_first(df["P>2.5"])
    )
    df["OddsU25"] = (
        df["Avg<2.5"].combine_first(df["B365<2.5"]).combine_first(df["P<2.5"])
    )
    df["AHLine"] = df["AHh"]
    df["OddsAHH"] = df["AvgAHH"].combine_first(df["B365AHH"]).combine_first(df["PAHH"])
    df["OddsAHA"] = df["AvgAHA"].combine_first(df["B365AHA"]).combine_first(df["PAHA"])

    return df[OUTPUT_COLS].copy()


def _normalize_new_league_df(
    df: pd.DataFrame, league: str, target_seasons: int = 3
) -> tuple[pd.DataFrame, list[str]]:
    """Normalize football-data.co.uk/new/{CODE}.csv format (e.g. JPN.csv for J1)."""
    if df.empty:
        return pd.DataFrame(), []

    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    rename_map = {
        "Home": "HomeTeam",
        "Away": "AwayTeam",
        "HG": "FTHG",
        "AG": "FTAG",
        "Res": "FTR",
        "AvgCH": "AvgH",
        "AvgCD": "AvgD",
        "AvgCA": "AvgA",
        "B365CH": "B365H",
        "B365CD": "B365D",
        "B365CA": "B365A",
        "PSCH": "PSH",
        "PSCD": "PSD",
        "PSCA": "PSA",
        "MaxCH": "MaxH",
        "MaxCD": "MaxD",
        "MaxCA": "MaxA",
        "PH": "PSH",
        "PD": "PSD",
        "PA": "PSA",
    }
    for src, dst in rename_map.items():
        if src in df.columns and dst not in df.columns:
            df[dst] = df[src]

    if "HomeTeam" not in df.columns or "FTHG" not in df.columns:
        return pd.DataFrame(), []

    df["Date"] = _parse_date_series(df["Date"])
    df = df.dropna(subset=["Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"]).copy()
    if df.empty:
        return pd.DataFrame(), []

    df["Season"] = df["Season"].astype(str).str.strip() if "Season" in df.columns else df["Date"].dt.year.astype(str)
    all_seasons = sorted(df["Season"].unique().tolist(), reverse=True)
    keep_seasons = all_seasons[:target_seasons]
    df = df[df["Season"].isin(keep_seasons)].copy()

    frames = []
    for s in keep_seasons:
        sub = df[df["Season"] == s].copy()
        norm = _normalize_match_df(sub, league, s)
        if not norm.empty:
            frames.append(norm)

    if not frames:
        return pd.DataFrame(), []
    combined = pd.concat(frames, ignore_index=True)
    combined = combined.sort_values(["Date", "HomeTeam"]).drop_duplicates(
        subset=["Date", "HomeTeam", "AwayTeam"], keep="last"
    ).reset_index(drop=True)
    return combined, keep_seasons


def normalize_team_name(raw_name: str, known_teams: set[str] | list[str]) -> str:
    """Map an external team name (e.g. from ESPN) to canonical dataset naming."""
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

    lower_map = {t.lower(): t for t in known_list}
    if lower in lower_map:
        return lower_map[lower]

    for k_low, k_orig in lower_map.items():
        if len(k_low) >= 4 and (k_low in lower or lower in k_low):
            return k_orig

    if known_list:
        matches = difflib.get_close_matches(clean, known_list, n=1, cutoff=0.82)
        if matches:
            return matches[0]
    return clean


def fetch_eu_league_history(
    league: str,
    target_seasons: int = 3,
    session: requests.Session | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Fetch up to `target_seasons` from football-data.co.uk European CSVs."""
    sess = session or requests.Session()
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
    ).reset_index(drop=True)
    return combined, loaded_seasons


def fetch_new_league_history(
    league: str,
    fd_new_code: str,
    target_seasons: int = 3,
    session: requests.Session | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Fetch historical matches + odds from football-data.co.uk/new/{CODE}.csv (e.g. J1)."""
    sess = session or requests.Session()
    url = FOOTBALL_DATA_NEW_LEAGUE_URL.format(code=fd_new_code)
    try:
        resp = sess.get(url, headers=HEADERS, timeout=18)
        if resp.status_code == 200 and len(resp.content) > 200:
            raw_df = _read_csv_bytes(resp.content)
            return _normalize_new_league_df(raw_df, league, target_seasons=target_seasons)
    except Exception:
        pass
    return pd.DataFrame(), []


def _extract_espn_stat(competitor: dict[str, Any], stat_names: tuple[str, ...]) -> float:
    for st in competitor.get("statistics", []) or []:
        if st.get("name") in stat_names:
            try:
                return float(st.get("displayValue"))
            except Exception:
                return np.nan
    return np.nan


def _extract_espn_odds(comp: dict[str, Any]) -> tuple[float | None, float | None, float | None, float | None, float | None]:
    odd_h = odd_d = odd_a = odd_o25 = odd_u25 = None
    odds_list = comp.get("odds", []) or []
    if not odds_list or not isinstance(odds_list[0], dict):
        return odd_h, odd_d, odd_a, odd_o25, odd_u25

    o0 = odds_list[0]
    odd_h = _parse_moneyline_to_dec(o0.get("homeTeamOdds", {}).get("moneyLine"))
    odd_a = _parse_moneyline_to_dec(o0.get("awayTeamOdds", {}).get("moneyLine"))
    odd_d = _parse_moneyline_to_dec(o0.get("drawOdds", {}).get("moneyLine"))

    # Check total line if close to 2.5
    over_under = o0.get("overUnder")
    if over_under is not None:
        try:
            if abs(float(over_under) - 2.5) < 0.01:
                odd_o25 = _parse_moneyline_to_dec(o0.get("overOdds"))
                odd_u25 = _parse_moneyline_to_dec(o0.get("underOdds"))
        except Exception:
            pass
    return odd_h, odd_d, odd_a, odd_o25, odd_u25


def fetch_espn_cup_history_and_fixtures(
    league: str,
    slug: str,
    years_back: int = 3,
    upcoming_days: int = 35,
    session: requests.Session | None = None,
    known_teams: set[str] | None = None,
) -> tuple[pd.DataFrame, list[str], list[dict[str, Any]]]:
    """Fetch completed history AND upcoming fixtures from ESPN scoreboard (?dates=YYYY&limit=500)."""
    sess = session or requests.Session()
    now = datetime.now()
    # Query recent calendar years (plus next year to catch Jan/Feb fixtures near year-end)
    candidate_years = [now.year + 1] + [now.year - i for i in range(years_back)]
    seen_event_ids: set[str] = set()
    hist_rows: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []

    today = now.date()
    future_cutoff = today + timedelta(days=upcoming_days)

    for yr in candidate_years:
        url = f"{ESPN_SCOREBOARD_URL.format(slug=slug)}?dates={yr}&limit=500"
        try:
            resp = sess.get(url, headers=HEADERS, timeout=15)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception:
            continue

        for event in data.get("events", []) or []:
            ev_id = str(event.get("id", ""))
            if ev_id and ev_id in seen_event_ids:
                continue
            if ev_id:
                seen_event_ids.add(ev_id)

            comps = event.get("competitions", []) or []
            if not comps:
                continue
            comp = comps[0]
            competitors = comp.get("competitors", []) or []

            home_c = away_c = None
            for c in competitors:
                if c.get("homeAway") == "home":
                    home_c = c
                elif c.get("homeAway") == "away":
                    away_c = c
            if not home_c or not away_c:
                continue

            home_name = (
                home_c.get("team", {}).get("displayName")
                or home_c.get("team", {}).get("shortDisplayName")
                or ""
            ).strip()
            away_name = (
                away_c.get("team", {}).get("displayName")
                or away_c.get("team", {}).get("shortDisplayName")
                or ""
            ).strip()
            if not home_name or not away_name:
                continue
            if known_teams:
                home_name = normalize_team_name(home_name, known_teams)
                away_name = normalize_team_name(away_name, known_teams)

            iso_dt = event.get("date", "")
            dt_obj = None
            date_str = time_str = ""
            if iso_dt:
                try:
                    dt_obj = datetime.fromisoformat(iso_dt.replace("Z", "+00:00")).astimezone(HKT)
                    date_str = dt_obj.strftime("%Y-%m-%d")
                    time_str = dt_obj.strftime("%H:%M")
                except Exception:
                    date_str = iso_dt[:10]

            state = (event.get("status", {}).get("type", {}).get("state", "") or "").lower()
            odd_h, odd_d, odd_a, odd_o25, odd_u25 = _extract_espn_odds(comp)

            if state == "post":
                try:
                    hg = int(float(home_c.get("score")))
                    ag = int(float(away_c.get("score")))
                except Exception:
                    continue
                if not date_str:
                    continue
                # Determine season label like '2627' from match date
                ev_dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
                sy = ev_dt.year if ev_dt.month >= 7 else ev_dt.year - 1
                season_code = f"{sy % 100:02d}{(sy + 1) % 100:02d}"

                row_dict: dict[str, Any] = {col: np.nan for col in OUTPUT_COLS}
                row_dict.update(
                    {
                        "League": league,
                        "Season": season_code,
                        "Date": pd.Timestamp(date_str[:10]),
                        "HomeTeam": home_name,
                        "AwayTeam": away_name,
                        "FTHG": hg,
                        "FTAG": ag,
                        "FTR": "H" if hg > ag else ("A" if hg < ag else "D"),
                        "HS": _extract_espn_stat(home_c, ("totalShots", "shots")),
                        "AS": _extract_espn_stat(away_c, ("totalShots", "shots")),
                        "HST": _extract_espn_stat(home_c, ("shotsOnTarget",)),
                        "AST": _extract_espn_stat(away_c, ("shotsOnTarget",)),
                        "OddsH": odd_h if odd_h else np.nan,
                        "OddsD": odd_d if odd_d else np.nan,
                        "OddsA": odd_a if odd_a else np.nan,
                        "OddsO25": odd_o25 if odd_o25 else np.nan,
                        "OddsU25": odd_u25 if odd_u25 else np.nan,
                    }
                )
                hist_rows.append(row_dict)
            else:
                if dt_obj is not None:
                    ev_date = dt_obj.date()
                    if ev_date < today - timedelta(days=1) or ev_date > future_cutoff:
                        continue
                upcoming.append(
                    {
                        "league": league,
                        "date": date_str,
                        "time": time_str,
                        "home_team": home_name,
                        "away_team": away_name,
                        "odds_h": odd_h,
                        "odds_d": odd_d,
                        "odds_a": odd_a,
                        "odds_o25": odd_o25,
                        "odds_u25": odd_u25,
                        "b365_h": None,
                        "b365_d": None,
                        "b365_a": None,
                        "source": "ESPN",
                    }
                )

    if not hist_rows:
        return pd.DataFrame(), [], upcoming

    df = pd.DataFrame(hist_rows)[OUTPUT_COLS]
    df = df.sort_values(["Date", "HomeTeam"]).drop_duplicates(
        subset=["Date", "HomeTeam", "AwayTeam"], keep="last"
    ).reset_index(drop=True)
    seasons = sorted(df["Season"].astype(str).unique().tolist(), reverse=True)
    return df, seasons, upcoming


def fetch_football_data_fixtures(
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Fetch upcoming fixtures + odds from football-data.co.uk (EU + New Leagues)."""
    sess = session or requests.Session()
    fixtures: list[dict[str, Any]] = []

    # 1. European main leagues (E0, SP1, I1, D1)
    try:
        resp = sess.get(FOOTBALL_DATA_FIXTURES_URL, headers=HEADERS, timeout=15)
        if resp.status_code == 200 and len(resp.content) > 100:
            df = _read_csv_bytes(resp.content)
            if not df.empty and "Div" in df.columns:
                df.columns = [str(c).strip() for c in df.columns]
                df = df[df["Div"].isin(LEAGUES.keys())].copy()
                if not df.empty:
                    df["DateParsed"] = _parse_date_series(df["Date"])
                    for _, row in df.iterrows():
                        league = str(row["Div"]).strip()
                        home = str(row.get("HomeTeam", "")).strip()
                        away = str(row.get("AwayTeam", "")).strip()
                        if not home or not away:
                            continue
                        dt = row["DateParsed"]
                        raw_date = dt.strftime("%Y-%m-%d") if pd.notna(dt) else str(row.get("Date", ""))
                        raw_time = str(row.get("Time", "")).strip() if pd.notna(row.get("Time")) else ""
                        date_str, time_str = _uk_to_hkt(raw_date, raw_time)
                        fixtures.append(
                            {
                                "league": league,
                                "date": date_str,
                                "time": time_str,
                                "tz": "HKT",
                                "home_team": home,
                                "away_team": away,
                                "odds_h": _safe_float(row.get("AvgH")) or _safe_float(row.get("B365H")) or _safe_float(row.get("PSH")),
                                "odds_d": _safe_float(row.get("AvgD")) or _safe_float(row.get("B365D")) or _safe_float(row.get("PSD")),
                                "odds_a": _safe_float(row.get("AvgA")) or _safe_float(row.get("B365A")) or _safe_float(row.get("PSA")),
                                "odds_o25": _safe_float(row.get("Avg>2.5")) or _safe_float(row.get("B365>2.5")) or _safe_float(row.get("P>2.5")),
                                "odds_u25": _safe_float(row.get("Avg<2.5")) or _safe_float(row.get("B365<2.5")) or _safe_float(row.get("P<2.5")),
                                "ah_line": _safe_line(row.get("AHh")),
                                "odds_ahh": _safe_float(row.get("AvgAHH")) or _safe_float(row.get("B365AHH")) or _safe_float(row.get("PAHH")),
                                "odds_aha": _safe_float(row.get("AvgAHA")) or _safe_float(row.get("B365AHA")) or _safe_float(row.get("PAHA")),
                                "b365_h": _safe_float(row.get("B365H")),
                                "b365_d": _safe_float(row.get("B365D")),
                                "b365_a": _safe_float(row.get("B365A")),
                                "source": "football-data.co.uk",
                            }
                        )
    except Exception:
        pass

    # 2. New leagues fixtures (Japan J1 League)
    if "J1" in LEAGUES:
        try:
            resp = sess.get(FOOTBALL_DATA_NEW_FIXTURES_URL, headers=HEADERS, timeout=15)
            if resp.status_code == 200 and len(resp.content) > 100:
                df = _read_csv_bytes(resp.content)
                if not df.empty and "Country" in df.columns:
                    df.columns = [str(c).strip() for c in df.columns]
                    jdf = df[df["Country"].astype(str).str.strip().str.lower() == "japan"].copy()
                    if not jdf.empty:
                        jdf["DateParsed"] = _parse_date_series(jdf["Date"])
                        for _, row in jdf.iterrows():
                            home = str(row.get("Home", row.get("HomeTeam", ""))).strip()
                            away = str(row.get("Away", row.get("AwayTeam", ""))).strip()
                            if not home or not away:
                                continue
                            dt = row["DateParsed"]
                            raw_date = dt.strftime("%Y-%m-%d") if pd.notna(dt) else str(row.get("Date", ""))
                            raw_time = str(row.get("Time", "")).strip() if pd.notna(row.get("Time")) else ""
                            date_str, time_str = _uk_to_hkt(raw_date, raw_time)
                            fixtures.append(
                                {
                                    "league": "J1",
                                    "date": date_str,
                                    "time": time_str,
                                    "tz": "HKT",
                                    "home_team": home,
                                    "away_team": away,
                                    "odds_h": _safe_float(row.get("AvgH")) or _safe_float(row.get("AvgCH")) or _safe_float(row.get("B365H")) or _safe_float(row.get("PH")),
                                    "odds_d": _safe_float(row.get("AvgD")) or _safe_float(row.get("AvgCD")) or _safe_float(row.get("B365D")) or _safe_float(row.get("PD")),
                                    "odds_a": _safe_float(row.get("AvgA")) or _safe_float(row.get("AvgCA")) or _safe_float(row.get("B365A")) or _safe_float(row.get("PA")),
                                    "odds_o25": _safe_float(row.get("Avg>2.5")) or _safe_float(row.get("B365>2.5")),
                                    "odds_u25": _safe_float(row.get("Avg<2.5")) or _safe_float(row.get("B365<2.5")),
                                    "b365_h": _safe_float(row.get("B365H")),
                                    "b365_d": _safe_float(row.get("B365D")),
                                    "b365_a": _safe_float(row.get("B365A")),
                                    "source": "football-data.co.uk",
                                }
                            )
        except Exception:
            pass

    return fixtures


def fetch_espn_upcoming_fixtures(
    league: str,
    known_teams: set[str],
    days_ahead: int = 12,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Fetch upcoming fixtures from ESPN scoreboard using single-year query (?dates=YYYY&limit=500)."""
    info = LEAGUES.get(league)
    if not info:
        return []
    slug = info["espn_slug"]
    sess = session or requests.Session()
    now = datetime.now()
    today = now.date()
    cutoff = today + timedelta(days=days_ahead)

    years = [now.year]
    if cutoff.year != now.year:
        years.append(cutoff.year)

    fixtures: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for yr in years:
        url = f"{ESPN_SCOREBOARD_URL.format(slug=slug)}?dates={yr}&limit=500"
        try:
            resp = sess.get(url, headers=HEADERS, timeout=12)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception:
            continue

        for event in data.get("events", []) or []:
            status_type = (
                event.get("status", {}).get("type", {}).get("state", "") or ""
            ).lower()
            if status_type == "post":
                continue

            iso_dt = event.get("date", "")
            date_str = time_str = ""
            if iso_dt:
                try:
                    local_dt = datetime.fromisoformat(iso_dt.replace("Z", "+00:00")).astimezone(HKT)
                    ev_date = local_dt.date()
                    if ev_date < today - timedelta(days=1) or ev_date > cutoff:
                        continue
                    date_str = local_dt.strftime("%Y-%m-%d")
                    time_str = local_dt.strftime("%H:%M")
                except Exception:
                    date_str = iso_dt[:10]

            comps = event.get("competitions", []) or []
            if not comps:
                continue
            comp = comps[0]
            home_raw = away_raw = ""
            for c in comp.get("competitors", []) or []:
                name = c.get("team", {}).get("displayName") or c.get("team", {}).get("shortDisplayName", "")
                if c.get("homeAway") == "home":
                    home_raw = name
                elif c.get("homeAway") == "away":
                    away_raw = name
            if not home_raw or not away_raw:
                continue

            home_norm = normalize_team_name(home_raw, known_teams)
            away_norm = normalize_team_name(away_raw, known_teams)
            key = (date_str, home_norm, away_norm)
            if key in seen:
                continue
            seen.add(key)

            odd_h, odd_d, odd_a, odd_o25, odd_u25 = _extract_espn_odds(comp)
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
                    "odds_o25": odd_o25,
                    "odds_u25": odd_u25,
                    "b365_h": None,
                    "b365_d": None,
                    "b365_a": None,
                    "source": "ESPN",
                }
            )
    return fixtures


def refresh_all_data(leagues: list[str] | None = None) -> dict[str, Any]:
    """Download fresh historical match datasets and upcoming fixtures, caching locally."""
    target_leagues = leagues or list(LEAGUES.keys())
    sess = requests.Session()
    summary: dict[str, Any] = {
        "updated_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
        "leagues": {},
        "fixtures_count": 0,
        "errors": [],
    }
    known_teams_by_league: dict[str, set[str]] = {}
    cup_upcoming_fixtures: list[dict[str, Any]] = []

    # Remove stale cached files for removed leagues
    for old_csv in DATA_DIR.glob("matches_*.csv"):
        code_from_file = old_csv.stem.replace("matches_", "")
        if code_from_file not in LEAGUES:
            try:
                old_csv.unlink()
            except Exception:
                pass

    # Fetch domestic leagues before cups with parent_leagues so team names align cleanly
    ordered_leagues = sorted(
        target_leagues,
        key=lambda c: 1 if LEAGUES.get(c, {}).get("parent_leagues") else 0,
    )

    for code in ordered_leagues:
        info = LEAGUES.get(code)
        if not info:
            continue
        stype = info.get("source_type", "fd_eu")
        df = pd.DataFrame()
        seasons: list[str] = []

        if stype == "fd_eu":
            df, seasons = fetch_eu_league_history(code, target_seasons=3, session=sess)
        elif stype == "fd_new":
            df, seasons = fetch_new_league_history(
                code, info.get("fd_new_code", code), target_seasons=3, session=sess
            )
        elif stype == "espn_cup":
            parent_known: set[str] = set()
            for plg in info.get("parent_leagues", []) or []:
                if plg in known_teams_by_league:
                    parent_known |= known_teams_by_league[plg]
                else:
                    pdf = load_league_matches(plg, include_parents=False)
                    if not pdf.empty:
                        parent_known |= set(pdf["HomeTeam"].unique()) | set(pdf["AwayTeam"].unique())
            df, seasons, cup_fxs = fetch_espn_cup_history_and_fixtures(
                code,
                info["espn_slug"],
                years_back=3,
                upcoming_days=40,
                session=sess,
                known_teams=parent_known or None,
            )
            cup_upcoming_fixtures.extend(cup_fxs)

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
        if lg not in LEAGUES:
            continue
        known = known_teams_by_league.get(lg, set())
        fx["home_team"] = normalize_team_name(fx["home_team"], known)
        fx["away_team"] = normalize_team_name(fx["away_team"], known)
        key = (lg, fx["home_team"], fx["away_team"])
        merged[key] = fx

    # Add UEFA Champions / Europa upcoming fixtures collected from ESPN
    for fx in cup_upcoming_fixtures:
        key = (fx["league"], fx["home_team"], fx["away_team"])
        if key not in merged:
            merged[key] = fx

    # Supplement domestic leagues with ESPN upcoming fixtures
    for code in target_leagues:
        info = LEAGUES.get(code)
        if not info or info.get("source_type") == "espn_cup":
            continue
        known = known_teams_by_league.get(code, set())
        espn_fxs = fetch_espn_upcoming_fixtures(code, known_teams=known, days_ahead=12, session=sess)
        for fx in espn_fxs:
            key = (fx["league"], fx["home_team"], fx["away_team"])
            if key not in merged:
                fx["tz"] = "HKT"
                merged[key] = fx
            else:
                # Prefer ESPN's exact UTC->HKT kickoff timestamp if available
                if fx.get("date") and fx.get("time"):
                    merged[key]["date"] = fx["date"]
                    merged[key]["time"] = fx["time"]
                    merged[key]["tz"] = "HKT"

    # Optional live HKJC Football GraphQL odds overlay (non-blocking fallback if HKJC unavailable)
    hkjc_matched = 0
    try:
        from hkjc_odds_fetcher import (
            HKJCFootballClient,
            extract_hkjc_fixture_odds,
            resolve_hkjc_team_name,
        )

        hkjc_client = HKJCFootballClient(page_size=25, max_pages=4, request_delay_sec=0.45)
        hkjc_res = hkjc_client.fetch_matches()
        if hkjc_res.get("matches"):
            # Build fixture team pool per league (including lower-tier cup teams from ESPN)
            fx_teams_by_lg: dict[str, set[str]] = {}
            for flg, fh, fa in merged.keys():
                fx_teams_by_lg.setdefault(flg, set()).update([fh, fa])
            for pm in hkjc_res["matches"]:
                if pm.get("is_inplay") or pm.get("gender") == "female":
                    continue
                lg = pm.get("league")
                if not lg or lg not in LEAGUES:
                    continue
                known = known_teams_by_league.get(lg, set()) | fx_teams_by_lg.get(lg, set())
                home = resolve_hkjc_team_name(pm.get("home_team_obj"), known_teams=known, expected_gender="male")
                away = resolve_hkjc_team_name(pm.get("away_team_obj"), known_teams=known, expected_gender="male")
                if not home or not away:
                    continue
                key = (lg, home, away)
                if key not in merged:
                    continue
                target_fx = merged[key]
                if target_fx.get("gender", "male") != "male":
                    continue
                flat_odds = extract_hkjc_fixture_odds(pm)
                if not flat_odds:
                    continue
                target_fx["gender"] = "male"
                for field, val in flat_odds.items():
                    if val is not None:
                        target_fx[field] = val
                src = str(target_fx.get("source") or "")
                if "HKJC" not in src:
                    target_fx["source"] = f"{src}+HKJC" if src else "HKJC"
                hkjc_matched += 1
        elif hkjc_res.get("errors"):
            summary["hkjc_note"] = hkjc_res["errors"][0]
    except Exception as exc:
        summary["hkjc_note"] = f"HKJC GraphQL fallback: {exc}"

    summary["hkjc_odds_matched"] = hkjc_matched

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


def load_league_matches(league: str, include_parents: bool = True) -> pd.DataFrame:
    """Load cached historical matches for a league (merging parent domestic leagues for cups)."""
    path = DATA_DIR / f"matches_{league}.csv"
    frames: list[pd.DataFrame] = []

    if include_parents:
        for plg in LEAGUES.get(league, {}).get("parent_leagues", []) or []:
            ppath = DATA_DIR / f"matches_{plg}.csv"
            if ppath.exists():
                pdf = pd.read_csv(ppath, encoding="utf-8-sig")
                if not pdf.empty:
                    frames.append(pdf)

    if path.exists():
        own_df = pd.read_csv(path, encoding="utf-8-sig")
        if not own_df.empty:
            frames.append(own_df)

    if not frames:
        return pd.DataFrame()

    df = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
    if "Date" in df.columns:
        df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        df = (
            df.dropna(subset=["Date"])
            .sort_values(["Date", "HomeTeam"])
            .drop_duplicates(subset=["Date", "HomeTeam", "AwayTeam"], keep="last")
            .reset_index(drop=True)
        )
    return df


def load_fixtures(league: str | None = None) -> list[dict[str, Any]]:
    """Load cached upcoming fixtures."""
    path = DATA_DIR / "fixtures.json"
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data = [x for x in data if x.get("league") in LEAGUES]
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
