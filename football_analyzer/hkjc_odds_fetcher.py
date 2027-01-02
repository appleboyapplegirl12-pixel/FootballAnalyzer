"""HKJC Football GraphQL Odds Fetcher, Per-Line De-vigger, 50/50 Real-Model Blender & Risk Guardrails."""

from __future__ import annotations

import argparse
import difflib
import gzip
import json
import os
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import requests
except ImportError:  # pragma: no cover - stdlib urllib fallback supported
    requests = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import DATA_DIR, DEFAULT_SETTINGS, LEAGUES, TEAM_NAME_ALIASES
from risk_controls import (
    assess_match_risk,
    calc_risk_adjusted_kelly_from_ev,
    enrich_market_risk,
    evaluate_parlay_anchor,
    get_risk_settings,
    select_best_value_bet,
)
from team_names_zh import TEAM_ZH, to_zh

HKT = timezone(timedelta(hours=8))

HKJC_DIRECT_GRAPHQL_URL = "https://info.cld.hkjc.com/graphql/base/"
HKJC_GRAPHQL_URL = os.environ.get("HKJC_PROXY_URL", "").strip() or HKJC_DIRECT_GRAPHQL_URL
HKJC_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
    "Origin": "https://bet.hkjc.com",
    "Referer": "https://bet.hkjc.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
}


def _build_request_headers(endpoint: str) -> dict[str, str]:
    """Omit HKJC Origin/Referer when calling Cloudflare Worker proxy to avoid 403 Origin Not Allowed."""
    headers = dict(HKJC_HEADERS)
    ep = str(endpoint or "").strip().lower()
    if "info.cld.hkjc.com" in ep or "bet.hkjc.com" in ep:
        return headers
    headers.pop("Origin", None)
    headers.pop("Referer", None)
    proxy_token = os.environ.get("HKJC_PROXY_TOKEN", "").strip()
    if proxy_token:
        headers["X-Proxy-Token"] = proxy_token
    return headers

# Exact paired pool batches whitelisted by bet.hkjc.com frontend (`qi()` in main bundle) + Half-Time FHA/FHL
DEFAULT_POOL_BATCHES: tuple[tuple[str, ...], ...] = (
    ("HAD", "EHA"),
    ("HIL", "EHL"),
    ("HDC", "EDC"),
    ("CHL", "ECH"),
    ("FHA",),
    ("FHL",),
)

# Exact live-verified HKJC frontend `matchList` GraphQL query (`[FBOddsType]!`, verified against info.cld.hkjc.com).
# Can be overridden at runtime via `HKJC_GRAPHQL_QUERY_FILE` if HKJC ever rotates its whitelisted query.
DEFAULT_MATCH_LIST_QUERY = (
    "query matchList($startIndex: Int, $endIndex: Int,$startDate: String, $endDate: String, "
    "$matchIds: [String], $tournIds: [String], $fbOddsTypes: [FBOddsType]!, $fbOddsTypesM: [FBOddsType]!, "
    "$inplayOnly: Boolean, $featuredMatchesOnly: Boolean, $frontEndIds: [String], "
    "$earlySettlementOnly: Boolean, $showAllMatch: Boolean) { "
    "matches(startIndex: $startIndex,endIndex: $endIndex, startDate: $startDate, endDate: $endDate, "
    "matchIds: $matchIds, tournIds: $tournIds, fbOddsTypes: $fbOddsTypesM, inplayOnly: $inplayOnly, "
    "featuredMatchesOnly: $featuredMatchesOnly, frontEndIds: $frontEndIds, "
    "earlySettlementOnly: $earlySettlementOnly, showAllMatch: $showAllMatch) { "
    "id frontEndId matchDate kickOffTime status updateAt sequence esIndicatorEnabled "
    "homeTeam { id name_en name_ch } awayTeam { id name_en name_ch } "
    "tournament { id frontEndId nameProfileId isInteractiveServiceAvailable code name_en name_ch } "
    "isInteractiveServiceAvailable inplayDelay venue { code name_en name_ch } "
    "tvChannels { code name_en name_ch } liveEvents { id code } "
    "featureStartTime featureMatchSequence "
    "poolInfo { normalPools inplayPools sellingPools ntsInfo entInfo definedPools "
    "ngsInfo { str name_en name_ch instNo } agsInfo { str name_en name_ch } } "
    "runningResult { homeScore awayScore corner homeCorner awayCorner } "
    "runningResultExtra { homeScore awayScore corner homeCorner awayCorner } "
    "adminOperation { remark { typ } } "
    "foPools(fbOddsTypes: $fbOddsTypes) { id status oddsType instNo inplay name_ch name_en updateAt "
    "expectedSuspendDateTime lines { lineId status condition main combinations { "
    "combId str status offerEarlySettlement currentOdds selections { selId str name_ch name_en } } } } } }"
)

# HKJC tournament code / Chinese / English name -> FootballAnalyzer canonical league code
HKJC_TOURNAMENT_MAP: dict[str, str] = {
    "EPL": "E0",
    "ENG PREMIER": "E0",
    "PREMIER LEAGUE": "E0",
    "英超": "E0",
    "英格蘭超級聯賽": "E0",
    "SFL": "SP1",
    "SPA DIVISION 1": "SP1",
    "LA LIGA": "SP1",
    "西甲": "SP1",
    "西班牙甲組聯賽": "SP1",
    "ISA": "I1",
    "ITA DIVISION 1": "I1",
    "SERIE A": "I1",
    "意甲": "I1",
    "意大利甲組聯賽": "I1",
    "GSL": "D1",
    "GER DIVISION 1": "D1",
    "BUNDESLIGA": "D1",
    "德甲": "D1",
    "德國甲組聯賽": "D1",
    "ECH": "E1",
    "CHAMPIONSHIP": "E1",
    "英冠": "E1",
    "EL1": "E2",
    "LEAGUE ONE": "E2",
    "英甲": "E2",
    "SD2": "SP2",
    "LA LIGA 2": "SP2",
    "西乙": "SP2",
    "JPL": "J1",
    "J1 LEAGUE": "J1",
    "日職": "J1",
    "日本職業聯賽": "J1",
    "AL": "AUS",
    "A-LEAGUE": "AUS",
    "澳職": "AUS",
    "澳洲職業聯賽": "AUS",
    "UCL": "UCL",
    "UEFA CHAMPIONS LEAGUE": "UCL",
    "歐聯": "UCL",
    "歐洲聯賽冠軍盃": "UCL",
    "UEL": "UEL",
    "UEFA EUROPA LEAGUE": "UEL",
    "歐霸": "UEL",
    "歐霸盃": "UEL",
    "FAC": "FA",
    "FA CUP": "FA",
    "英足總盃": "FA",
    "英格蘭足總盃": "FA",
    "ELC": "EFL",
    "EFL CUP": "EFL",
    "CARABAO CUP": "EFL",
    "英聯盃": "EFL",
    "英格蘭聯賽盃": "EFL",
    "ITA": "COPPA",
    "COPPA ITALIA": "COPPA",
    "意大利盃": "COPPA",
    "CDR": "CDR",
    "COPA DEL REY": "CDR",
    "西班牙盃": "CDR",
    "DFB": "DFB",
    "DFB-POKAL": "DFB",
    "德國盃": "DFB",
}


def _build_zh_to_canonical_map() -> dict[str, str]:
    """Invert TEAM_ZH so HKJC Chinese team names map cleanly back to canonical dataset names."""
    inv: dict[str, str] = {}
    for canon, zh in TEAM_ZH.items():
        key = zh.strip().lower()
        # Prefer shorter canonical dataset key (e.g. 'Man City' over 'Manchester City')
        if key not in inv or len(canon) < len(inv[key]):
            inv[key] = canon
    return inv


_ZH_TO_CANONICAL = _build_zh_to_canonical_map()


def _safe_odds_float(val: Any) -> float | None:
    try:
        if val is None or val == "":
            return None
        f = float(str(val).strip())
        return round(f, 3) if 1.01 <= f <= 200.0 else None
    except Exception:
        return None


def parse_hkjc_line_condition(condition: Any) -> float | None:
    """
    Parse HKJC line condition strings into numeric lines:
      - '2.5' -> 2.5
      - '2.5/3.0' or '2.5/3' -> 2.75
      - '-0.5/-1.0' -> -0.75
      - '+0.5/+1.0' -> 0.75
      - '0.0/+0.5' -> 0.25
      - '[+1]' -> 1.0
    """
    if condition is None:
        return None
    s = str(condition).strip().replace("[", "").replace("]", "").replace(" ", "")
    if not s:
        return None
    if "/" in s:
        parts = s.split("/")
        if len(parts) == 2:
            try:
                a = float(parts[0])
                b = float(parts[1])
                return round((a + b) / 2.0, 2)
            except Exception:
                return None
    try:
        return round(float(s), 2)
    except Exception:
        return None


_FEMALE_ZH_RE = re.compile(r"(女足|女子|女聯|女盃|女超)")
_FEMALE_EN_RE = re.compile(
    r"(\(\s*w\s*\)|\b(?:women|women's|womens|ladies|female|girls|alw|wsl|uwcl|nwsl|w-league)\b)",
    re.IGNORECASE,
)
_MALE_ZH_RE = re.compile(r"(男足|男子)")
_MALE_EN_RE = re.compile(r"(\(\s*m\s*\)|\b(?:men|men's|mens)\b)", re.IGNORECASE)
_YOUTH_RESERVE_ZH_RE = re.compile(r"(青年|預備組|後備)")
_YOUTH_RESERVE_EN_RE = re.compile(
    r"\b(?:u-?1[7-9]|u-?2[0-3]|youth|reserves?|b\s*team)\b",
    re.IGNORECASE,
)


