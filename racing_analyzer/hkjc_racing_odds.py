"""Official HKJC Horse Racing Live Win & Place (WIN/PLA) GraphQL Odds Fetcher."""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import random
import re
import sys
import time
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

from data_fetcher import (
    DATA_DIR,
    build_cache_key,
    compute_scratched_hash,
    filter_scratched_runners,
    is_runner_scratched,
    is_scratched_marker,
    load_racecard,
    load_recent_results,
)
from models import (
    _discounted_harville_exotics,
    _discounted_harville_place_probs,
    analyze_full_meeting,
    apply_scratchings_to_race,
    blend_with_market_odds,
    evaluate_banker_overbet_gate,
    format_banker_legs_str,
)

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


def _is_direct_hkjc_endpoint(endpoint: str) -> bool:
    ep = str(endpoint or "").strip().lower()
    return "info.cld.hkjc.com" in ep or "bet.hkjc.com" in ep


def _build_request_headers(endpoint: str) -> dict[str, str]:
    """
    Build request headers tailored to endpoint:
    - Direct HKJC GraphQL requires `Origin`/`Referer: https://bet.hkjc.com`.
    - Cloudflare Worker proxy (`HKJC_PROXY_URL`) injects HKJC headers upstream and blocks
      non-allowlisted browser `Origin` headers (403 Origin Not Allowed), so server-side calls
      must omit `Origin`/`Referer` and include `X-Normalize-Scratchings: 1` (+ optional token).
    """
    headers = dict(HKJC_HEADERS)
    if _is_direct_hkjc_endpoint(endpoint):
        return headers
    headers.pop("Origin", None)
    headers.pop("Referer", None)
    headers["X-Normalize-Scratchings"] = "1"
    proxy_token = os.environ.get("HKJC_PROXY_TOKEN", "").strip()
    if proxy_token:
        headers["X-Proxy-Token"] = proxy_token
    return headers

# Exact live-verified HKJC racing Win/Place GraphQL query (`sp4e_racing_pmPool`)
RACING_PM_POOL_QUERY = (
    "query sp4e_racing_pmPool($date: String, $venueCode: String, $oddsTypes: [OddsType], $raceNo: Int) { "
    "raceMeetings(date: $date, venueCode: $venueCode) { "
    "pmPools(oddsTypes: $oddsTypes, raceNo: $raceNo) { "
    "id status sellStatus oddsType lastUpdateTime oddsLastUpdateTime "
    "guarantee minTicketCost name_en name_ch "
    "leg { number races } "
    "cWinSelections { composite name_ch name_en starters } "
    "oddsNodes { combString oddsValue hotFavourite oddsDropValue "
    "bankerOdds { combString oddsValue } } } } }"
)


