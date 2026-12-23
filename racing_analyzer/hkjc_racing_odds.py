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

from data_fetcher import DATA_DIR, load_racecard, load_recent_results
from models import _discounted_harville_place_probs, analyze_full_meeting, blend_with_market_odds

HKT = timezone(timedelta(hours=8))

HKJC_GRAPHQL_URL = os.environ.get("HKJC_PROXY_URL", "").strip() or "https://info.cld.hkjc.com/graphql/base/"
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


def _safe_odd(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().upper()
    if not s or s in ("SCR", "---", "-", "N/A"):
        return None
    try:
        f = float(s)
        return round(f, 2) if 1.01 <= f <= 999.0 else None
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
    overround, hot-favourite flag, and odds-drop (落飛) metrics.
    """
    data = (raw_resp or {}).get("data") or {}
    meetings = data.get("raceMeetings") or []
    win_odds: dict[int, float] = {}
    place_odds: dict[int, float] = {}
    hot_favs: list[int] = []
    odds_drops: dict[int, float] = {}
    sell_status = ""
    pool_status = ""
    updated_at = ""

    if meetings and isinstance(meetings[0], dict):
        for pool in meetings[0].get("pmPools") or []:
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
                odd = _safe_odd(node.get("oddsValue"))
                if hno is None or odd is None:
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

    win_overround = round(sum(1.0 / o for o in win_odds.values()), 4) if len(win_odds) >= 4 else None
    return {
        "race_no": race_no,
        "available": len(win_odds) >= 2,
        "pool_status": pool_status,
        "sell_status": sell_status,
        "updated_at": updated_at,
        "win_overround": win_overround,
        "win_odds": win_odds,
        "place_odds": place_odds,
        "hot_favs": sorted(set(hot_favs)),
        "odds_drops": odds_drops,
    }


class HKJCRacingOddsClient:
    """Resilient HKJC Horse Racing live Win & Place GraphQL odds client."""

    def __init__(
        self,
        endpoint: str = HKJC_GRAPHQL_URL,
        query: str = RACING_PM_POOL_QUERY,
        max_retries: int = 3,
        request_delay_sec: float = 0.35,
        timeout_sec: float = 14.0,
        transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.query = query
        self.max_retries = max(1, int(max_retries))
        self.request_delay_sec = max(0.0, float(request_delay_sec))
        self.timeout_sec = float(timeout_sec)
        self._transport = transport
        self._session = requests.Session() if (requests is not None and transport is None) else None

    def _post_json(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return self._transport(payload)
        if self._session is not None:
            resp = self._session.post(
                self.endpoint,
                json=payload,
                headers=HKJC_HEADERS,
                timeout=self.timeout_sec,
            )
            resp.raise_for_status()
            return resp.json()
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.endpoint, data=data, headers=HKJC_HEADERS, method="POST")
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

        return {
            "ok": len(by_race) > 0,
            "date": date_str,
            "venue_code": venue_code,
            "open_races": open_races,
            "total_races_queried": len(race_numbers),
            "by_race": by_race,
            "errors": errors,
            "fetched_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
        }


def enrich_meeting_with_live_odds(
    analyzed: dict[str, Any],
    odds_payload: dict[str, Any] | None,
    model_weight: float = 0.35,
    min_value_ev: float = 0.05,
) -> dict[str, Any]:
    """
    Overlay live HKJC Win & Place odds onto `analyze_full_meeting(...)` output, computing
    de-vigged market probability, 35/65 blended Win probability, live EV%, 1/4 Kelly stake,
    hot-favourite & odds-drop (落飛) badges, and Day's Live Value Picks.
    """
    if not odds_payload or not odds_payload.get("by_race"):
        analyzed["live_odds_summary"] = {
            "available": False,
            "open_races": 0,
            "fetched_at": (odds_payload or {}).get("fetched_at", ""),
            "value_picks": [],
        }
        return analyzed

    by_race = odds_payload.get("by_race") or {}
    all_value_picks: list[dict[str, Any]] = []
    open_races = 0

    for race in analyzed.get("races", []):
        rno = int(race["race_no"])
        r_odds = by_race.get(rno) or by_race.get(str(rno))
        if not r_odds or not r_odds.get("available"):
            race["live_odds_meta"] = {
                "available": False,
                "sell_status": (r_odds or {}).get("sell_status", ""),
                "updated_at": (r_odds or {}).get("updated_at", ""),
                "value_horses": [],
            }
            continue

        open_races += 1
        win_map = {int(k): float(v) for k, v in (r_odds.get("win_odds") or {}).items()}
        pla_map = {int(k): float(v) for k, v in (r_odds.get("place_odds") or {}).items()}
        hot_set = set(int(x) for x in (r_odds.get("hot_favs") or []))
        drop_map = {int(k): float(v) for k, v in (r_odds.get("odds_drops") or {}).items()}

        blended_map = blend_with_market_odds(
            race.get("runners", []),
            win_map,
            model_weight=model_weight,
        )

        race_value_horses: list[dict[str, Any]] = []
        for runner in race.get("runners", []):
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
                tags = list(runner.get("tags") or [])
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

        # v2.1: Normalize 35/65 blended probabilities across the field, compute live entropy
        # & blended Discounted Harville Place probabilities, and re-evaluate anchor safety with market agreement.
        runners_list = race.get("runners", [])
        raw_bp = [
            float(r.get("blended_win_prob") if r.get("blended_win_prob") is not None else r.get("win_prob", 0.05))
            for r in runners_list
        ]
        bp_sum = sum(raw_bp) or 1.0
        norm_bp = [p / bp_sum for p in raw_bp]
        place_spots = int(race.get("place_spots") or (3 if len(runners_list) >= 8 else 2))
        blended_pla = _discounted_harville_place_probs(norm_bp, place_spots=place_spots)

        for r, nbp, bpp in zip(runners_list, norm_bp, blended_pla):
            r["blended_win_prob_norm"] = round(nbp, 4)
            r["blended_place_prob"] = round(bpp, 4)

        live_entropy = (
            -sum(p * math.log(max(p, 1e-12)) for p in norm_bp) / math.log(max(2, len(norm_bp)))
            if len(norm_bp) > 1
            else 0.0
        )
        race["live_entropy"] = round(live_entropy, 4)

        # Rank horses by blended win probability & by market odds
        by_blended = sorted(runners_list, key=lambda x: x.get("blended_win_prob_norm", 0.0), reverse=True)
        odds_ranked_nos = [
            hno for hno, _ in sorted(win_map.items(), key=lambda kv: kv[1])
        ]
        top_b = by_blended[0] if by_blended else None
        sec_b = by_blended[1] if len(by_blended) > 1 else None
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

            # Recompute anchor risk flags strictly for the live-blended top contender
            risk_flags: list[str] = []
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
            if tp.get("has_rain_or_storm_warning"):
                risk_flags.append("天文台暴雨／風暴警告生效（臨場場地變數高）")
            if top_b.get("post_win_heavy_weight"):
                risk_flags.append("上仗贏馬後負重磅／大幅加分")
            if live_entropy >= 0.945:
                risk_flags.append("實盤混戰（多匹勢均力敵）")
            if mkt_rank > 2 or (bk_odd is not None and bk_odd >= 6.5):
                risk_flags.append(f"市場未完全認同（實盤第{mkt_rank}熱 @{bk_odd:.1f}倍）" if bk_odd else "市場未確認")

            market_agrees = mkt_rank <= 2 and (bk_odd is not None and bk_odd < 6.5)
            is_safe_anchor = bool(
                len(risk_flags) == 0
                and market_agrees
                and float(top_b.get("blended_win_prob_norm", 0.0)) >= 0.20
                and b_margin >= 0.04
            )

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
                "margin_over_2nd": round(
                    float(top_b["score"]) - (float(sec_b["score"]) if sec_b else 0.0), 1
                ),
                "blended_margin": b_margin,
                "starts_count": bk_starts,
                "is_safe_anchor": is_safe_anchor,
                "anchor_risk_flags": risk_flags,
            }
            race.setdefault("recommendations", {})["banker"] = rec_bk
            pq_legs = [f"{x['horse_no']} {x['horse_name']}" for x in by_blended[1:4]]
            if pq_legs:
                race["recommendations"]["banker_legs_str"] = (
                    f"{bk_no} {top_b['horse_name']} 膽拖 " + "、".join(pq_legs)
                )

        race["live_odds_meta"] = {
            "available": True,
            "sell_status": r_odds.get("sell_status", ""),
            "updated_at": r_odds.get("updated_at", ""),
            "win_overround": r_odds.get("win_overround"),
            "win_odds": {str(k): v for k, v in win_map.items()},
            "place_odds": {str(k): v for k, v in pla_map.items()},
            "value_horses": race_value_horses[:3],
        }

    # Re-build & re-rank Day's Best Bets using live blended probabilities + strict anchor safety
    if open_races > 0:
        rebuilt_best: list[dict[str, Any]] = []
        for r in analyzed.get("races", []):
            bk = (r.get("recommendations") or {}).get("banker")
            if not bk:
                continue
            eff_wp = float(bk.get("blended_win_prob") or bk.get("win_prob") or 0.0)
            eff_ent = float(r.get("live_entropy") if r.get("live_entropy") is not None else (r.get("entropy") or 0.92))
            b_margin = float(bk.get("blended_margin") or 0.0)
            risk_flags = list(bk.get("anchor_risk_flags") or [])
            risk_penalty = len(risk_flags) * 10.0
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
                    "legs_str": (r.get("recommendations") or {}).get("banker_legs_str", ""),
                    "dark_horse": (r.get("recommendations") or {}).get("dark_horse"),
                }
            )
        rebuilt_best.sort(key=lambda x: (1 if x.get("is_safe_anchor") else 0, x["confidence"]), reverse=True)
        analyzed["best_bets"] = rebuilt_best

    all_value_picks.sort(key=lambda x: x["ev"], reverse=True)
    analyzed["live_odds_summary"] = {
        "available": open_races > 0,
        "open_races": open_races,
        "fetched_at": odds_payload.get("fetched_at", ""),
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