def detect_gender(*texts: Any) -> str:
    """
    Classify competition / team gender from one or more labels:
      - 'female'  : contains any women's marker ('女足', '女子', 'Women', 'ALW', '(W)', etc.)
      - 'male'    : contains explicit men's marker ('男足', '男子', 'Men', '(M)')
      - 'unknown' : no explicit gender marker
    Female markers always take highest precedence to enforce strict gender hard-isolation.
    """
    found_male = False
    for raw in texts:
        s = str(raw or "").strip()
        if not s:
            continue
        if _FEMALE_ZH_RE.search(s) or _FEMALE_EN_RE.search(s):
            return "female"
        if _MALE_ZH_RE.search(s) or _MALE_EN_RE.search(s):
            found_male = True
    return "male" if found_male else "unknown"


def _is_youth_or_reserve_label(text: Any) -> bool:
    """Return True for youth (U17–U23) or reserve competitions/teams."""
    s = str(text or "").strip()
    if not s:
        return False
    return bool(_YOUTH_RESERVE_ZH_RE.search(s) or _YOUTH_RESERVE_EN_RE.search(s))


def _is_non_senior_mens_label(text: Any) -> bool:
    """Return True for women's, youth (U17–U23), or reserve competitions/teams."""
    return detect_gender(text) == "female" or _is_youth_or_reserve_label(text)


def _is_match_inplay(raw_match: dict[str, Any]) -> bool:
    """Detect whether an HKJC GraphQL match node is already in-play / finished."""
    status = str(raw_match.get("status") or "").strip().upper()
    if any(tok in status for tok in ("INPLAY", "IN_PLAY", "LIVE", "CLOSED", "COMPLETED", "RESULT")):
        return True
    rr = raw_match.get("runningResult")
    if isinstance(rr, dict) and (rr.get("homeScore") is not None or rr.get("awayScore") is not None):
        return True
    fo_pools = raw_match.get("foPools") or []
    if fo_pools and all(isinstance(p, dict) and p.get("inplay") is True for p in fo_pools):
        return True
    return False


def resolve_hkjc_league_with_gender(tournament: dict[str, Any] | None) -> tuple[str | None, str]:
    """
    Map HKJC tournament metadata to `(canonical_league_code, gender)`.
    Strict gender hard-isolation:
      - Any female tournament ('女足'/'女子'/'Women'/'ALW'/'(W)') returns `(None, 'female')`
        and NEVER falls back to a men's league code (e.g. 'AUS').
      - Matched senior men's leagues return `(league_code, 'male')`.
    """
    if not isinstance(tournament, dict):
        return None, "unknown"
    raw_fields = [
        tournament.get("code"),
        tournament.get("name_ch"),
        tournament.get("shortName_ch"),
        tournament.get("name_en"),
        tournament.get("shortName_en"),
    ]
    tourn_gender = detect_gender(*raw_fields)
    if tourn_gender == "female":
        return None, "female"
    if any(_is_youth_or_reserve_label(fld) for fld in raw_fields):
        return None, "unknown"
    candidates = [
        str(tournament.get("code") or "").strip().upper(),
        str(tournament.get("name_ch") or "").strip(),
        str(tournament.get("shortName_ch") or "").strip(),
        str(tournament.get("name_en") or "").strip().upper(),
        str(tournament.get("shortName_en") or "").strip().upper(),
    ]
    # 1. Exact match first (highest precision)
    for cand in candidates:
        if cand and cand in HKJC_TOURNAMENT_MAP:
            return HKJC_TOURNAMENT_MAP[cand], "male"
    # 2. Specific tournament phrase contained inside candidate (avoid generic 'CUP' matching 'FA CUP')
    for cand in candidates:
        if not cand or cand in ("CUP", "盃賽", "LEAGUE"):
            continue
        for k, v in HKJC_TOURNAMENT_MAP.items():
            if len(k) >= 4 and k in cand:
                return v, "male"
    return None, tourn_gender


def resolve_hkjc_league(tournament: dict[str, Any] | None) -> str | None:
    """Map HKJC tournament metadata to FootballAnalyzer canonical men's league code."""
    league_code, _ = resolve_hkjc_league_with_gender(tournament)
    return league_code


def _fold_text(s: str) -> str:
    """Lowercase and strip accents/punctuation for robust cross-source team matching (e.g. Cádiz == Cadiz)."""
    norm = unicodedata.normalize("NFKD", str(s or ""))
    ascii_s = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", ascii_s.lower()).strip()


def resolve_hkjc_team_name(
    team_obj: dict[str, Any] | None,
    known_teams: set[str] | None = None,
    expected_gender: str = "male",
) -> str:
    """
    Resolve HKJC team object (`name_ch`, `name_en`) to canonical FootballAnalyzer team name.
    Strict gender hard-isolation:
      - Any female team ('FC悉尼女足', 'Sydney FC (W)', 'Brisbane Roar Women', etc.) NEVER falls
        back to a men's team name when `expected_gender != 'female'` (returns '').
    """
    if not isinstance(team_obj, dict):
        return ""
    name_ch = str(team_obj.get("name_ch") or "").strip()
    name_en = str(team_obj.get("name_en") or "").strip()
    team_gender = detect_gender(name_ch, name_en)
    if team_gender == "female" and expected_gender != "female":
        return ""
    if expected_gender == "female" and team_gender == "male":
        return ""
    if expected_gender == "male" and (_is_youth_or_reserve_label(name_ch) or _is_youth_or_reserve_label(name_en)):
        return ""
    folded_known = {_fold_text(kt): kt for kt in (known_teams or set())}

    # 1. Exact HKJC Chinese match via TEAM_ZH inverse map
    if name_ch:
        ch_hit = _ZH_TO_CANONICAL.get(name_ch.lower())
        if ch_hit:
            if not known_teams or ch_hit in known_teams:
                return ch_hit
            if _fold_text(ch_hit) in folded_known:
                return folded_known[_fold_text(ch_hit)]
            alias_hit = TEAM_NAME_ALIASES.get(ch_hit.lower())
            if alias_hit and (alias_hit in known_teams or _fold_text(alias_hit) in folded_known):
                return folded_known.get(_fold_text(alias_hit), alias_hit)

    # 2. Exact & accent-folded English alias lookup
    if name_en:
        low = _fold_text(name_en)
        if low in TEAM_NAME_ALIASES:
            mapped = TEAM_NAME_ALIASES[low]
            if not known_teams or mapped in known_teams:
                return mapped
            if _fold_text(mapped) in folded_known:
                return folded_known[_fold_text(mapped)]
        if known_teams:
            if low in folded_known:
                return folded_known[low]
            stripped = re.sub(r"\b(fc|afc|cf|sc|ac|as|ss|ssc|ud|cd|rcd|vfb|vfl|tsg|sv)\b", "", low)
            stripped = re.sub(r"\s+", " ", stripped).strip()
            if stripped in folded_known:
                return folded_known[stripped]
            if stripped in TEAM_NAME_ALIASES:
                mapped2 = TEAM_NAME_ALIASES[stripped]
                if mapped2 in known_teams or _fold_text(mapped2) in folded_known:
                    return folded_known.get(_fold_text(mapped2), mapped2)
            # Fuzzy fallback against accent-folded known teams
            hits = difflib.get_close_matches(stripped or low, list(folded_known.keys()), n=1, cutoff=0.72)
            if hits:
                return folded_known[hits[0]]

    return name_en or name_ch


def _parse_kickoff_hkt(kickoff_raw: Any, match_date_raw: Any = None) -> tuple[str, str]:
    """Parse HKJC ISO kickOffTime (e.g. '2026-12-18T20:00:00+08:00') into (YYYY-MM-DD, HH:MM) HKT."""
    s = str(kickoff_raw or "").strip()
    if s:
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=HKT)
            dt_hk = dt.astimezone(HKT)
            return dt_hk.strftime("%Y-%m-%d"), dt_hk.strftime("%H:%M")
        except Exception:
            pass
    md = str(match_date_raw or "").strip()
    if len(md) >= 10:
        return md[:10], ""
    return "", ""


def devig_selection_odds(odds_by_sel: dict[str, float]) -> dict[str, Any]:
    """
    Compute exact overround and de-vigged fair market probabilities for ONE market & ONE line.
    Returns:
      {
        "overround": float,
        "margin_pct": float,
        "fair_probs": {sel: prob},
        "valid": bool,
      }
    """
    valid_odds = {k: float(v) for k, v in odds_by_sel.items() if v is not None and float(v) > 1.0}
    if len(valid_odds) < 2:
        return {"overround": 0.0, "margin_pct": 0.0, "fair_probs": {}, "valid": False}
    inv_sum = sum(1.0 / o for o in valid_odds.values())
    if inv_sum <= 0.0:
        return {"overround": 0.0, "margin_pct": 0.0, "fair_probs": {}, "valid": False}
    fair_probs = {k: round((1.0 / o) / inv_sum, 4) for k, o in valid_odds.items()}
    return {
        "overround": round(inv_sum, 4),
        "margin_pct": round((inv_sum - 1.0) * 100.0, 2),
        "fair_probs": fair_probs,
        "valid": True,
    }