def _is_empty_or_dash_odd(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip().upper()
    return s in ("", "-", "---", "N/A", "NULL")


def _is_sentinel_unopened_odd(val: Any) -> bool:
    """Return True if HKJC GraphQL returned its unopened/zero-bet sentinel odd (>= 999)."""
    if val is None:
        return False
    try:
        return float(str(val).strip()) >= 999.0
    except Exception:
        return False


def _safe_odd(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().upper()
    if not s or _is_empty_or_dash_odd(s) or is_scratched_marker(s):
        return None
    try:
        f = float(s)
        # HKJC uses 999 / 999.0 as sentinel for horses with zero bets in an unopened pool
        return round(f, 2) if 1.01 <= f < 999.0 else None
    except Exception:
        return None


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except Exception:
        return None


def _parse_comb_horse_no(comb_str: Any) -> int | None:
    s = str(comb_str or "").strip()
    m = re.match(r"^0*(\d{1,2})$", s)
    return int(m.group(1)) if m else None


def _format_update_time_hkt(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=HKT)
        return dt.astimezone(HKT).strftime("%Y-%m-%d %H:%M HKT")
    except Exception:
        return s


def parse_race_pm_pools(raw_resp: dict[str, Any], race_no: int) -> dict[str, Any]:
    """
    Parse one race's `sp4e_racing_pmPool` GraphQL response into clean Win/Place odds dicts,
    scratched runner numbers (`scratched_nos`), `scratched_hash`, overround, hot-favourite flag,
    and odds-drop (落飛) metrics.
    """
    data = (raw_resp or {}).get("data") or {}
    meetings = data.get("raceMeetings") or []
    win_odds: dict[int, float] = {}
    place_odds: dict[int, float] = {}
    hot_favs: list[int] = []
    odds_drops: dict[int, float] = {}
    explicit_scratched: set[int] = set()
    empty_win_candidates: set[int] = set()
    scratched_reasons: dict[int, str] = {}
    win_nodes_seen: set[int] = set()
    sentinel_999_nos: set[int] = set()
    sell_status = ""
    pool_status = ""
    updated_at = ""

    if meetings and isinstance(meetings[0], dict):
        meeting_obj = meetings[0]
        for pool in meeting_obj.get("pmPools") or []:
            if not isinstance(pool, dict):
                continue
            ot = str(pool.get("oddsType") or "").upper()
            if ot not in ("WIN", "PLA"):
                continue
            if pool.get("sellStatus"):
                sell_status = str(pool["sellStatus"])
            if pool.get("status"):
                pool_status = str(pool["status"])
            upd = pool.get("oddsLastUpdateTime") or pool.get("lastUpdateTime") or ""
            if upd and not updated_at:
                updated_at = _format_update_time_hkt(upd)

            for node in pool.get("oddsNodes") or []:
                if not isinstance(node, dict):
                    continue
                hno = _parse_comb_horse_no(node.get("combString"))
                if hno is None:
                    continue
                if ot == "WIN":
                    win_nodes_seen.add(hno)
                raw_val = node.get("oddsValue")
                if _is_sentinel_unopened_odd(raw_val):
                    sentinel_999_nos.add(hno)
                    continue
                odd = _safe_odd(raw_val)
                if odd is None:
                    if (
                        node.get("scratched") is True
                        or is_scratched_marker(raw_val)
                        or is_scratched_marker(node.get("status"))
                        or is_scratched_marker(node.get("sellStatus"))
                    ):
                        explicit_scratched.add(hno)
                        scratched_reasons.setdefault(
                            hno,
                            f"馬會實盤標示 {str(raw_val or node.get('status') or 'SCR').strip()}",
                        )
                    elif ot == "WIN" and _is_empty_or_dash_odd(raw_val):
                        empty_win_candidates.add(hno)
                    continue
                if ot == "WIN":
                    win_odds[hno] = odd
                    if node.get("hotFavourite"):
                        hot_favs.append(hno)
                    drop_v = _safe_float(node.get("oddsDropValue"))
                    if drop_v is not None and drop_v > 0:
                        odds_drops[hno] = round(drop_v, 1)
                elif ot == "PLA":
                    place_odds[hno] = odd

        # Also inspect runner status objects if the GraphQL response includes `races[].runners[]`
        for r_obj in meeting_obj.get("races") or []:
            if not isinstance(r_obj, dict):
                continue
            r_no_val = r_obj.get("no") or r_obj.get("raceNo") or r_obj.get("race_no")
            if r_no_val is not None and int(r_no_val) != int(race_no):
                continue
            for runner in r_obj.get("runners") or []:
                if not isinstance(runner, dict):
                    continue
                hno = _parse_comb_horse_no(runner.get("no") or runner.get("horseNo") or runner.get("horse_no"))
                if hno is None:
                    continue
                if (
                    runner.get("scratched") is True
                    or is_scratched_marker(runner.get("status"))
                    or is_scratched_marker(runner.get("name_ch"))
                    or is_scratched_marker(runner.get("name_en"))
                ):
                    explicit_scratched.add(hno)
                    scratched_reasons.setdefault(hno, f"馬會馬匹狀態：{runner.get('status') or 'SCR'}")

    # Also honor normalized scratchings injected by hkjc-odds-proxy when requested
    proxy_scr = (raw_resp or {}).get("_proxy_scratchings")
    if isinstance(proxy_scr, dict):
        for h in proxy_scr.get("scratched_nos") or []:
            hno = _parse_comb_horse_no(h)
            if hno is not None:
                explicit_scratched.add(hno)
                scratched_reasons.setdefault(hno, "hkjc-odds-proxy 標示退出")

    pool_is_open = (
        len(win_odds) >= 2
        or sell_status.upper() in ("SELLING", "SELLINGSTARTED", "START_SELL", "STARTSELL", "OPEN")
        or pool_status.upper() in ("SELLINGSTARTED", "START_SELL", "STARTSELL", "OPEN")
    )
    scratched_set = set(explicit_scratched)
    if pool_is_open:
        for hno in empty_win_candidates:
            if hno not in win_odds:
                scratched_set.add(hno)
                scratched_reasons.setdefault(hno, "馬會獨贏池賠率為空／停售")
    # Never classify a runner with active valid WIN odds as scratched
    for hno in win_odds:
        scratched_set.discard(hno)
        scratched_reasons.pop(hno, None)

    scratched_nos = sorted(scratched_set)
    win_overround = round(sum(1.0 / o for o in win_odds.values()), 4) if len(win_odds) >= 4 else None
    # Require genuine pool coverage (at least 50% of active non-scratched nodes have real <999 odds)
    # so unopened pools filled with HKJC '999' sentinels are never treated as live odds.
    active_win_nodes_cnt = max(0, len(win_nodes_seen - scratched_set))
    min_required_valid = max(2, int(active_win_nodes_cnt * 0.5)) if active_win_nodes_cnt >= 4 else 2
    pool_valid_overround = True if len(win_odds) < 4 else (win_overround is not None and win_overround >= 0.50)
    is_available = len(win_odds) >= min_required_valid and pool_valid_overround
    return {
        "race_no": race_no,
        "available": is_available,
        "pool_status": pool_status,
        "sell_status": sell_status,
        "updated_at": updated_at,
        "win_overround": win_overround,
        "win_odds": win_odds if is_available else {},
        "place_odds": place_odds if is_available else {},
        "hot_favs": sorted(set(hot_favs)) if is_available else [],
        "odds_drops": odds_drops if is_available else {},
        "scratched_nos": scratched_nos,
        "scratched_reasons": {str(k): v for k, v in scratched_reasons.items()},
        "scratched_hash": compute_scratched_hash({race_no: scratched_nos}),
        "win_nodes_seen": sorted(win_nodes_seen),
        "sentinel_999_nos": sorted(sentinel_999_nos),
    }


class HKJCRacingOddsClient:
    """Resilient HKJC Horse Racing live Win & Place GraphQL odds client."""

    def __init__(
        self,
        endpoint: str | None = None,
        query: str = RACING_PM_POOL_QUERY,
        max_retries: int = 3,
        request_delay_sec: float = 0.35,
        timeout_sec: float = 14.0,
        transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.endpoint = (
            str(endpoint).strip()
            if endpoint is not None and str(endpoint).strip()
            else (os.environ.get("HKJC_PROXY_URL", "").strip() or HKJC_DIRECT_GRAPHQL_URL)
        )
        self.query = query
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

    def _fetch_race_raw(
        self,
        date_str: str,
        venue_code: str,
        race_no: int,
        odds_types: tuple[str, ...] = ("WIN", "PLA"),
    ) -> tuple[dict[str, Any] | None, str | None]:
        payload = {
            "operationName": "sp4e_racing_pmPool",
            "variables": {
                "date": date_str,
                "venueCode": venue_code,
                "raceNo": int(race_no),
                "oddsTypes": list(odds_types),
            },
            "query": self.query,
        }
        last_err = ""
        for attempt in range(1, self.max_retries + 1):
            try:
                body = self._post_json(payload)
                errors = body.get("errors")
                if errors:
                    msgs = "; ".join(str(e.get("message", e)) for e in errors[:2])
                    if "WHITELIST_ERROR" in msgs or "doesn't match the schema" in msgs:
                        return None, f"HKJC schema/whitelist rejection: {msgs}"
                    last_err = f"GraphQL error: {msgs}"
                else:
                    return body, None
            except Exception as exc:
                last_err = str(exc)

            if attempt < self.max_retries and self.request_delay_sec > 0:
                time.sleep(min(4.0, 0.5 * (2 ** (attempt - 1)) + random.uniform(0.05, 0.2)))
        return None, last_err or "Unknown HKJC racing GraphQL error"

    def fetch_meeting_odds(
        self,
        date_str: str,
        venue_code: str,
        race_numbers: list[int],
    ) -> dict[str, Any]:
        """Fetch live WIN & PLA pools for all specified races of a meeting."""
        by_race: dict[int, dict[str, Any]] = {}
        errors: list[str] = []
        open_races = 0

        for idx, rno in enumerate(sorted(set(int(x) for x in race_numbers))):
            if idx > 0 and self.request_delay_sec > 0:
                time.sleep(self.request_delay_sec)
            raw, err = self._fetch_race_raw(date_str, venue_code, rno)
            if err:
                errors.append(f"R{rno}: {err}")
                if "schema/whitelist" in err:
                    break
                continue
            parsed = parse_race_pm_pools(raw or {}, race_no=rno)
            by_race[rno] = parsed
            if parsed["available"]:
                open_races += 1

        scratched_by_race = {
            rno: info.get("scratched_nos", [])
            for rno, info in by_race.items()
            if info.get("scratched_nos")
        }
        scr_hash = compute_scratched_hash(scratched_by_race)
        now_hkt = datetime.now(HKT)
        return {
            "ok": len(by_race) > 0,
            "date": date_str,
            "venue_code": venue_code,
            "open_races": open_races,
            "total_races_queried": len(race_numbers),
            "by_race": by_race,
            "scratched_by_race": scratched_by_race,
            "scratched_hash": scr_hash,
            "cache_key": build_cache_key(date_str, venue_code, scr_hash),
            "snapshot_timestamp": now_hkt.isoformat(),
            "errors": errors,
            "fetched_at": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        }


def enrich_meeting_with_live_odds(
    analyzed: dict[str, Any],
    odds_payload: dict[str, Any] | None,
    model_weight: float = 0.35,
    min_value_ev: float = 0.05,
) -> dict[str, Any]:
    """
    Overlay live HKJC Win & Place odds AND live scratchings onto `analyze_full_meeting(...)`
    output, filtering scratched runners before probability re-normalization, EV%, Discounted
    Harville place/exotics, and banker/legs invalidation checks.
    """
    m_info = analyzed.get("meeting") or {}
    m_date = str(m_info.get("date") or "")
    m_venue = str(m_info.get("venue_code") or "HK")

    if not odds_payload or not odds_payload.get("by_race"):
        scr_hash = compute_scratched_hash(analyzed)
        analyzed["scratched_hash"] = scr_hash
        analyzed["cache_key"] = build_cache_key(m_date, m_venue, scr_hash)
        if isinstance(analyzed.get("meeting"), dict):
            analyzed["meeting"]["scratched_hash"] = scr_hash
            analyzed["meeting"]["cache_key"] = analyzed["cache_key"]
        analyzed["live_odds_summary"] = {
            "available": False,
            "open_races": 0,
            "fetched_at": (odds_payload or {}).get("fetched_at", ""),
            "scratched_hash": scr_hash,
            "cache_key": analyzed["cache_key"],
            "value_picks": [],
        }
        return analyzed

    by_race = odds_payload.get("by_race") or {}
    all_value_picks: list[dict[str, Any]] = []
    open_races = 0
    any_scratching_applied = False

    for race in analyzed.get("races", []):
        rno = int(race["race_no"])
        r_odds = by_race.get(rno) or by_race.get(str(rno))

        # Collect explicit scratchings from live feed even when pool is suspended/not yet open
        explicit_scr = {int(x) for x in ((r_odds or {}).get("scratched_nos") or []) if int(x) > 0}
        scr_reasons = {
            int(k): str(v)
            for k, v in ((r_odds or {}).get("scratched_reasons") or {}).items()
            if str(k).isdigit()
        }

        if not r_odds or not r_odds.get("available"):
            if explicit_scr:
                apply_scratchings_to_race(race, extra_scratched_nos=explicit_scr, scratched_reasons=scr_reasons)
                any_scratching_applied = True
            race["live_odds_meta"] = {
                "available": False,
                "sell_status": (r_odds or {}).get("sell_status", ""),
                "pool_status": (r_odds or {}).get("pool_status", ""),
                "updated_at": (r_odds or {}).get("updated_at", ""),
                "scratched_nos": race.get("scratched_nos", []),
                "scratched_hash": race.get("scratched_hash", compute_scratched_hash({})),
                "value_horses": [],
            }
            continue

        open_races += 1
        win_map = {int(k): float(v) for k, v in (r_odds.get("win_odds") or {}).items() if _safe_odd(v) is not None}
        pla_map = {int(k): float(v) for k, v in (r_odds.get("place_odds") or {}).items() if _safe_odd(v) is not None}
        hot_set = set(int(x) for x in (r_odds.get("hot_favs") or []))
        drop_map = {int(k): float(v) for k, v in (r_odds.get("odds_drops") or {}).items()}
        sell_st = str(r_odds.get("sell_status") or "").upper()

        # Detect runners absent from an open selling WIN & PLA pool (e.g. HKJC dropped their oddsNode)
        all_runners = race.get("runners", [])
        sentinel_999_set = {int(x) for x in (r_odds.get("sentinel_999_nos") or []) if int(x) > 0}
        inferred_scr: set[int] = set()
        if sell_st in ("SELLING", "SELLINGSTARTED", "START_SELL", "STARTSELL", "OPEN") and len(win_map) >= max(4, int(len(all_runners) * 0.6)):
            for r in all_runners:
                hno = int(r["horse_no"])
                if hno not in win_map and hno not in pla_map and hno not in sentinel_999_set:
                    inferred_scr.add(hno)
                    scr_reasons.setdefault(hno, "馬會實盤獨贏／位置池停售或退出")

        combined_scr = explicit_scr | inferred_scr | {
            int(r["horse_no"]) for r in all_runners if is_runner_scratched(r)
        }
        # Never keep stale odds for a scratched horse
        for hno in combined_scr:
            win_map.pop(hno, None)
            pla_map.pop(hno, None)
            hot_set.discard(hno)
            drop_map.pop(hno, None)

        # Snapshot pre-live recommendations BEFORE applying scratchings so banker/leg invalidation is exact
        prev_rec = dict(race.get("recommendations") or {})
        prev_bk = prev_rec.get("banker") if isinstance(prev_rec.get("banker"), dict) else None
        prev_bk_no = int(prev_bk["horse_no"]) if (prev_bk and prev_bk.get("horse_no") is not None) else None
        prev_bk_name = str(prev_bk.get("horse_name") or "") if prev_bk else ""
        prev_legs_raw = prev_rec.get("legs")
        if isinstance(prev_legs_raw, list) and prev_legs_raw:
            prev_legs = [
                {"horse_no": int(x["horse_no"]), "horse_name": str(x.get("horse_name") or "")}
                for x in prev_legs_raw
                if isinstance(x, dict) and x.get("horse_no") is not None
            ]
        else:
            prev_legs = [
                {"horse_no": int(r["horse_no"]), "horse_name": str(r.get("horse_name") or "")}
                for r in all_runners
                if not r.get("scratched") and int(r["horse_no"]) != prev_bk_no
            ][:3]

        if combined_scr:
            apply_scratchings_to_race(race, extra_scratched_nos=combined_scr, scratched_reasons=scr_reasons)
            any_scratching_applied = True

        active_runners, scratched_runners = filter_scratched_runners(race.get("runners", []))
        if not active_runners:
            race["live_odds_meta"] = {
                "available": False,
                "sell_status": r_odds.get("sell_status", ""),
                "pool_status": r_odds.get("pool_status", ""),
                "updated_at": r_odds.get("updated_at", ""),
                "scratched_nos": race.get("scratched_nos", []),
                "scratched_hash": race.get("scratched_hash", compute_scratched_hash({})),
                "value_horses": [],
            }
            continue

        # Operate on the live runner dicts inside race["runners"] (active subset only)
        active_refs = [r for r in race.get("runners", []) if not is_runner_scratched(r)]
        blended_map = blend_with_market_odds(
            active_refs,
            win_map,
            model_weight=model_weight,
        )

        race_value_horses: list[dict[str, Any]] = []
        for runner in active_refs:
            hno = int(runner["horse_no"])
            w_odd = win_map.get(hno)
            p_odd = pla_map.get(hno)
            bm = blended_map.get(hno)

            runner["live_win_odds"] = w_odd
            runner["live_place_odds"] = p_odd
            runner["hot_favourite"] = hno in hot_set
            runner["odds_drop_value"] = drop_map.get(hno)

            if bm:
                runner["mkt_win_prob"] = bm["mkt_prob"]
                runner["blended_win_prob"] = bm["blended_prob"]
                runner["live_ev"] = bm["ev"]
                runner["live_kelly_pct"] = bm["kelly_pct"]

                # Surface strong late-money (落飛) or hot-fav badges cleanly
                tags = [t for t in (runner.get("tags") or []) if "落飛" not in t.get("text", "") and t.get("text") != "大熱"]
                if runner["odds_drop_value"] and runner["odds_drop_value"] >= 20.0:
                    tags.insert(0, {"text": f"🔥 落飛(-{runner['odds_drop_value']:.0f}%)", "tone": "amber"})
                elif runner["hot_favourite"]:
                    tags.append({"text": "大熱", "tone": "gold"})
                runner["tags"] = tags[:6]

                if bm["ev"] >= min_value_ev and w_odd and 1.8 <= w_odd <= 25.0:
                    pick = {
                        "race_no": rno,
                        "race_name": race.get("race_name", ""),
                        "post_time": race.get("post_time", ""),
                        "distance": race.get("distance"),
                        "horse_no": hno,
                        "horse_name": runner["horse_name"],
                        "win_odds": w_odd,
                        "place_odds": p_odd,
                        "model_prob": runner["win_prob"],
                        "mkt_prob": bm["mkt_prob"],
                        "blended_prob": bm["blended_prob"],
                        "ev": bm["ev"],
                        "kelly_pct": bm["kelly_pct"],
                        "hot_favourite": runner["hot_favourite"],
                        "odds_drop_value": runner["odds_drop_value"],
                    }
                    race_value_horses.append(pick)
                    all_value_picks.append(pick)

        race_value_horses.sort(key=lambda x: x["ev"], reverse=True)

        # Normalize 35/65 blended probabilities strictly across ACTIVE runners
        raw_bp = [
            float(r.get("blended_win_prob") if r.get("blended_win_prob") is not None else r.get("win_prob", 0.05))
            for r in active_refs
        ]
        bp_sum = sum(raw_bp) or 1.0
        norm_bp = [p / bp_sum for p in raw_bp]
        place_spots = 3 if len(active_refs) >= 8 else 2
        race["place_spots"] = place_spots
        blended_pla = _discounted_harville_place_probs(norm_bp, place_spots=place_spots)

        for r, nbp, bpp in zip(active_refs, norm_bp, blended_pla):
            r["blended_win_prob_norm"] = round(nbp, 4)
            r["blended_place_prob"] = round(bpp, 4)

        live_entropy = (
            -sum(p * math.log(max(p, 1e-12)) for p in norm_bp) / math.log(max(2, len(norm_bp)))
            if len(norm_bp) > 1
            else 0.0
        )
        race["live_entropy"] = round(live_entropy, 4)

        # Rank active horses by blended win probability & by market odds
        by_blended = sorted(active_refs, key=lambda x: x.get("blended_win_prob_norm", 0.0), reverse=True)
        odds_ranked_nos = [hno for hno, _ in sorted(win_map.items(), key=lambda kv: kv[1])]

        # Recompute Quinella & Quinella Place using live blended probabilities on active runners ONLY
        quinellas, qp_pairs = _discounted_harville_exotics(
            by_blended,
            top_k=min(6, len(by_blended)),
            prob_key="blended_win_prob_norm",
        )
        rec_cur = race.setdefault("recommendations", {})
        rec_cur["quinella_top"] = quinellas[:4]
        rec_cur["qp_top"] = qp_pairs[:4]

        # Banker & leg invalidation tracking across live scratchings
        banker_invalidated = bool(
            rec_cur.get("banker_invalidated")
            or (prev_bk_no is not None and prev_bk_no in combined_scr)
        )
        scratched_banker = rec_cur.get("scratched_banker")
        if prev_bk_no is not None and prev_bk_no in combined_scr:
            scratched_banker = {"horse_no": prev_bk_no, "horse_name": prev_bk_name}

        review_alert = ""
        if banker_invalidated and scratched_banker:
            review_alert = (
                f"原推薦重心膽 #{scratched_banker['horse_no']} {scratched_banker['horse_name']} 已退出，"
                f"本場需重新審視（已停用舊飛並改以活躍馬重算）"
            )

        top_b = by_blended[0] if by_blended else None
        sec_b = by_blended[1] if len(by_blended) > 1 else None
        new_legs_runners = by_blended[1:4]
        new_legs_objs = [{"horse_no": int(x["horse_no"]), "horse_name": x["horse_name"]} for x in new_legs_runners]
        prev_legs_nos = {x["horse_no"] for x in prev_legs}
        scratched_legs = [x for x in prev_legs if x["horse_no"] in combined_scr]
        replacement_legs = [x for x in new_legs_objs if x["horse_no"] not in prev_legs_nos] if scratched_legs else []
        legs_replaced = bool(scratched_legs)
        legs_replacement_note = ""
        if scratched_legs:
            rem_str = "、".join(f"#{x['horse_no']} {x['horse_name']}" for x in scratched_legs)
            if replacement_legs:
                rep_str = "、".join(f"#{x['horse_no']} {x['horse_name']}" for x in replacement_legs)
                legs_replacement_note = f"原拖腳 {rem_str} 已退出，已自動剔除並替換為 {rep_str}"
            else:
                legs_replacement_note = f"原拖腳 {rem_str} 已退出，已自動剔除"

        if top_b:
            bk_no = int(top_b["horse_no"])
            bk_odd = win_map.get(bk_no)
            bk_pla_odd = pla_map.get(bk_no)
            mkt_rank = (odds_ranked_nos.index(bk_no) + 1) if bk_no in odds_ranked_nos else 99
            b_margin = round(
                float(top_b.get("blended_win_prob_norm", 0.0))
                - (float(sec_b.get("blended_win_prob_norm", 0.0)) if sec_b else 0.0),
                4,
            )

            # Recompute anchor risk flags strictly for the live-blended top active contender
            risk_flags: list[str] = []
            if banker_invalidated and scratched_banker:
                risk_flags.append(
                    f"原推薦重心膽 #{scratched_banker['horse_no']} {scratched_banker['horse_name']} 已退出（需重新審視，勿沿用舊飛）"
                )
            bk_starts = int(top_b.get("starts_count") or 0)
            debutants_cnt = int(race.get("debutants_count") or 0)
            if bk_starts < 3:
                risk_flags.append(f"少賽經驗（僅跑{bk_starts}仗）")
            if debutants_cnt >= 3:
                risk_flags.append(f"同場{debutants_cnt}匹初出新馬（未露底混戰）")
            if race.get("surface") == "全天候跑道" and top_b.get("is_awt_debut"):
                risk_flags.append("首戰泥地無同場地實績")
            tp = race.get("track_profile") or {}
            if int(tp.get("wetness_level") or 0) >= 2 and top_b.get("is_wet_unproven"):
                risk_flags.append("變化地／大雨變數（重心膽未有濕地實績）")
            if tp.get("wet_track_risk", tp.get("has_rain_or_storm_warning")):
                risk_flags.append("天文台暴雨／風暴警告生效（臨場場地變數高）")
            if top_b.get("post_win_heavy_weight"):
                risk_flags.append("上仗贏馬後負重磅／大幅加分")
            if live_entropy >= 0.945:
                risk_flags.append("實盤混戰（多匹勢均力敵）")
            if mkt_rank > 2 or (bk_odd is not None and bk_odd >= 6.5):
                risk_flags.append(f"市場未完全認同（實盤第{mkt_rank}熱 @{bk_odd:.1f}倍）" if bk_odd else "市場未確認")

            market_agrees = mkt_rank <= 2 and (bk_odd is not None and bk_odd < 6.5)
            base_safe_anchor = bool(
                not banker_invalidated
                and len(risk_flags) == 0
                and market_agrees
                and float(top_b.get("blended_win_prob_norm", 0.0)) >= 0.20
                and b_margin >= 0.04
            )
            margin_score = round(
                float(top_b["score"]) - (float(sec_b["score"]) if sec_b else 0.0), 1
            )

            # Anti-Overbet Banker Gate: block low-odds / negative-edge Win/Q bankers & tally multi-risk downgrades
            gate_info = evaluate_banker_overbet_gate(
                top_b,
                race,
                live_win_odds=bk_odd,
                live_ev=top_b.get("live_ev"),
                base_is_safe_anchor=base_safe_anchor,
                margin_over_2nd=margin_score,
                blended_margin=b_margin,
                banker_invalidated=banker_invalidated,
            )
            if gate_info["is_overbet_no_edge"]:
                ob_flag = "防熱膽倒灶：OVERBET_NO_EDGE（" + "；".join(gate_info["overbet_reasons"]) + "）"
                if not any("OVERBET_NO_EDGE" in x for x in risk_flags):
                    risk_flags.insert(0, ob_flag)
            elif gate_info["downgrade_count"] >= 2:
                dg_flag = (
                    f"防熱膽倒灶降級（符合{gate_info['downgrade_count']}項："
                    + "＋".join(c["label"] for c in gate_info["downgrade_conditions"])
                    + "）"
                )
                if not any("防熱膽倒灶降級" in x for x in risk_flags):
                    risk_flags.append(dg_flag)

            is_safe_anchor = bool(gate_info["is_safe_anchor"])

            rec_bk = {
                "horse_no": bk_no,
                "horse_name": top_b["horse_name"],
                "score": top_b["score"],
                "win_prob": top_b["win_prob"],
                "place_prob": top_b["place_prob"],
                "blended_win_prob": top_b["blended_win_prob_norm"],
                "blended_place_prob": top_b["blended_place_prob"],
                "live_win_odds": bk_odd,
                "live_place_odds": bk_pla_odd,
                "mkt_rank": mkt_rank,
                "market_agrees": market_agrees,
                "fair_win_odds": round(1.0 / max(top_b["blended_win_prob_norm"], 0.005), 1),
                "model_fair_win_odds": gate_info["model_fair_win_odds"],
                "odds_vs_fair_ratio": gate_info["odds_vs_fair_ratio"],
                "model_ev": gate_info["model_ev"],
                "blended_ev": gate_info["blended_ev"],
                "margin_over_2nd": margin_score,
                "blended_margin": b_margin,
                "starts_count": bk_starts,
                "style": top_b.get("style", "未知"),
                "effective_weight": top_b.get("effective_weight"),
                "rating_change": int(top_b.get("rating_change") or 0),
                "post_win_heavy_weight": bool(top_b.get("post_win_heavy_weight")),
                "is_safe_anchor": is_safe_anchor,
                "anchor_risk_flags": risk_flags,
                "gate_status": gate_info["gate_status"],
                "is_overbet_no_edge": gate_info["is_overbet_no_edge"],
                "overbet_reasons": gate_info["overbet_reasons"],
                "allow_win_q_banker": gate_info["allow_win_q_banker"],
                "recommended_action": gate_info["recommended_action"],
                "recommended_play": gate_info["recommended_play"],
                "confidence_tier": gate_info["confidence_tier"],
                "base_confidence_tier": gate_info["base_confidence_tier"],
                "downgrade_conditions": gate_info["downgrade_conditions"],
                "downgrade_codes": gate_info["downgrade_codes"],
                "downgrade_count": gate_info["downgrade_count"],
                "needs_review": banker_invalidated,
            }
            rec_cur["banker"] = rec_bk
            rec_cur["legs"] = new_legs_objs
            pq_legs = [f"{x['horse_no']} {x['horse_name']}" for x in new_legs_runners]
            rec_cur["banker_legs_str"] = format_banker_legs_str(
                bk_no,
                top_b["horse_name"],
                pq_legs,
                gate_info=gate_info,
                banker_invalidated=banker_invalidated,
            )

        # Recompute dark horse strictly from active runners
        dark_horse = None
        for cand in by_blended[2:6]:
            if any(t.get("tone") in ("amber", "gold", "emerald") for t in (cand.get("tags") or [])):
                dark_horse = cand
                break
        if not dark_horse and len(by_blended) >= 4:
            dark_horse = by_blended[3]
        rec_cur["dark_horse"] = (
            {
                "horse_no": int(dark_horse["horse_no"]),
                "horse_name": dark_horse["horse_name"],
                "score": dark_horse.get("score"),
                "win_prob": dark_horse["win_prob"],
                "place_prob": dark_horse["place_prob"],
                "fair_win_odds": dark_horse["fair_win_odds"],
                "tags": [t.get("text", "") for t in (dark_horse.get("tags") or [])[:3]],
            }
            if dark_horse
            else None
        )
        rec_cur["needs_review"] = banker_invalidated
        rec_cur["banker_invalidated"] = banker_invalidated
        rec_cur["scratched_banker"] = scratched_banker
        rec_cur["review_alert"] = review_alert
        rec_cur["legs_replaced"] = legs_replaced
        rec_cur["scratched_legs"] = scratched_legs
        rec_cur["replacement_legs"] = replacement_legs
        rec_cur["legs_replacement_note"] = legs_replacement_note
        race["needs_review"] = banker_invalidated

        race["live_odds_meta"] = {
            "available": True,
            "sell_status": r_odds.get("sell_status", ""),
            "pool_status": r_odds.get("pool_status", ""),
            "updated_at": r_odds.get("updated_at", ""),
            "win_overround": round(sum(1.0 / o for o in win_map.values()), 4) if len(win_map) >= 4 else r_odds.get("win_overround"),
            "win_odds": {str(k): v for k, v in win_map.items()},
            "place_odds": {str(k): v for k, v in pla_map.items()},
            "hot_favs": sorted(hot_set),
            "odds_drops": {str(k): v for k, v in drop_map.items()},
            "scratched_nos": race.get("scratched_nos", []),
            "scratched_hash": race.get("scratched_hash", compute_scratched_hash({})),
            "value_horses": race_value_horses[:3],
        }

    # Re-build & re-rank Day's Best Bets using live blended probabilities + strict anchor safety
    if open_races > 0 or any_scratching_applied:
        rebuilt_best: list[dict[str, Any]] = []
        for r in analyzed.get("races", []):
            rec = r.get("recommendations") or {}
            bk = rec.get("banker")
            if not bk:
                continue
            eff_wp = float(bk.get("blended_win_prob") or bk.get("win_prob") or 0.0)
            eff_ent = float(r.get("live_entropy") if r.get("live_entropy") is not None else (r.get("entropy") or 0.92))
            b_margin = float(bk.get("blended_margin") or 0.0)
            risk_flags = list(bk.get("anchor_risk_flags") or [])
            gate_penalty = 18.0 if bk.get("is_overbet_no_edge") else (int(bk.get("downgrade_count") or 0) * 7.0)
            risk_penalty = len(risk_flags) * 10.0 + gate_penalty + (20.0 if r.get("needs_review") else 0.0)
            conf = round(
                max(5.0, eff_wp * 100.0 + b_margin * 110.0 + (1.0 - eff_ent) * 35.0 - risk_penalty),
                1,
            )
            rebuilt_best.append(
                {
                    "race_no": r["race_no"],
                    "race_name": r["race_name"],
                    "post_time": r["post_time"],
                    "distance": r["distance"],
                    "race_class": r["race_class"],
                    "surface": r.get("surface", "草地"),
                    "going": r.get("going", ""),
                    "pace_type": (r.get("pace") or {}).get("type", ""),
                    "competitiveness": r.get("competitiveness", "形勢均勻"),
                    "debutants_count": int(r.get("debutants_count") or 0),
                    "confidence": conf,
                    **bk,
                    "needs_review": bool(r.get("needs_review")),
                    "banker_invalidated": bool(rec.get("banker_invalidated")),
                    "review_alert": rec.get("review_alert", ""),
                    "legs_replaced": bool(rec.get("legs_replaced")),
                    "legs_replacement_note": rec.get("legs_replacement_note", ""),
                    "scratched_nos": r.get("scratched_nos", []),
                    "legs_str": rec.get("banker_legs_str", ""),
                    "dark_horse": rec.get("dark_horse"),
                }
            )
        rebuilt_best.sort(
            key=lambda x: (
                0 if x.get("needs_review") else 1,
                1 if x.get("is_safe_anchor") else 0,
                1 if x.get("allow_win_q_banker", True) else 0,
                x["confidence"],
            ),
            reverse=True,
        )
        analyzed["best_bets"] = rebuilt_best

    meeting_scr_hash = compute_scratched_hash(analyzed)
    meeting_cache_key = build_cache_key(m_date, m_venue, meeting_scr_hash)
    scr_by_race = {
        str(r["race_no"]): r.get("scratched_nos", [])
        for r in analyzed.get("races", [])
        if r.get("scratched_nos")
    }
    analyzed["scratched_hash"] = meeting_scr_hash
    analyzed["cache_key"] = meeting_cache_key
    if isinstance(analyzed.get("meeting"), dict):
        analyzed["meeting"]["scratched_hash"] = meeting_scr_hash
        analyzed["meeting"]["cache_key"] = meeting_cache_key
    analyzed["scratched_summary"] = {
        "total_scratched": sum(len(v) for v in scr_by_race.values()),
        "by_race": scr_by_race,
        "needs_review_races": [r["race_no"] for r in analyzed.get("races", []) if r.get("needs_review")],
        "legs_replaced_races": [
            r["race_no"]
            for r in analyzed.get("races", [])
            if (r.get("recommendations") or {}).get("legs_replaced")
        ],
    }

    all_value_picks.sort(key=lambda x: x["ev"], reverse=True)
    analyzed["live_odds_summary"] = {
        "available": open_races > 0,
        "open_races": open_races,
        "fetched_at": odds_payload.get("fetched_at", ""),
        "scratched_hash": meeting_scr_hash,
        "cache_key": meeting_cache_key,
        "value_picks": all_value_picks[:8],
    }
    return analyzed


def save_live_odds_cache(odds_payload: dict[str, Any]) -> None:
    with open(DATA_DIR / "live_odds.json", "w", encoding="utf-8") as f:
        json.dump(odds_payload, f, ensure_ascii=False, indent=2)


def load_live_odds_cache() -> dict[str, Any] | None:
    path = DATA_DIR / "live_odds.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def build_dry_run_mock_odds(racecard: dict[str, Any]) -> dict[str, Any]:
    """Generate realistic mock HKJC GraphQL WIN/PLA responses matching cached `racecard.json` for `--dry-run`."""
    races = racecard.get("races", [])
    by_race: dict[int, dict[str, Any]] = {}
    for r in races:
        rno = int(r["race_no"])
        runners = r.get("runners", [])
        n = len(runners)
        nodes_win = []
        nodes_pla = []
        # Deterministic realistic HKJC odds curve (favorite ~2.8 to longshots ~45.0)
        base_odds = [2.8, 4.2, 5.5, 6.8, 8.5, 11.0, 14.0, 18.0, 24.0, 32.0, 45.0, 66.0, 88.0, 99.0]
        for idx, h in enumerate(runners):
            hno = int(h["horse_no"])
            o_win = base_odds[(idx + rno) % min(len(base_odds), max(1, n))]
            o_pla = round(max(1.2, 1.0 + (o_win - 1.0) * 0.30), 1)
            nodes_win.append(
                {
                    "combString": f"{hno:02d}",
                    "oddsValue": str(o_win),
                    "hotFavourite": o_win == min(base_odds[: max(1, n)]),
                    "oddsDropValue": 25 if idx == 2 else 0,
                }
            )
            nodes_pla.append({"combString": f"{hno:02d}", "oddsValue": str(o_pla)})
        raw_resp = {
            "data": {
                "raceMeetings": [
                    {
                        "pmPools": [
                            {
                                "id": f"MOCK_WIN_{rno}",
                                "status": "SELLINGSTARTED",
                                "sellStatus": "SELLING",
                                "oddsType": "WIN",
                                "oddsLastUpdateTime": datetime.now(HKT).isoformat(),
                                "oddsNodes": nodes_win,
                            },
                            {
                                "id": f"MOCK_PLA_{rno}",
                                "status": "SELLINGSTARTED",
                                "sellStatus": "SELLING",
                                "oddsType": "PLA",
                                "oddsLastUpdateTime": datetime.now(HKT).isoformat(),
                                "oddsNodes": nodes_pla,
                            },
                        ]
                    }
                ]
            }
        }
        by_race[rno] = parse_race_pm_pools(raw_resp, race_no=rno)

    m = racecard.get("meeting") or {}
    return {
        "ok": True,
        "date": m.get("date", ""),
        "venue_code": m.get("venue_code", "HV"),
        "open_races": len(by_race),
        "total_races_queried": len(races),
        "by_race": by_race,
        "errors": [],
        "fetched_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC Horse Racing Live Win/Place GraphQL Odds Fetcher")
    parser.add_argument("--dry-run", action="store_true", help="Run offline dry-run with mock HKJC WIN/PLA pools")
    parser.add_argument("--date", default="", help="Override meeting date (YYYY-MM-DD)")
    parser.add_argument("--venue", default="", help="Override venueCode (HV / ST)")
    args = parser.parse_args()

    rc = load_racecard()
    rr = load_recent_results()
    analyzed = analyze_full_meeting(rc, rr)

    if args.dry_run:
        mock_odds = build_dry_run_mock_odds(rc)
        enriched = enrich_meeting_with_live_odds(analyzed, mock_odds)
        summ = enriched["live_odds_summary"]
        print(f"=== HKJC Racing Live Odds Dry-Run ({summ['open_races']} 場實盤模擬) ===")
        for vp in summ["value_picks"][:6]:
            drop_s = f" 🔥落飛-{vp['odds_drop_value']:.0f}%" if vp.get("odds_drop_value") else ""
            print(
                f"• R{vp['race_no']} #{vp['horse_no']} {vp['horse_name']} "
                f"| 獨贏 @{vp['win_odds']:.1f} (位置 @{vp['place_odds']:.1f}) "
                f"| 模型 {vp['model_prob']*100:.1f}% / 去水 {vp['mkt_prob']*100:.1f}% → 35/65融合 {vp['blended_prob']*100:.1f}% "
                f"| EV {vp['ev']*100:+.1f}% | 凱利 {vp['kelly_pct']:.1f}%{drop_s}"
            )
        return

    m = rc.get("meeting") or {}
    date_str = args.date or m.get("date", "")
    venue_code = args.venue or m.get("venue_code", "")
    rnos = [int(r["race_no"]) for r in rc.get("races", [])]
    if not date_str or not venue_code or not rnos:
        print("找不到排位表賽事日期或場地，請先執行 build_static_site.py --refresh。")
        return

    cli = HKJCRacingOddsClient()
    res = cli.fetch_meeting_odds(date_str, venue_code, rnos)
    save_live_odds_cache(res)
    print(
        f"HKJC 賽馬賠率同步完成：{date_str} {venue_code} | "
        f"已開售場數 {res['open_races']}/{res['total_races_queried']}"
    )
    if res["errors"]:
        print("注意事項：", "; ".join(res["errors"]))


if __name__ == "__main__":
    main()