def _normalize_selection_code(odds_type: str, raw_str: str) -> str:
    """Normalize HKJC combination `str` into standardized selection codes."""
    s = str(raw_str or "").strip().upper()
    ot = odds_type.upper()
    if ot in ("HAD", "FHA", "HDC", "HHA"):
        if s in ("H", "HOME", "1"):
            return "H"
        if s in ("D", "DRAW", "X"):
            return "D"
        if s in ("A", "AWAY", "2"):
            return "A"
    if ot in ("HIL", "FHL", "CHL"):
        if s in ("H", "HIGH", "OVER", "O", "大"):
            return "O"
        if s in ("L", "LOW", "UNDER", "U", "細"):
            return "U"
    return s


def parse_hkjc_match_pools(raw_match: dict[str, Any], include_inplay: bool = False) -> dict[str, Any]:
    """
    Parse one raw HKJC GraphQL match node into normalized metadata and de-vigged per-line pools.
    Supports both nested `foPools -> lines -> combinations` and flat `foPools -> combinations` shapes.
    By default (`include_inplay=False`), skips in-play/live odds so pre-match fixtures are never
    polluted by live in-play odds (e.g. 40th-minute 0-0 HT Draw 1.08).
    """
    match_id = str(raw_match.get("id") or raw_match.get("matchId") or "")
    front_id = str(raw_match.get("frontEndId") or "")
    date_str, time_str = _parse_kickoff_hkt(raw_match.get("kickOffTime"), raw_match.get("matchDate"))
    tourn = raw_match.get("tournament") or {}
    home_obj = raw_match.get("homeTeam") or {}
    away_obj = raw_match.get("awayTeam") or {}
    league_code, tourn_gender = resolve_hkjc_league_with_gender(tourn)
    home_gender = detect_gender(home_obj.get("name_ch"), home_obj.get("name_en"))
    away_gender = detect_gender(away_obj.get("name_ch"), away_obj.get("name_en"))
    if "female" in (tourn_gender, home_gender, away_gender):
        match_gender = "female"
        # Strict hard-isolation: a match with any female team/tournament marker must NEVER map to a men's league
        league_code = None
    elif league_code is not None or "male" in (tourn_gender, home_gender, away_gender):
        match_gender = "male"
    else:
        match_gender = "unknown"
    is_inplay = _is_match_inplay(raw_match)

    pools_out: dict[str, list[dict[str, Any]]] = {}
    fo_pools = [] if (is_inplay and not include_inplay) else (raw_match.get("foPools") or raw_match.get("odds") or [])

    for pool in fo_pools:
        if not isinstance(pool, dict):
            continue
        if not include_inplay and pool.get("inplay") is True:
            continue
        ot = str(pool.get("oddsType") or "").strip().upper()
        if not ot:
            continue
        pool_status = str(pool.get("status") or "SELL").upper()
        if pool_status in ("CLOSED", "VOID", "REFUND", "CANCELLED"):
            continue

        # Support both `lines: [...]` and flat `combinations: [...]`
        raw_lines = pool.get("lines")
        if not raw_lines and pool.get("combinations"):
            raw_lines = [
                {
                    "lineId": pool.get("id") or "main",
                    "status": pool_status,
                    "condition": pool.get("condition") or pool.get("line"),
                    "main": True,
                    "combinations": pool.get("combinations"),
                }
            ]

        parsed_lines: list[dict[str, Any]] = []
        for ln in raw_lines or []:
            if not isinstance(ln, dict):
                continue
            ln_status = str(ln.get("status") or "SELL").upper()
            if ln_status in ("CLOSED", "SUSPENDED", "VOID"):
                continue

            line_val = parse_hkjc_line_condition(ln.get("condition"))
            sel_odds: dict[str, float] = {}
            for comb in ln.get("combinations") or []:
                if not isinstance(comb, dict):
                    continue
                c_status = str(comb.get("status") or "SELL").upper()
                if c_status in ("CLOSED", "SUSPENDED", "VOID"):
                    continue
                code = _normalize_selection_code(ot, comb.get("str") or comb.get("selection") or "")
                odd = _safe_odds_float(comb.get("currentOdds") or comb.get("odds"))
                if code and odd is not None:
                    sel_odds[code] = odd

            expected_count = 3 if ot in ("HAD", "FHA", "HHA") else 2
            if len(sel_odds) < expected_count:
                continue

            dv = devig_selection_odds(sel_odds)
            if not dv["valid"]:
                continue

            parsed_lines.append(
                {
                    "line_id": str(ln.get("lineId") or ""),
                    "condition_raw": str(ln.get("condition") or ""),
                    "line": line_val,
                    "main": bool(ln.get("main", False)),
                    "odds": sel_odds,
                    "overround": dv["overround"],
                    "margin_pct": dv["margin_pct"],
                    "fair_probs": dv["fair_probs"],
                }
            )

        if parsed_lines:
            # Prefer main line first, then closest to standard 2.5 / 0.0
            parsed_lines.sort(key=lambda x: (0 if x["main"] else 1, abs(x["line"] or 0.0)))
            pools_out[ot] = parsed_lines

    return {
        "match_id": match_id,
        "front_end_id": front_id,
        "date": date_str,
        "time": time_str,
        "status": str(raw_match.get("status") or ""),
        "is_inplay": is_inplay,
        "gender": match_gender,
        "league": league_code,
        "tournament_code": str(tourn.get("code") or ""),
        "tournament_zh": str(tourn.get("name_ch") or tourn.get("name_en") or ""),
        "home_team_obj": home_obj,
        "away_team_obj": away_obj,
        "home_team_zh": str(home_obj.get("name_ch") or home_obj.get("name_en") or ""),
        "away_team_zh": str(away_obj.get("name_ch") or away_obj.get("name_en") or ""),
        "pools": pools_out,
    }


def _load_graphql_query(custom_query: str | None = None) -> str:
    if custom_query:
        return custom_query
    q_file = os.environ.get("HKJC_GRAPHQL_QUERY_FILE", "").strip()
    if q_file and Path(q_file).exists():
        return Path(q_file).read_text(encoding="utf-8").strip()
    return DEFAULT_MATCH_LIST_QUERY


class HKJCFootballClient:
    """Resilient batched HKJC Football GraphQL client with retry, backoff, throttling & mock injection."""

    def __init__(
        self,
        endpoint: str = HKJC_GRAPHQL_URL,
        query: str | None = None,
        pool_batches: tuple[tuple[str, ...], ...] = DEFAULT_POOL_BATCHES,
        page_size: int = 20,
        max_pages: int = 4,
        max_retries: int = 3,
        request_delay_sec: float = 0.75,
        timeout_sec: float = 15.0,
        transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.query = _load_graphql_query(query)
        self.pool_batches = pool_batches
        self.page_size = max(1, int(page_size))
        self.max_pages = max(1, int(max_pages))
        self.max_retries = max(1, int(max_retries))
        self.request_delay_sec = max(0.0, float(request_delay_sec))
        self.timeout_sec = float(timeout_sec)
        self._transport = transport
        self._session = requests.Session() if (requests is not None and transport is None) else None

    def _post_json(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return self._transport(payload)

        req_headers = _build_request_headers(self.endpoint)
        if self._session is not None:
            resp = self._session.post(
                self.endpoint,
                json=payload,
                headers=req_headers,
                timeout=self.timeout_sec,
            )
            resp.raise_for_status()
            return resp.json()

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.endpoint, data=data, headers=req_headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))

    def _query_with_retry(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        """Execute one GraphQL POST with exponential backoff; fail fast on schema/whitelist errors."""
        last_err = ""
        for attempt in range(1, self.max_retries + 1):
            try:
                body = self._post_json(payload)
                errors = body.get("errors")
                if errors:
                    msgs = "; ".join(str(e.get("message", e)) for e in errors[:2])
                    # Do NOT hammer HKJC on non-transient schema/whitelist rejections
                    if "WHITELIST_ERROR" in msgs or "doesn't match the schema" in msgs:
                        return None, f"HKJC GraphQL schema/whitelist rejection: {msgs}"
                    last_err = f"GraphQL error: {msgs}"
                else:
                    return body, None
            except Exception as exc:
                last_err = str(exc)

            if attempt < self.max_retries:
                backoff = (0.8 * (2 ** (attempt - 1))) + random.uniform(0.05, 0.25)
                if self.request_delay_sec > 0:
                    time.sleep(min(backoff, 6.0))
        return None, last_err or "Unknown HKJC GraphQL error"

    def fetch_matches(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        tourn_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Fetch HKJC upcoming football matches across paginated slices and batched pool groups,
        merging pools cleanly by `match.id`.
        """
        merged_raw: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        total_requests = 0

        for batch_idx, pool_batch in enumerate(self.pool_batches):
            odds_types = list(pool_batch)
            for page in range(self.max_pages):
                start_idx = page * self.page_size + 1
                end_idx = (page + 1) * self.page_size
                payload = {
                    "variables": {
                        "fbOddsTypes": odds_types,
                        "fbOddsTypesM": odds_types,
                        "inplayOnly": False,
                        "featuredMatchesOnly": False,
                        "startDate": start_date,
                        "endDate": end_date,
                        "tournIds": tourn_ids,
                        "matchIds": None,
                        "tournId": None,
                        "tournProfileId": None,
                        "subType": None,
                        "startIndex": start_idx,
                        "endIndex": end_idx,
                        "frontEndIds": None,
                        "earlySettlementOnly": False,
                        "showAllMatch": False,
                        "tday": None,
                        "tIdList": None,
                    },
                    "query": self.query,
                }
                if total_requests > 0 and self.request_delay_sec > 0:
                    time.sleep(self.request_delay_sec)
                total_requests += 1

                body, err = self._query_with_retry(payload)
                if err:
                    errors.append(f"batch={odds_types} page={page+1}: {err}")
                    # Stop immediately if core pools fail schema/whitelist, but keep already-fetched matches
                    # if an optional secondary batch (e.g. FHA/FHL) is rejected.
                    if "schema/whitelist" in err and not merged_raw:
                        return {
                            "ok": False,
                            "matches": [],
                            "errors": errors,
                            "requests_sent": total_requests,
                        }
                    break

                data = (body or {}).get("data") or {}
                batch_matches = data.get("matches") or data.get("matchList") or []
                if not batch_matches:
                    break

                for rm in batch_matches:
                    if not isinstance(rm, dict):
                        continue
                    mid = str(rm.get("id") or rm.get("matchId") or "")
                    if not mid:
                        continue
                    if mid not in merged_raw:
                        merged_raw[mid] = dict(rm)
                        merged_raw[mid]["foPools"] = list(rm.get("foPools") or [])
                    else:
                        existing_pools = merged_raw[mid].setdefault("foPools", [])
                        seen_types = {str(p.get("oddsType", "")).upper() for p in existing_pools if isinstance(p, dict)}
                        for p in rm.get("foPools") or []:
                            if isinstance(p, dict) and str(p.get("oddsType", "")).upper() not in seen_types:
                                existing_pools.append(p)
                                seen_types.add(str(p.get("oddsType", "")).upper())

                if len(batch_matches) < self.page_size:
                    break

        parsed = [parse_hkjc_match_pools(rm) for rm in merged_raw.values()]
        parsed.sort(key=lambda x: (x.get("date") or "9999-99-99", x.get("time") or "", x.get("front_end_id") or ""))
        return {
            "ok": len(parsed) > 0 or len(errors) == 0,
            "matches": parsed,
            "errors": errors,
            "requests_sent": total_requests,
        }


def _select_line_for_pool(
    lines: list[dict[str, Any]],
    preferred_line: float | None = None,
) -> dict[str, Any] | None:
    if not lines:
        return None
    if preferred_line is not None:
        for ln in lines:
            if ln.get("line") is not None and abs(float(ln["line"]) - float(preferred_line)) < 0.01:
                return ln
    for ln in lines:
        if ln.get("main"):
            return ln
    return lines[0]


def _check_hkjc_contrarian(
    market_item: dict[str, Any],
    submodels: dict[str, dict[str, float]],
    xg_total: float,
    had_odds: dict[str, float] | None = None,
    hil_odds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    Contrarian High-Volatility Filter aligned with FootballAnalyzer's `check_contrarian_filter`:
    flags going against a low-odds bookmaker favorite when submodels disagree OR xg_total > 2.4
    (especially backing Under against low-odds Over when expected goals > 2.4!).
    """
    def _top_1x2(d: dict[str, float] | None) -> str:
        if not d:
            return "H"
        return max(("H", "D", "A"), key=lambda k: float(d.get(k, 0.0)))

    top_p = _top_1x2(submodels.get("poisson"))
    top_e = _top_1x2(submodels.get("elo"))
    top_m = _top_1x2(submodels.get("ml"))
    unanimous = (top_p == top_e == top_m)

    mtype = str(market_item.get("market") or "")
    sel = str(market_item.get("selection") or "")
    imp_p = market_item.get("implied_prob")
    had = had_odds or {}
    hil = hil_odds or {}

    is_contrarian = False
    reasons: list[str] = []

    if mtype == "OU":
        if sel == "U_GL" and ((hil.get("O") is not None and hil["O"] < 1.85) or (imp_p is not None and imp_p < 0.46)):
            is_contrarian = True
            reasons.append("逆莊家低水大球買細波")
        elif sel == "O_GL" and ((hil.get("U") is not None and hil["U"] < 1.85) or (imp_p is not None and imp_p < 0.46)):
            is_contrarian = True
            reasons.append("逆莊家低水細波買大球")
    elif mtype == "1X2":
        if sel == "H" and had.get("A") is not None and had["A"] < 1.85:
            is_contrarian = True
            reasons.append("逆莊家客勝低水")
        elif sel == "A" and had.get("H") is not None and had["H"] < 1.85:
            is_contrarian = True
            reasons.append("逆莊家主勝低水")
        elif sel == "D" and ((had.get("H") is not None and had["H"] < 1.75) or (had.get("A") is not None and had["A"] < 1.75)):
            is_contrarian = True
            reasons.append("逆莊家低水強隊買和")
    elif mtype == "AH":
        if imp_p is not None and imp_p < 0.46:
            is_contrarian = True
            reasons.append("逆讓球盤低水方向")

    is_volatile = False
    if is_contrarian:
        if not unanimous:
            is_volatile = True
            reasons.append("三子模型存在分歧")
        if xg_total > 2.4:
            is_volatile = True
            reasons.append(f"預期總入球 {xg_total:.2f} > 2.4")

    return {
        "is_contrarian": is_contrarian,
        "is_volatile": is_volatile,
        "submodels_unanimous": unanimous,
        "reason": "；".join(reasons),
    }


def evaluate_hkjc_match_with_analysis(
    parsed_hkjc_match: dict[str, Any],
    model_analysis: dict[str, Any],
    model_weight: float = 0.50,
    min_ev: float = 0.06,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Combine parsed HKJC per-line de-vigged odds with REAL FootballAnalyzer model outputs
    (`LeagueAnalyzer.analyze_match(...)` dict), applying:
      1. Exact per-market / per-line de-vigged market probability (`fair_probs`)
      2. 50% Real Model + 50% De-vigged Market blending (`blended_prob`, `blended_ev`)
      3. High-odds draw / longshot warning (`high_odds_draw_or_longshot_warning`)
      4. Contrarian High-Volatility Filter (e.g. Under against low-odds Over with xg_total > 2.4)
      5. Cup / Elo / xG Mismatch warning (`cup_or_mismatch_warning`)
      6. Strict Parlay Anchor (`is_parlay_anchor`) & High-odds 0.5x Conservative Kelly Discount
    """
    cfg = get_risk_settings(settings)
    pools = parsed_hkjc_match.get("pools") or {}
    league = model_analysis.get("league") or parsed_hkjc_match.get("league") or ""
    home_team = model_analysis.get("home_team") or parsed_hkjc_match.get("home_team_zh") or ""
    away_team = model_analysis.get("away_team") or parsed_hkjc_match.get("away_team_zh") or ""
    home_zh = to_zh(home_team) if home_team else parsed_hkjc_match.get("home_team_zh", "")
    away_zh = to_zh(away_team) if away_team else parsed_hkjc_match.get("away_team_zh", "")

    elo_info = model_analysis.get("elo") or {}
    goals_info = model_analysis.get("goals") or {}
    ens = model_analysis.get("ensemble") or {}
    submodels = model_analysis.get("submodels") or {"poisson": ens, "elo": ens, "ml": ens}

    elo_h = float(elo_info.get("home", 1500.0))
    elo_a = float(elo_info.get("away", 1500.0))
    xg_home = float(goals_info.get("xg_home", 1.35))
    xg_away = float(goals_info.get("xg_away", 1.15))
    xg_total = round(float(goals_info.get("xg_total", xg_home + xg_away)), 2)

    match_risk = assess_match_risk(
        league=league,
        elo_h=elo_h,
        elo_a=elo_a,
        xg_home=xg_home,
        xg_away=xg_away,
        settings=cfg,
    )

    evaluated_markets: list[dict[str, Any]] = []
    ht_evaluated_markets: list[dict[str, Any]] = []
    had_line = _select_line_for_pool(pools.get("HAD") or [])
    hil_line = _select_line_for_pool(pools.get("HIL") or [], preferred_line=2.5)
    hdc_line = _select_line_for_pool(pools.get("HDC") or [])
    chl_line = _select_line_for_pool(pools.get("CHL") or [])
    fha_line = _select_line_for_pool(pools.get("FHA") or [])
    fhl_line = _select_line_for_pool(pools.get("FHL") or [])

    had_odds = had_line["odds"] if had_line else {}
    hil_odds = hil_line["odds"] if hil_line else {}

    def _build_blended_item(
        market: str,
        selection: str,
        label: str,
        raw_model_prob: float,
        hkjc_odds: float,
        fair_market_prob: float,
        overround: float,
        p_push: float = 0.0,
        line_val: float | None = None,
        ah_detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw_p = max(0.01, min(0.99, float(raw_model_prob)))
        mkt_p = max(0.01, min(0.99, float(fair_market_prob)))
        blended_p = max(0.01, min(0.99, model_weight * raw_p + (1.0 - model_weight) * mkt_p))
        active_mass = max(0.05, 1.0 - float(p_push))
        blended_ev = active_mass * (blended_p * float(hkjc_odds) - 1.0)
        raw_ev = active_mass * (raw_p * float(hkjc_odds) - 1.0)

        item: dict[str, Any] = {
            "market": market,
            "selection": selection,
            "label": label,
            "line": line_val,
            "raw_model_prob": round(raw_p, 4),
            "model_prob": round(blended_p, 4),
            "implied_prob": round(mkt_p, 4),
            "fair_odds": round(1.0 / blended_p, 2),
            "book_odds": round(float(hkjc_odds), 2),
            "overround": overround,
            "market_blended": True,
            "raw_ev": round(raw_ev, 4),
            "ev": round(blended_ev, 4),
            "edge": round(blended_p - mkt_p, 4),
            "raw_prob_gap": round(abs(raw_p - mkt_p), 4),
        }
        if ah_detail is not None:
            item["ah_detail"] = ah_detail

        # Apply all risk controls using RAW model vs market gap for extreme EV inflation detection,
        # while computing conservative Kelly on blended EV!
        enriched = enrich_market_risk(
            {**item, "model_prob": round(raw_p, 4), "ev": round(blended_ev, 4)},
            match_risk=match_risk,
            settings=cfg,
        )
        # Preserve blended probability as `model_prob` (and keep `raw_model_prob` explicit)
        enriched["model_prob"] = round(blended_p, 4)
        enriched["raw_model_prob"] = round(raw_p, 4)
        enriched["edge"] = round(blended_p - mkt_p, 4)
        # Also trigger extreme EV warning if raw_ev > +50% on Draw/Longshot even after 50/50 blending
        is_draw = market == "1X2" and selection == "D"
        is_longshot_or_gap = (
            float(hkjc_odds) >= float(cfg["longshot_odds_threshold"])
            or abs(raw_p - mkt_p) >= float(cfg["prob_gap_warning_threshold"])
        )
        if (is_draw or is_longshot_or_gap) and raw_ev > float(cfg["extreme_ev_warning_threshold"]):
            enriched["high_odds_draw_or_longshot_warning"] = True
            enriched["high_volatility_warning"] = True
            warn_msg = (
                f"純模型極端高 EV (+{raw_ev*100:.1f}%／融合 +{blended_ev*100:.1f}%) 警示："
                "請人工覆核賠率來源及模型對和局／冷門之非線性高估"
            )
            if not any("極端高 EV" in w for w in enriched["risk_warnings"]):
                enriched["risk_warnings"].insert(0, warn_msg)
            # Re-apply stricter Kelly cap (1.0%) when warning flipped to True
            stake_f, disc, knote = calc_risk_adjusted_kelly_from_ev(
                ev=blended_ev,
                odds=hkjc_odds,
                high_odds_warning=True,
                settings=cfg,
            )
            enriched["kelly_pct"] = round(stake_f * 100.0, 2)
            enriched["kelly_discounted"] = disc
            enriched["kelly_note"] = knote

        contrarian = _check_hkjc_contrarian(enriched, submodels, xg_total, had_odds=had_odds, hil_odds=hil_odds)
        parlay_eval = evaluate_parlay_anchor(enriched, contrarian, settings=cfg)
        enriched["contrarian"] = contrarian
        enriched["is_parlay_anchor"] = bool(parlay_eval["is_parlay_anchor"])
        enriched["parlay_anchor_reject_reasons"] = parlay_eval["reject_reasons"]
        return enriched

    # 1. HAD (1X2) using real ensemble (Dixon-Coles Poisson + Elo + ML)
    if had_line and ens:
        had_labels = {"H": f"主勝 ({home_zh})", "D": "和局 (Draw)", "A": f"客勝 ({away_zh})"}
        for sel_code in ("H", "D", "A"):
            if sel_code in had_line["odds"] and sel_code in had_line["fair_probs"] and sel_code in ens:
                evaluated_markets.append(
                    _build_blended_item(
                        market="1X2",
                        selection=sel_code,
                        label=had_labels[sel_code],
                        raw_model_prob=float(ens[sel_code]),
                        hkjc_odds=had_line["odds"][sel_code],
                        fair_market_prob=had_line["fair_probs"][sel_code],
                        overround=had_line["overround"],
                    )
                )

    # 2. HIL (Over/Under Goals) using real Dixon-Coles score matrix / ou_table
    if hil_line and hil_line.get("line") is not None:
        line_g = float(hil_line["line"])
        line_g_lbl = hil_line["condition_raw"] or f"{line_g:g}"
        raw_o, raw_u, p_push = _lookup_ou_probs_from_analysis(model_analysis, line_g)
        if raw_o is not None and "O" in hil_line["odds"]:
            evaluated_markets.append(
                _build_blended_item(
                    market="OU",
                    selection="O_GL",
                    label=f"大球 > {line_g_lbl}",
                    raw_model_prob=raw_o,
                    hkjc_odds=hil_line["odds"]["O"],
                    fair_market_prob=hil_line["fair_probs"]["O"],
                    overround=hil_line["overround"],
                    p_push=p_push,
                    line_val=line_g,
                )
            )
        if raw_u is not None and "U" in hil_line["odds"]:
            evaluated_markets.append(
                _build_blended_item(
                    market="OU",
                    selection="U_GL",
                    label=f"細球 < {line_g_lbl}",
                    raw_model_prob=raw_u,
                    hkjc_odds=hil_line["odds"]["U"],
                    fair_market_prob=hil_line["fair_probs"]["U"],
                    overround=hil_line["overround"],
                    p_push=p_push,
                    line_val=line_g,
                )
            )

    # 3. HDC (Asian Handicap) using real Dixon-Coles score matrix / lines_table
    if hdc_line and hdc_line.get("line") is not None:
        line_ah = float(hdc_line["line"])
        line_ah_lbl = hdc_line["condition_raw"] or f"{line_ah:+.2g}"
        ah_h, ah_a = _lookup_ah_evals_from_analysis(model_analysis, line_ah)
        if ah_h is not None and "H" in hdc_line["odds"]:
            evaluated_markets.append(
                _build_blended_item(
                    market="AH",
                    selection="AH_H",
                    label=f"讓球主 ({home_zh} {line_ah_lbl})",
                    raw_model_prob=float(ah_h["eff_prob"]),
                    hkjc_odds=hdc_line["odds"]["H"],
                    fair_market_prob=hdc_line["fair_probs"]["H"],
                    overround=hdc_line["overround"],
                    p_push=float(ah_h.get("p_push", 0.0)),
                    line_val=line_ah,
                    ah_detail=ah_h,
                )
            )
        if ah_a is not None and "A" in hdc_line["odds"]:
            evaluated_markets.append(
                _build_blended_item(
                    market="AH",
                    selection="AH_A",
                    label=f"讓球客 ({away_zh} {-line_ah:+.2g})",
                    raw_model_prob=float(ah_a["eff_prob"]),
                    hkjc_odds=hdc_line["odds"]["A"],
                    fair_market_prob=hdc_line["fair_probs"]["A"],
                    overround=hdc_line["overround"],
                    p_push=float(ah_a.get("p_push", 0.0)),
                    line_val=line_ah,
                    ah_detail=ah_a,
                )
            )

    # 4. CHL (Corners HiLo) using real CornerNegBinModel if available
    corners_info = model_analysis.get("corners") or {}
    if chl_line and chl_line.get("line") is not None and corners_info.get("available"):
        c_line = float(chl_line["line"])
        c_line_lbl = chl_line["condition_raw"] or f"{c_line:g}"
        raw_co, raw_cu, c_push = _lookup_corner_probs_from_analysis(corners_info, c_line)
        if raw_co is not None and "O" in chl_line["odds"]:
            evaluated_markets.append(
                _build_blended_item(
                    market="CORNER",
                    selection="C_O",
                    label=f"角球大 > {c_line_lbl}",
                    raw_model_prob=raw_co,
                    hkjc_odds=chl_line["odds"]["O"],
                    fair_market_prob=chl_line["fair_probs"]["O"],
                    overround=chl_line["overround"],
                    p_push=c_push,
                    line_val=c_line,
                )
            )
        if raw_cu is not None and "U" in chl_line["odds"]:
            evaluated_markets.append(
                _build_blended_item(
                    market="CORNER",
                    selection="C_U",
                    label=f"角球細 < {c_line_lbl}",
                    raw_model_prob=raw_cu,
                    hkjc_odds=chl_line["odds"]["U"],
                    fair_market_prob=chl_line["fair_probs"]["U"],
                    overround=chl_line["overround"],
                    p_push=c_push,
                    line_val=c_line,
                )
            )

    # 5. Half-Time FHA (1X2) & FHL (O/U) evaluated separately so 45m variance never displaces full-time Parlay Anchor
    ht_info = model_analysis.get("halftime") or {}
    ht_probs = ht_info.get("probs") or {}
    if fha_line and ht_probs:
        fha_labels = {
            "H": ("HT_H", f"半場主勝 ({home_zh})"),
            "D": ("HT_D", "半場和局 (HT Draw)"),
            "A": ("HT_A", f"半場客勝 ({away_zh})"),
        }
        for sel_code, (ht_sel, ht_lbl) in fha_labels.items():
            if sel_code in fha_line["odds"] and sel_code in fha_line["fair_probs"] and sel_code in ht_probs:
                ht_evaluated_markets.append(
                    _build_blended_item(
                        market="HT_1X2",
                        selection=ht_sel,
                        label=ht_lbl,
                        raw_model_prob=float(ht_probs[sel_code]),
                        hkjc_odds=fha_line["odds"][sel_code],
                        fair_market_prob=fha_line["fair_probs"][sel_code],
                        overround=fha_line["overround"],
                    )
                )

    if fhl_line and fhl_line.get("line") is not None and ht_info:
        ht_line_g = float(fhl_line["line"])
        ht_line_lbl = fhl_line["condition_raw"] or f"{ht_line_g:g}"
        raw_ho, raw_hu, ht_push = _lookup_ht_ou_probs_from_analysis(ht_info, ht_line_g)
        if raw_ho is not None and "O" in fhl_line["odds"]:
            ht_evaluated_markets.append(
                _build_blended_item(
                    market="HT_OU",
                    selection="HT_O",
                    label=f"半場大 > {ht_line_lbl}",
                    raw_model_prob=raw_ho,
                    hkjc_odds=fhl_line["odds"]["O"],
                    fair_market_prob=fhl_line["fair_probs"]["O"],
                    overround=fhl_line["overround"],
                    p_push=ht_push,
                    line_val=ht_line_g,
                )
            )
        if raw_hu is not None and "U" in fhl_line["odds"]:
            ht_evaluated_markets.append(
                _build_blended_item(
                    market="HT_OU",
                    selection="HT_U",
                    label=f"半場細 < {ht_line_lbl}",
                    raw_model_prob=raw_hu,
                    hkjc_odds=fhl_line["odds"]["U"],
                    fair_market_prob=fhl_line["fair_probs"]["U"],
                    overround=fhl_line["overround"],
                    p_push=ht_push,
                    line_val=ht_line_g,
                )
            )

    best_bet, flagged_longshot = select_best_value_bet(evaluated_markets)
    qualifying_signals = [
        m for m in evaluated_markets if m.get("ev") is not None and float(m["ev"]) >= min_ev
    ]
    qualifying_signals.sort(key=lambda x: float(x["ev"]), reverse=True)

    best_ht_bet, _ = select_best_value_bet(ht_evaluated_markets)
    ht_qualifying_signals = [
        m for m in ht_evaluated_markets if m.get("ev") is not None and float(m["ev"]) >= min_ev
    ]
    ht_qualifying_signals.sort(key=lambda x: float(x["ev"]), reverse=True)

    return {
        "match_id": parsed_hkjc_match.get("match_id", ""),
        "front_end_id": parsed_hkjc_match.get("front_end_id", ""),
        "date": parsed_hkjc_match.get("date", ""),
        "time": parsed_hkjc_match.get("time", ""),
        "league": league,
        "tournament_zh": parsed_hkjc_match.get("tournament_zh") or LEAGUES.get(league, {}).get("name_zh", league),
        "home_team": home_team,
        "away_team": away_team,
        "home_zh": home_zh,
        "away_zh": away_zh,
        "xg_home": xg_home,
        "xg_away": xg_away,
        "xg_total": xg_total,
        "elo_home": elo_h,
        "elo_away": elo_a,
        "match_risk": match_risk,
        "markets": evaluated_markets,
        "qualifying_signals": qualifying_signals,
        "best_value_bet": best_bet,
        "flagged_longshot_bet": flagged_longshot,
        "ht_markets": ht_evaluated_markets,
        "ht_qualifying_signals": ht_qualifying_signals,
        "best_ht_bet": best_ht_bet,
        "is_parlay_anchor": bool(best_bet and best_bet.get("is_parlay_anchor")),
        "high_odds_draw_or_longshot_warning": bool(
            best_bet and best_bet.get("high_odds_draw_or_longshot_warning")
        ),
    }


def _lookup_ou_probs_from_analysis(
    model_analysis: dict[str, Any],
    line: float,
) -> tuple[float | None, float | None, float]:
    """Extract exact raw Over/Under probabilities for `line` from real Dixon-Coles output."""
    goals = model_analysis.get("goals") or {}
    # 1. Exact lookup in precomputed ou_table
    for row in goals.get("ou_table") or []:
        if row.get("line") is not None and abs(float(row["line"]) - line) < 0.01:
            return float(row["over_prob"]), float(row["under_prob"]), float(row.get("push_prob", 0.0))

    # 2. Compute directly from 6x6 score_matrix if available (pure Python, zero numpy needed)
    mat = goals.get("score_matrix")
    if isinstance(mat, list) and mat:
        q = round(line * 4.0)
        l1, l2 = ((q - 1) / 4.0, (q + 1) / 4.0) if q % 2 != 0 else (q / 4.0, q / 4.0)
        tot = sum(float(v) for row in mat for v in row)
        if tot > 0:
            wo = hw_o = po = hl_o = lo = 0.0
            for i, row in enumerate(mat):
                for j, val in enumerate(row):
                    p = float(val) / tot
                    s = i + j
                    r1 = 1 if s > l1 + 1e-6 else (-1 if s < l1 - 1e-6 else 0)
                    r2 = 1 if s > l2 + 1e-6 else (-1 if s < l2 - 1e-6 else 0)
                    if r1 > 0 and r2 > 0:
                        wo += p
                    elif (r1 > 0 and r2 == 0) or (r2 > 0 and r1 == 0):
                        hw_o += p
                    elif r1 == 0 and r2 == 0:
                        po += p
                    elif (r1 < 0 and r2 == 0) or (r2 < 0 and r1 == 0):
                        hl_o += p
                    else:
                        lo += p
            win_eq = wo + 0.5 * hw_o
            loss_eq = lo + 0.5 * hl_o
            act = win_eq + loss_eq
            if act > 1e-6:
                o_p = win_eq / act
                return round(o_p, 4), round(1.0 - o_p, 4), round(po, 4)

    # 3. Fallback to headline raw 2.5 if line == 2.5
    if abs(line - 2.5) < 0.01:
        ro = goals.get("raw_over_25", goals.get("over_25"))
        ru = goals.get("raw_under_25", goals.get("under_25"))
        if ro is not None and ru is not None:
            return float(ro), float(ru), 0.0
    return None, None, 0.0


def _lookup_ah_evals_from_analysis(
    model_analysis: dict[str, Any],
    home_line: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Compute exact Home/Away Asian Handicap probabilities for `home_line` from real score_matrix."""
    ah_info = model_analysis.get("asian_handicap") or {}
    if ah_info.get("line") is not None and abs(float(ah_info["line"]) - home_line) < 0.01:
        if ah_info.get("home_eval") and ah_info.get("away_eval"):
            return ah_info["home_eval"], ah_info["away_eval"]

    goals = model_analysis.get("goals") or {}
    mat = goals.get("score_matrix")
    if not isinstance(mat, list) or not mat:
        return None, None

    tot = sum(float(v) for row in mat for v in row)
    if tot <= 0:
        return None, None

    def _eval_side(side: str) -> dict[str, Any]:
        eff_line = home_line if side == "H" else -home_line
        q = round(eff_line * 4.0)
        l1, l2 = ((q - 1) / 4.0, (q + 1) / 4.0) if q % 2 != 0 else (q / 4.0, q / 4.0)
        pw = phw = pp = phl = pl = 0.0
        for i, row in enumerate(mat):
            for j, val in enumerate(row):
                p = float(val) / tot
                gd = (i - j) if side == "H" else (j - i)
                r1 = 1 if gd + l1 > 1e-6 else (-1 if gd + l1 < -1e-6 else 0)
                r2 = 1 if gd + l2 > 1e-6 else (-1 if gd + l2 < -1e-6 else 0)
                if r1 > 0 and r2 > 0:
                    pw += p
                elif (r1 > 0 and r2 == 0) or (r2 > 0 and r1 == 0):
                    phw += p
                elif r1 == 0 and r2 == 0:
                    pp += p
                elif (r1 < 0 and r2 == 0) or (r2 < 0 and r1 == 0):
                    phl += p
                else:
                    pl += p
        win_eq = pw + 0.5 * phw
        loss_eq = pl + 0.5 * phl
        act = win_eq + loss_eq
        eff_p = (win_eq / act) if act > 1e-6 else 0.5
        return {
            "eff_prob": round(eff_p, 4),
            "p_win": round(pw, 4),
            "p_half_win": round(phw, 4),
            "p_push": round(pp, 4),
            "p_half_loss": round(phl, 4),
            "p_loss": round(pl, 4),
        }

    return _eval_side("H"), _eval_side("A")


def _lookup_corner_probs_from_analysis(
    corners_info: dict[str, Any],
    line: float,
) -> tuple[float | None, float | None, float]:
    for row in corners_info.get("lines_table") or []:
        if row.get("line") is not None and abs(float(row["line"]) - line) < 0.01:
            return float(row["over_prob"]), float(row["under_prob"]), float(row.get("push_prob", 0.0))
    if corners_info.get("line") is not None and abs(float(corners_info["line"]) - line) < 0.01:
        oe = corners_info.get("over_eval") or {}
        ue = corners_info.get("under_eval") or {}
        if oe.get("eff_prob") is not None and ue.get("eff_prob") is not None:
            return float(oe["eff_prob"]), float(ue["eff_prob"]), float(oe.get("p_push", 0.0))
    return None, None, 0.0


def _lookup_ht_ou_probs_from_analysis(
    ht_info: dict[str, Any],
    line: float,
) -> tuple[float | None, float | None, float]:
    """Extract exact raw Half-Time Over/Under probabilities for `line` from HalfTimePoissonModel output."""
    for row in ht_info.get("ou_table") or []:
        if row.get("line") is not None and abs(float(row["line"]) - line) < 0.01:
            return float(row["over_prob"]), float(row["under_prob"]), float(row.get("push_prob", 0.0))

    mat = ht_info.get("score_matrix")
    if isinstance(mat, list) and mat:
        q = round(line * 4.0)
        l1, l2 = ((q - 1) / 4.0, (q + 1) / 4.0) if q % 2 != 0 else (q / 4.0, q / 4.0)
        tot = sum(float(v) for row in mat for v in row)
        if tot > 0:
            wo = hw_o = po = hl_o = lo = 0.0
            for i, row in enumerate(mat):
                for j, val in enumerate(row):
                    p = float(val) / tot
                    s = i + j
                    r1 = 1 if s > l1 + 1e-6 else (-1 if s < l1 - 1e-6 else 0)
                    r2 = 1 if s > l2 + 1e-6 else (-1 if s < l2 - 1e-6 else 0)
                    if r1 > 0 and r2 > 0:
                        wo += p
                    elif (r1 > 0 and r2 == 0) or (r2 > 0 and r1 == 0):
                        hw_o += p
                    elif r1 == 0 and r2 == 0:
                        po += p
                    elif (r1 < 0 and r2 == 0) or (r2 < 0 and r1 == 0):
                        hl_o += p
                    else:
                        lo += p
            win_eq = wo + 0.5 * hw_o
            loss_eq = lo + 0.5 * hl_o
            act = win_eq + loss_eq
            if act > 1e-6:
                o_p = win_eq / act
                return round(o_p, 4), round(1.0 - o_p, 4), round(po, 4)

    if abs(line - 0.5) < 0.01 and ht_info.get("over_05") is not None:
        return float(ht_info["over_05"]), float(ht_info.get("under_05", 1.0 - float(ht_info["over_05"]))), 0.0
    if abs(line - 1.5) < 0.01 and ht_info.get("over_15") is not None:
        return float(ht_info["over_15"]), float(ht_info.get("under_15", 1.0 - float(ht_info["over_15"]))), 0.0
    return None, None, 0.0


def extract_hkjc_fixture_odds(parsed_hkjc_match: dict[str, Any]) -> dict[str, Any]:
    """Convert parsed HKJC pools into the flat odds dict format used by `data_fetcher.py`."""
    pools = parsed_hkjc_match.get("pools") or {}
    had = _select_line_for_pool(pools.get("HAD") or [])
    hil25 = _select_line_for_pool(pools.get("HIL") or [], preferred_line=2.5)
    hdc = _select_line_for_pool(pools.get("HDC") or [])
    chl = _select_line_for_pool(pools.get("CHL") or [])
    fha = _select_line_for_pool(pools.get("FHA") or [])
    fhl = _select_line_for_pool(pools.get("FHL") or [])

    out: dict[str, Any] = {}
    if had:
        out["odds_h"] = had["odds"].get("H")
        out["odds_d"] = had["odds"].get("D")
        out["odds_a"] = had["odds"].get("A")
    if hil25 and hil25.get("line") is not None and abs(float(hil25["line"]) - 2.5) < 0.01:
        out["odds_o25"] = hil25["odds"].get("O")
        out["odds_u25"] = hil25["odds"].get("U")
    if hdc and hdc.get("line") is not None:
        out["ah_line"] = hdc["line"]
        out["odds_ahh"] = hdc["odds"].get("H")
        out["odds_aha"] = hdc["odds"].get("A")
    if chl and chl.get("line") is not None:
        out["corner_line"] = chl["line"]
        out["odds_co"] = chl["odds"].get("O")
        out["odds_cu"] = chl["odds"].get("U")
    if fha:
        out["odds_ht_h"] = fha["odds"].get("H")
        out["odds_ht_d"] = fha["odds"].get("D")
        out["odds_ht_a"] = fha["odds"].get("A")
    if fhl and fhl.get("line") is not None:
        out["ht_ou_line"] = fhl["line"]
        out["odds_ht_o"] = fhl["odds"].get("O")
        out["odds_ht_u"] = fhl["odds"].get("U")
    return out


def run_hkjc_live_scan(
    min_ev: float = 0.06,
    model_weight: float = 0.50,
    client: HKJCFootballClient | None = None,
) -> dict[str, Any]:
    """
    Live end-to-end HKJC football scan powered by REAL `LeagueAnalyzer` models
    (Dixon-Coles Poisson + Elo + MultinomialLogReg ML + CornerNegBinModel).
    """
    from data_fetcher import load_league_matches
    from models import LeagueAnalyzer

    cli = client or HKJCFootballClient()
    fetched = cli.fetch_matches()
    if not fetched.get("matches"):
        return {
            "ok": fetched.get("ok", False),
            "matches_scanned": 0,
            "matches_matched": 0,
            "results": [],
            "errors": fetched.get("errors", []),
            "requests_sent": fetched.get("requests_sent", 0),
        }

    analyzers: dict[str, LeagueAnalyzer] = {}
    known_by_league: dict[str, set[str]] = {}
    results: list[dict[str, Any]] = []

    for pm in fetched["matches"]:
        if pm.get("is_inplay") or pm.get("gender") == "female":
            continue
        lg = pm.get("league")
        if not lg or lg not in LEAGUES:
            continue
        if lg not in analyzers:
            df = load_league_matches(lg)
            if df.empty:
                continue
            analyzers[lg] = LeagueAnalyzer(lg, df)
            known_by_league[lg] = set(analyzers[lg].teams)

        known = known_by_league.get(lg, set())
        home = resolve_hkjc_team_name(pm.get("home_team_obj"), known_teams=known, expected_gender="male")
        away = resolve_hkjc_team_name(pm.get("away_team_obj"), known_teams=known, expected_gender="male")
        if not home or not away or home not in known or away not in known:
            continue

        flat_odds = extract_hkjc_fixture_odds(pm)
        real_an = analyzers[lg].analyze_match(
            home=home,
            away=away,
            odds_h=flat_odds.get("odds_h"),
            odds_d=flat_odds.get("odds_d"),
            odds_a=flat_odds.get("odds_a"),
            odds_o25=flat_odds.get("odds_o25"),
            odds_u25=flat_odds.get("odds_u25"),
            ah_line=flat_odds.get("ah_line"),
            odds_ahh=flat_odds.get("odds_ahh"),
            odds_aha=flat_odds.get("odds_aha"),
            corner_line=flat_odds.get("corner_line"),
            odds_co=flat_odds.get("odds_co"),
            odds_cu=flat_odds.get("odds_cu"),
            odds_ht_h=flat_odds.get("odds_ht_h"),
            odds_ht_d=flat_odds.get("odds_ht_d"),
            odds_ht_a=flat_odds.get("odds_ht_a"),
            ht_ou_line=flat_odds.get("ht_ou_line"),
            odds_ht_o=flat_odds.get("odds_ht_o"),
            odds_ht_u=flat_odds.get("odds_ht_u"),
            match_date=pm.get("date") or None,
        )
        ev_res = evaluate_hkjc_match_with_analysis(
            parsed_hkjc_match=pm,
            model_analysis=real_an,
            model_weight=model_weight,
            min_ev=min_ev,
        )
        results.append(ev_res)

    results.sort(
        key=lambda x: (
            1 if x.get("is_parlay_anchor") else 0,
            x["best_value_bet"]["ev"] if x.get("best_value_bet") else -1.0,
        ),
        reverse=True,
    )
    return {
        "ok": True,
        "matches_scanned": len(fetched["matches"]),
        "matches_matched": len(results),
        "results": results,
        "errors": fetched.get("errors", []),
        "requests_sent": fetched.get("requests_sent", 0),
    }


def build_dry_run_mock_dataset() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    Build realistic HKJC GraphQL mock responses + matching FootballAnalyzer real-shape model outputs
    for offline `--dry-run` verification of parsing, de-vig, 50/50 blending, EV >= +6%, and risk flags.
    """
    raw_matches = [
        {
            "id": "MOCK_EPL_001",
            "frontEndId": "FB1001",
            "matchDate": "2026-12-19",
            "kickOffTime": "2026-12-19T23:00:00+08:00",
            "status": "DEFINED",
            "tournament": {"id": "1", "code": "EPL", "name_en": "Premier League", "name_ch": "英超"},
            "homeTeam": {"id": "10", "name_en": "Arsenal", "name_ch": "阿仙奴"},
            "awayTeam": {"id": "20", "name_en": "Crystal Palace", "name_ch": "水晶宮"},
            "foPools": [
                {
                    "id": "P_HAD_1",
                    "status": "SELL",
                    "oddsType": "HAD",
                    "lines": [
                        {
                            "lineId": "L1",
                            "status": "SELL",
                            "condition": "",
                            "main": True,
                            "combinations": [
                                {"combId": "C1", "str": "H", "status": "SELL", "currentOdds": "1.78"},
                                {"combId": "C2", "str": "D", "status": "SELL", "currentOdds": "3.55"},
                                {"combId": "C3", "str": "A", "status": "SELL", "currentOdds": "4.20"},
                            ],
                        }
                    ],
                },
                {
                    "id": "P_HIL_1",
                    "status": "SELL",
                    "oddsType": "HIL",
                    "lines": [
                        {
                            "lineId": "L2",
                            "status": "SELL",
                            "condition": "2.5",
                            "main": True,
                            "combinations": [
                                {"combId": "C4", "str": "H", "status": "SELL", "currentOdds": "1.72"},
                                {"combId": "C5", "str": "L", "status": "SELL", "currentOdds": "2.02"},
                            ],
                        }
                    ],
                },
            ],
        },
        {
            "id": "MOCK_FA_002",
            "frontEndId": "FB1002",
            "matchDate": "2026-12-20",
            "kickOffTime": "2026-12-20T01:30:00+08:00",
            "status": "DEFINED",
            "tournament": {"id": "50", "code": "FAC", "name_en": "FA Cup", "name_ch": "英足總盃"},
            "homeTeam": {"id": "11", "name_en": "Man City", "name_ch": "曼城"},
            "awayTeam": {"id": "99", "name_en": "Exeter", "name_ch": "埃克塞特"},
            "foPools": [
                {
                    "id": "P_HAD_2",
                    "status": "SELL",
                    "oddsType": "HAD",
                    "lines": [
                        {
                            "lineId": "L10",
                            "status": "SELL",
                            "condition": "",
                            "main": True,
                            "combinations": [
                                {"combId": "C10", "str": "H", "status": "SELL", "currentOdds": "1.10"},
                                {"combId": "C11", "str": "D", "status": "SELL", "currentOdds": "13.00"},
                                {"combId": "C12", "str": "A", "status": "SELL", "currentOdds": "22.00"},
                            ],
                        }
                    ],
                }
            ],
        },
        {
            "id": "MOCK_D1_003",
            "frontEndId": "FB1003",
            "matchDate": "2026-12-20",
            "kickOffTime": "2026-12-20T22:30:00+08:00",
            "status": "DEFINED",
            "tournament": {"id": "4", "code": "GSL", "name_en": "Bundesliga", "name_ch": "德甲"},
            "homeTeam": {"id": "31", "name_en": "Dortmund", "name_ch": "多蒙特"},
            "awayTeam": {"id": "32", "name_en": "Ein Frankfurt", "name_ch": "法蘭克福"},
            "foPools": [
                {
                    "id": "P_HIL_3",
                    "status": "SELL",
                    "oddsType": "HIL",
                    "lines": [
                        {
                            "lineId": "L30",
                            "status": "SELL",
                            "condition": "2.5",
                            "main": True,
                            "combinations": [
                                {"combId": "C30", "str": "H", "status": "SELL", "currentOdds": "1.58"},
                                {"combId": "C31", "str": "L", "status": "SELL", "currentOdds": "2.25"},
                            ],
                        }
                    ],
                }
            ],
        },
    ]

    model_outputs = {
        "MOCK_EPL_001": {
            "league": "E0",
            "home_team": "Arsenal",
            "away_team": "Crystal Palace",
            "elo": {"home": 1735.0, "away": 1595.0, "diff": 140.0},
            "ensemble": {"H": 0.69, "D": 0.19, "A": 0.12},
            "submodels": {
                "poisson": {"H": 0.68, "D": 0.20, "A": 0.12},
                "elo": {"H": 0.70, "D": 0.18, "A": 0.12},
                "ml": {"H": 0.69, "D": 0.19, "A": 0.12},
            },
            "goals": {
                "xg_home": 1.95,
                "xg_away": 0.90,
                "xg_total": 2.85,
                "ou_table": [{"line": 2.5, "over_prob": 0.57, "under_prob": 0.43, "push_prob": 0.0}],
            },
        },
        "MOCK_FA_002": {
            "league": "FA",
            "home_team": "Man City",
            "away_team": "Exeter",
            "elo": {"home": 1820.0, "away": 1420.0, "diff": 400.0},
            "ensemble": {"H": 0.76, "D": 0.17, "A": 0.07},
            "submodels": {
                "poisson": {"H": 0.78, "D": 0.15, "A": 0.07},
                "elo": {"H": 0.75, "D": 0.18, "A": 0.07},
                "ml": {"H": 0.75, "D": 0.18, "A": 0.07},
            },
            "goals": {"xg_home": 2.80, "xg_away": 0.50, "xg_total": 3.30, "ou_table": []},
        },
        "MOCK_D1_003": {
            "league": "D1",
            "home_team": "Dortmund",
            "away_team": "Ein Frankfurt",
            "elo": {"home": 1680.0, "away": 1630.0, "diff": 50.0},
            "ensemble": {"H": 0.48, "D": 0.25, "A": 0.27},
            "submodels": {
                "poisson": {"H": 0.50, "D": 0.24, "A": 0.26},
                "elo": {"H": 0.47, "D": 0.26, "A": 0.27},
                "ml": {"H": 0.44, "D": 0.25, "A": 0.31},
            },
            "goals": {
                "xg_home": 1.65,
                "xg_away": 1.35,
                "xg_total": 3.00,
                "ou_table": [{"line": 2.5, "over_prob": 0.42, "under_prob": 0.58, "push_prob": 0.0}],
            },
        },
    }
    return raw_matches, model_outputs


def run_dry_run_demo(min_ev: float = 0.06, model_weight: float = 0.50) -> list[dict[str, Any]]:
    """Run offline dry-run using mock HKJC GraphQL payloads through the full parser + blender + risk pipeline."""
    raw_matches, model_outputs = build_dry_run_mock_dataset()

    def _mock_transport(payload: dict[str, Any]) -> dict[str, Any]:
        req_types = set((payload.get("variables") or {}).get("fbOddsTypes") or [])
        filtered = []
        for m in raw_matches:
            pools = [p for p in m.get("foPools", []) if p.get("oddsType") in req_types]
            filtered.append({**m, "foPools": pools})
        return {"data": {"matches": filtered}}

    cli = HKJCFootballClient(
        pool_batches=(("HAD",), ("HIL",)),
        page_size=20,
        max_pages=1,
        request_delay_sec=0.0,
        transport=_mock_transport,
    )
    fetched = cli.fetch_matches()
    evaluated: list[dict[str, Any]] = []
    for pm in fetched["matches"]:
        an = model_outputs[pm["match_id"]]
        evaluated.append(
            evaluate_hkjc_match_with_analysis(
                parsed_hkjc_match=pm,
                model_analysis=an,
                model_weight=model_weight,
                min_ev=min_ev,
            )
        )
    return evaluated


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC Football GraphQL Odds Fetcher & 50/50 Risk-Controlled EV Scanner")
    parser.add_argument("--dry-run", action="store_true", help="Run offline mock verification without hitting HKJC")
    parser.add_argument("--min-ev", type=float, default=0.06, help="Minimum EV threshold (default: 0.06 = +6%%)")
    parser.add_argument("--model-weight", type=float, default=0.50, help="Model weight in blend (default: 0.50)")
    args = parser.parse_args()

    if args.dry_run:
        print(f"=== HKJC Football Quant Dry-Run (50/50 融合, EV >= +{args.min_ev*100:.0f}%) ===")
        rows = run_dry_run_demo(min_ev=args.min_ev, model_weight=args.model_weight)
        for r in rows:
            bv = r.get("best_value_bet")
            mr = r.get("match_risk") or {}
            print(f"\n[{r['tournament_zh']}] {r['home_zh']} vs {r['away_zh']} ({r['date']} {r['time']} HKT | xG {r['xg_home']}-{r['xg_away']})")
            if mr.get("cup_or_mismatch_warning"):
                print(f"  🏆 場次風控：{mr['note']}")
            if not bv:
                print("  — 暫無正期望值盤口")
                continue
            anchor_lbl = "🛡️ 過關穩膽" if bv.get("is_parlay_anchor") else "⚠️ 僅單場／非穩膽"
            warn_lbl = " | 🚨 high_odds_draw_or_longshot_warning" if bv.get("high_odds_draw_or_longshot_warning") else ""
            vol_lbl = f" | 逆市場高波動: {bv['contrarian']['reason']}" if bv.get("contrarian", {}).get("is_volatile") else ""
            print(
                f"  🎯 {bv['label']} @{bv['book_odds']:.2f} | 去水 {bv['implied_prob']*100:.1f}% | "
                f"純模型 {bv['raw_model_prob']*100:.1f}% → 融合 {bv['model_prob']*100:.1f}% | "
                f"EV {bv['ev']*100:+.1f}% | 凱利 {bv['kelly_pct']:.2f}% ({anchor_lbl}{warn_lbl}{vol_lbl})"
            )
            if bv.get("risk_warnings"):
                print(f"  ⚠️ 警示：{'；'.join(bv['risk_warnings'])}")
            if not bv.get("is_parlay_anchor") and bv.get("parlay_anchor_reject_reasons"):
                print(f"  ℹ️ 穩膽排除原因：{'；'.join(bv['parlay_anchor_reject_reasons'])}")
        return

    report = run_hkjc_live_scan(min_ev=args.min_ev, model_weight=args.model_weight)
    print(
        f"HKJC 實時掃描完成：抓取 {report['matches_scanned']} 場，"
        f"成功對齊模型 {report['matches_matched']} 場，請求次數 {report['requests_sent']}。"
    )
    if report["errors"]:
        print("注意事項：", "; ".join(report["errors"]))
    for r in report["results"]:
        bv = r.get("best_value_bet")
        if bv and bv["ev"] >= args.min_ev:
            print(
                f"• [{r['tournament_zh']}] {r['home_zh']} vs {r['away_zh']} | "
                f"{bv['label']} @{bv['book_odds']:.2f} | EV +{bv['ev']*100:.1f}% | "
                f"凱利 {bv['kelly_pct']:.2f}% | 穩膽={bv.get('is_parlay_anchor')}"
            )


if __name__ == "__main__":
    main()
