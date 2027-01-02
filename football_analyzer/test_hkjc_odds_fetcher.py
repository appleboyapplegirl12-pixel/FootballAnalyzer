"""Mock & unit tests for HKJC Football GraphQL fetcher, per-line de-vig, 50/50 blend & risk guardrails."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from hkjc_odds_fetcher import (
    HKJCFootballClient,
    detect_gender,
    devig_selection_odds,
    evaluate_hkjc_match_with_analysis,
    extract_hkjc_fixture_odds,
    parse_hkjc_line_condition,
    parse_hkjc_match_pools,
    resolve_hkjc_league,
    resolve_hkjc_league_with_gender,
    resolve_hkjc_team_name,
    run_dry_run_demo,
)


class TestHKJCOddsParsingAndDevig(unittest.TestCase):
    def test_line_condition_parsing(self) -> None:
        self.assertAlmostEqual(parse_hkjc_line_condition("2.5") or 0, 2.5)
        self.assertAlmostEqual(parse_hkjc_line_condition("2.5/3.0") or 0, 2.75)
        self.assertAlmostEqual(parse_hkjc_line_condition("-0.5/-1.0") or 0, -0.75)
        self.assertAlmostEqual(parse_hkjc_line_condition("+0.5/+1.0") or 0, 0.75)
        self.assertAlmostEqual(parse_hkjc_line_condition("0.0/+0.5") or 0, 0.25)
        self.assertAlmostEqual(parse_hkjc_line_condition("[+1]") or 0, 1.0)
        self.assertIsNone(parse_hkjc_line_condition(""))

    def test_league_and_chinese_team_resolution(self) -> None:
        self.assertEqual(resolve_hkjc_league({"code": "EPL", "name_ch": "英超"}), "E0")
        self.assertEqual(resolve_hkjc_league({"code": "FAC", "name_ch": "英足總盃"}), "FA")
        self.assertEqual(resolve_hkjc_league({"code": "UCL", "name_ch": "歐聯"}), "UCL")
        # Generic cup codes must NOT false-match FA Cup
        self.assertIsNone(resolve_hkjc_league({"code": "CUP", "name_ch": "盃賽"}))

        known = {"Arsenal", "Man City", "Dortmund", "Ein Frankfurt"}
        self.assertEqual(resolve_hkjc_team_name({"name_ch": "阿仙奴", "name_en": "Arsenal FC"}, known), "Arsenal")
        self.assertEqual(resolve_hkjc_team_name({"name_ch": "曼城", "name_en": "Manchester City"}, known), "Man City")
        self.assertEqual(resolve_hkjc_team_name({"name_ch": "法蘭克福", "name_en": "Eintracht Frankfurt"}, known), "Ein Frankfurt")

    def test_devig_selection_odds_exact_overround(self) -> None:
        dv = devig_selection_odds({"H": 1.78, "D": 3.55, "A": 4.20})
        self.assertTrue(dv["valid"])
        expected_overround = 1 / 1.78 + 1 / 3.55 + 1 / 4.20
        self.assertAlmostEqual(dv["overround"], expected_overround, places=3)
        self.assertAlmostEqual(sum(dv["fair_probs"].values()), 1.0, places=3)

        # Incomplete market rejected
        self.assertFalse(devig_selection_odds({"H": 1.80})["valid"])

    def test_parse_hkjc_match_skips_suspended_and_extracts_flat_odds(self) -> None:
        raw = {
            "id": "M99",
            "frontEndId": "FB999",
            "kickOffTime": "2026-12-20T20:00:00+08:00",
            "tournament": {"code": "EPL", "name_ch": "英超"},
            "homeTeam": {"name_ch": "阿仙奴", "name_en": "Arsenal"},
            "awayTeam": {"name_ch": "車路士", "name_en": "Chelsea"},
            "foPools": [
                {
                    "oddsType": "HAD",
                    "status": "SELL",
                    "lines": [
                        {
                            "lineId": "1",
                            "status": "SELL",
                            "condition": "",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "2.05"},
                                {"str": "D", "status": "SELL", "currentOdds": "3.40"},
                                {"str": "A", "status": "SELL", "currentOdds": "3.15"},
                            ],
                        }
                    ],
                },
                {
                    "oddsType": "HDC",
                    "status": "SELL",
                    "lines": [
                        {
                            "lineId": "2",
                            "status": "SUSPENDED",
                            "condition": "-1.0",
                            "main": False,
                            "combinations": [
                                {"str": "H", "status": "SUSPENDED", "currentOdds": "2.40"},
                                {"str": "A", "status": "SUSPENDED", "currentOdds": "1.50"},
                            ],
                        },
                        {
                            "lineId": "3",
                            "status": "SELL",
                            "condition": "-0.5/-1.0",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "1.95"},
                                {"str": "A", "status": "SELL", "currentOdds": "1.85"},
                            ],
                        },
                    ],
                },
            ],
        }
        pm = parse_hkjc_match_pools(raw)
        self.assertEqual(pm["league"], "E0")
        self.assertEqual(pm["date"], "2026-12-20")
        self.assertEqual(pm["time"], "20:00")
        self.assertEqual(len(pm["pools"]["HDC"]), 1)
        self.assertAlmostEqual(pm["pools"]["HDC"][0]["line"], -0.75)

        flat = extract_hkjc_fixture_odds(pm)
        self.assertAlmostEqual(flat["odds_h"], 2.05)
        self.assertAlmostEqual(flat["ah_line"], -0.75)
        self.assertAlmostEqual(flat["odds_ahh"], 1.95)


class TestHKJCClientBatchRetryAndGuardrails(unittest.TestCase):
    def test_batched_merge_and_transient_retry(self) -> None:
        calls = {"n": 0}

        def _transport(payload: dict[str, Any]) -> dict[str, Any]:
            calls["n"] += 1
            ots = (payload.get("variables") or {}).get("fbOddsTypes") or []
            # Simulate 1 transient failure on first call, succeed on retry
            if calls["n"] == 1:
                raise RuntimeError("Transient 503 timeout")
            if "HAD" in ots:
                return {
                    "data": {
                        "matches": [
                            {
                                "id": "M1",
                                "kickOffTime": "2026-12-20T22:00:00+08:00",
                                "tournament": {"code": "EPL", "name_ch": "英超"},
                                "homeTeam": {"name_ch": "利物浦", "name_en": "Liverpool"},
                                "awayTeam": {"name_ch": "愛華頓", "name_en": "Everton"},
                                "foPools": [
                                    {
                                        "oddsType": "HAD",
                                        "status": "SELL",
                                        "lines": [
                                            {
                                                "lineId": "1",
                                                "status": "SELL",
                                                "main": True,
                                                "combinations": [
                                                    {"str": "H", "status": "SELL", "currentOdds": "1.65"},
                                                    {"str": "D", "status": "SELL", "currentOdds": "3.70"},
                                                    {"str": "A", "status": "SELL", "currentOdds": "4.60"},
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                }
            return {
                "data": {
                    "matches": [
                        {
                            "id": "M1",
                            "kickOffTime": "2026-12-20T22:00:00+08:00",
                            "tournament": {"code": "EPL", "name_ch": "英超"},
                            "homeTeam": {"name_ch": "利物浦", "name_en": "Liverpool"},
                            "awayTeam": {"name_ch": "愛華頓", "name_en": "Everton"},
                            "foPools": [
                                {
                                    "oddsType": "HIL",
                                    "status": "SELL",
                                    "lines": [
                                        {
                                            "lineId": "2",
                                            "status": "SELL",
                                            "condition": "2.5",
                                            "main": True,
                                            "combinations": [
                                                {"str": "H", "status": "SELL", "currentOdds": "1.80"},
                                                {"str": "L", "status": "SELL", "currentOdds": "1.90"},
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            }

        cli = HKJCFootballClient(
            pool_batches=(("HAD",), ("HIL",)),
            page_size=20,
            max_pages=2,
            max_retries=3,
            request_delay_sec=0.0,
            transport=_transport,
        )
        res = cli.fetch_matches()
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["matches"]), 1)
        self.assertIn("HAD", res["matches"][0]["pools"])
        self.assertIn("HIL", res["matches"][0]["pools"])
        self.assertEqual(calls["n"], 3)  # 1 fail + 1 retry for HAD + 1 for HIL

    def test_whitelist_error_fails_fast_without_spamming(self) -> None:
        calls = {"n": 0}

        def _wl_transport(_payload: dict[str, Any]) -> dict[str, Any]:
            calls["n"] += 1
            return {"errors": [{"message": "Internal server error - WHITELIST_ERROR"}]}

        cli = HKJCFootballClient(
            pool_batches=(("HAD",), ("HIL",)),
            max_retries=3,
            request_delay_sec=0.0,
            transport=_wl_transport,
        )
        res = cli.fetch_matches()
        self.assertFalse(res["ok"])
        self.assertEqual(calls["n"], 1)  # Immediately stopped on WHITELIST_ERROR

    def test_dry_run_end_to_end_blending_ev6_and_risk_flags(self) -> None:
        rows = run_dry_run_demo(min_ev=0.06, model_weight=0.50)
        self.assertEqual(len(rows), 3)
        by_id = {r["match_id"]: r for r in rows}

        # 1. EPL Arsenal vs Crystal Palace -> clean Parlay Anchor with 50/50 blended EV >= +6%
        epl = by_id["MOCK_EPL_001"]
        bv_epl = epl["best_value_bet"]
        self.assertIsNotNone(bv_epl)
        self.assertEqual(bv_epl["selection"], "H")
        self.assertGreaterEqual(bv_epl["ev"], 0.06)
        self.assertGreaterEqual(bv_epl["model_prob"], 0.55)
        self.assertTrue(bv_epl["is_parlay_anchor"])
        self.assertFalse(bv_epl["high_odds_draw_or_longshot_warning"])

        # 2. FA Cup Man City vs Exeter -> @13.00 Draw triggers high_odds_draw_or_longshot_warning,
        # cup/mismatch warning, discounted Kelly <= 1.0%, and STRICTLY NOT Parlay Anchor!
        fa = by_id["MOCK_FA_002"]
        self.assertTrue(fa["match_risk"]["cup_or_mismatch_warning"])
        bv_fa = fa["best_value_bet"]
        self.assertIsNotNone(bv_fa)
        self.assertEqual(bv_fa["selection"], "D")
        self.assertTrue(bv_fa["high_odds_draw_or_longshot_warning"])
        self.assertFalse(bv_fa["is_parlay_anchor"])
        self.assertTrue(bv_fa["kelly_discounted"])
        self.assertLessEqual(bv_fa["kelly_pct"], 1.0)

        # 3. Bundesliga Dortmund vs Frankfurt -> Under 2.5 against low-odds Over (1.58) with xG 3.00 > 2.4
        # triggers Contrarian High-Volatility Filter and is excluded from Parlay Anchor!
        d1 = by_id["MOCK_D1_003"]
        bv_d1 = d1["best_value_bet"]
        self.assertIsNotNone(bv_d1)
        self.assertEqual(bv_d1["selection"], "U_GL")
        self.assertTrue(bv_d1["contrarian"]["is_contrarian"])
        self.assertTrue(bv_d1["contrarian"]["is_volatile"])
        self.assertIn("預期總入球", bv_d1["contrarian"]["reason"])
        self.assertFalse(bv_d1["is_parlay_anchor"])

    def test_hdc_quarter_line_from_score_matrix(self) -> None:
        raw = {
            "id": "M_HDC",
            "kickOffTime": "2026-12-21T03:00:00+08:00",
            "tournament": {"code": "EPL", "name_ch": "英超"},
            "homeTeam": {"name_ch": "利物浦", "name_en": "Liverpool"},
            "awayTeam": {"name_ch": "狼隊", "name_en": "Wolves"},
            "foPools": [
                {
                    "oddsType": "HDC",
                    "status": "SELL",
                    "lines": [
                        {
                            "lineId": "1",
                            "status": "SELL",
                            "condition": "-0.5/-1.0",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "2.02"},
                                {"str": "A", "status": "SELL", "currentOdds": "1.80"},
                            ],
                        }
                    ],
                }
            ],
        }
        # Simple 3x3 score matrix favoring Home 2-0 / 2-1
        score_mat = [
            [0.05, 0.04, 0.02],
            [0.18, 0.08, 0.03],
            [0.35, 0.18, 0.07],
        ]
        model_an = {
            "league": "E0",
            "home_team": "Liverpool",
            "away_team": "Wolves",
            "elo": {"home": 1740.0, "away": 1590.0},
            "ensemble": {"H": 0.71, "D": 0.17, "A": 0.12},
            "submodels": {
                "poisson": {"H": 0.71, "D": 0.17, "A": 0.12},
                "elo": {"H": 0.70, "D": 0.18, "A": 0.12},
                "ml": {"H": 0.72, "D": 0.16, "A": 0.12},
            },
            "goals": {"xg_home": 2.05, "xg_away": 0.85, "xg_total": 2.90, "score_matrix": score_mat},
        }
        pm = parse_hkjc_match_pools(raw)
        res = evaluate_hkjc_match_with_analysis(pm, model_an, model_weight=0.50, min_ev=0.06)
        bv = res["best_value_bet"]
        self.assertIsNotNone(bv)
        self.assertEqual(bv["market"], "AH")
        self.assertEqual(bv["selection"], "AH_H")
        self.assertGreater(bv["ev"], 0.06)
        self.assertTrue(bv["is_parlay_anchor"])

    def test_halftime_fha_fhl_parsing_blending_and_parlay_exclusion(self) -> None:
        raw = {
            "id": "M_HT1",
            "kickOffTime": "2026-12-23T22:00:00+08:00",
            "tournament": {"code": "EPL", "name_ch": "英超"},
            "homeTeam": {"name_ch": "阿仙奴", "name_en": "Arsenal"},
            "awayTeam": {"name_ch": "富咸", "name_en": "Fulham"},
            "foPools": [
                {
                    "oddsType": "HAD",
                    "status": "SELL",
                    "lines": [
                        {
                            "lineId": "1",
                            "status": "SELL",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "1.75"},
                                {"str": "D", "status": "SELL", "currentOdds": "3.60"},
                                {"str": "A", "status": "SELL", "currentOdds": "4.60"},
                            ],
                        }
                    ],
                },
                {
                    "oddsType": "FHA",
                    "status": "SELL",
                    "lines": [
                        {
                            "lineId": "2",
                            "status": "SELL",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "2.20"},
                                {"str": "D", "status": "SELL", "currentOdds": "2.25"},
                                {"str": "A", "status": "SELL", "currentOdds": "4.80"},
                            ],
                        }
                    ],
                },
                {
                    "oddsType": "FHL",
                    "status": "SELL",
                    "lines": [
                        {
                            "lineId": "3",
                            "status": "SELL",
                            "condition": "1.0/1.5",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "2.15"},
                                {"str": "L", "status": "SELL", "currentOdds": "1.65"},
                            ],
                        }
                    ],
                },
            ],
        }
        pm = parse_hkjc_match_pools(raw)
        self.assertIn("FHA", pm["pools"])
        self.assertIn("FHL", pm["pools"])
        self.assertAlmostEqual(pm["pools"]["FHL"][0]["line"], 1.25)

        flat = extract_hkjc_fixture_odds(pm)
        self.assertAlmostEqual(flat["odds_ht_h"], 2.20)
        self.assertAlmostEqual(flat["odds_ht_d"], 2.25)
        self.assertAlmostEqual(flat["ht_ou_line"], 1.25)
        self.assertAlmostEqual(flat["odds_ht_o"], 2.15)

        # Evaluate with strong fast-start HT probabilities; ensure HT best pick does NOT displace FT anchor
        model_an = {
            "league": "E0",
            "home_team": "Arsenal",
            "away_team": "Fulham",
            "elo": {"home": 1760.0, "away": 1560.0},
            "ensemble": {"H": 0.68, "D": 0.19, "A": 0.13},
            "submodels": {
                "poisson": {"H": 0.68, "D": 0.19, "A": 0.13},
                "elo": {"H": 0.67, "D": 0.20, "A": 0.13},
                "ml": {"H": 0.69, "D": 0.18, "A": 0.13},
            },
            "goals": {"xg_home": 2.15, "xg_away": 0.75, "xg_total": 2.90},
            "halftime": {
                "available": True,
                "xg_home": 1.05,
                "xg_away": 0.35,
                "xg_total": 1.40,
                "probs": {"H": 0.56, "D": 0.31, "A": 0.13},
                "ou_table": [
                    {"line": 1.25, "over_prob": 0.62, "under_prob": 0.38, "push_prob": 0.0},
                ],
            },
        }
        res = evaluate_hkjc_match_with_analysis(pm, model_an, model_weight=0.50, min_ev=0.06)
        self.assertEqual(res["best_value_bet"]["market"], "1X2")  # Full-time untouched
        self.assertEqual(len(res["ht_markets"]), 5)
        hbv = res["best_ht_bet"]
        self.assertIsNotNone(hbv)
        self.assertIn(hbv["market"], ("HT_1X2", "HT_OU"))
        self.assertGreater(hbv["ev"], 0.06)
        # Half-Time bets must NEVER be marked as Parlay Anchor
        self.assertFalse(hbv["is_parlay_anchor"])
        self.assertTrue(any("半場盤口" in r for r in hbv["parlay_anchor_reject_reasons"]))

    def test_optional_ht_batch_whitelist_error_preserves_ft_matches(self) -> None:
        def _mixed_transport(payload: dict[str, Any]) -> dict[str, Any]:
            ots = (payload.get("variables") or {}).get("fbOddsTypes") or []
            if "HAD" in ots:
                return {
                    "data": {
                        "matches": [
                            {
                                "id": "M_KEEP",
                                "kickOffTime": "2026-12-23T22:00:00+08:00",
                                "tournament": {"code": "EPL", "name_ch": "英超"},
                                "homeTeam": {"name_ch": "阿仙奴", "name_en": "Arsenal"},
                                "awayTeam": {"name_ch": "富咸", "name_en": "Fulham"},
                                "foPools": [
                                    {
                                        "oddsType": "HAD",
                                        "status": "SELL",
                                        "lines": [
                                            {
                                                "lineId": "1",
                                                "status": "SELL",
                                                "main": True,
                                                "combinations": [
                                                    {"str": "H", "status": "SELL", "currentOdds": "1.60"},
                                                    {"str": "D", "status": "SELL", "currentOdds": "3.80"},
                                                    {"str": "A", "status": "SELL", "currentOdds": "5.00"},
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                }
            return {"errors": [{"message": "WHITELIST_ERROR"}]}

        cli = HKJCFootballClient(
            pool_batches=(("HAD",), ("FHA",), ("FHL",)),
            max_retries=1,
            request_delay_sec=0.0,
            transport=_mixed_transport,
        )
        res = cli.fetch_matches()
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["matches"]), 1)
        self.assertIn("HAD", res["matches"][0]["pools"])

    def test_reject_womens_youth_and_inplay_matches(self) -> None:
        # Women's & youth tournaments must NEVER map onto senior men's leagues
        self.assertIsNone(
            resolve_hkjc_league({"code": "ALW", "name_en": "A-League Women", "name_ch": "澳洲女子職業聯賽"})
        )
        self.assertIsNone(
            resolve_hkjc_league({"code": "WSL", "name_en": "Women's Super League", "name_ch": "英格蘭女子超級聯賽"})
        )
        self.assertEqual(
            resolve_hkjc_league({"code": "AL", "name_en": "A-League", "name_ch": "澳洲職業聯賽"}),
            "AUS",
        )

        # Women's & youth team names must NEVER fuzzy-match senior men's clubs
        known = {"Sydney FC", "Brisbane Roar FC", "Western Sydney Wanderers FC"}
        self.assertEqual(resolve_hkjc_team_name({"name_en": "Sydney FC (W)", "name_ch": "FC悉尼女足"}, known), "")
        self.assertEqual(resolve_hkjc_team_name({"name_en": "Brisbane Roar Women", "name_ch": "布里斯班獅吼女足"}, known), "")
        self.assertEqual(resolve_hkjc_team_name({"name_en": "Sydney FC", "name_ch": "FC悉尼"}, known), "Sydney FC")

        # In-play match (running score or inplay pools) must be excluded by default
        raw_inplay = {
            "id": "M_LIVE",
            "status": "InPlay",
            "kickOffTime": "2027-01-02T11:15:00+08:00",
            "tournament": {"code": "AL", "name_ch": "澳洲職業聯賽"},
            "homeTeam": {"name_ch": "FC悉尼", "name_en": "Sydney FC"},
            "awayTeam": {"name_ch": "布里斯班獅吼", "name_en": "Brisbane Roar"},
            "runningResult": {"homeScore": 0, "awayScore": 0},
            "foPools": [
                {
                    "oddsType": "FHA",
                    "status": "SELL",
                    "inplay": True,
                    "lines": [
                        {
                            "lineId": "1",
                            "status": "SELL",
                            "condition": "",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "7.15"},
                                {"str": "D", "status": "SELL", "currentOdds": "1.08"},
                                {"str": "A", "status": "SELL", "currentOdds": "11.0"},
                            ],
                        }
                    ],
                }
            ],
        }
        pm_live = parse_hkjc_match_pools(raw_inplay)
        self.assertTrue(pm_live["is_inplay"])
        self.assertEqual(pm_live["pools"], {})
        self.assertEqual(extract_hkjc_fixture_odds(pm_live), {})

    def test_aus_same_day_mens_vs_womens_collision_hard_isolation(self) -> None:
        # 1. Explicit gender classification
        self.assertEqual(detect_gender("女子澳洲職業聯賽"), "female")
        self.assertEqual(detect_gender("ALW", "A-League Women"), "female")
        self.assertEqual(detect_gender("FC悉尼女足"), "female")
        self.assertEqual(detect_gender("Sydney FC (W)"), "female")
        self.assertEqual(detect_gender("男子足球"), "male")
        self.assertEqual(detect_gender("FC悉尼"), "unknown")

        self.assertEqual(
            resolve_hkjc_league_with_gender({"code": "ALW", "name_en": "A-League Women", "name_ch": "女子澳洲職業聯賽"}),
            (None, "female"),
        )
        self.assertEqual(
            resolve_hkjc_league_with_gender({"code": "AL", "name_en": "A-League", "name_ch": "澳洲職業聯賽"}),
            ("AUS", "male"),
        )

        # 2. Same-day double-header (2027-01-02): Women's match & Men's match both returned by HKJC
        womens_same_day_prematch = {
            "id": "M_AUS_W_20270102",
            "status": "Defined",
            "kickOffTime": "2027-01-02T11:15:00+08:00",
            # Even if tournament metadata omitted Women, female team names must STILL trigger hard-isolation!
            "tournament": {"code": "AL", "name_en": "A-League", "name_ch": "澳洲職業聯賽"},
            "homeTeam": {"name_ch": "FC悉尼女足", "name_en": "Sydney FC (W)"},
            "awayTeam": {"name_ch": "布里斯班獅吼女足", "name_en": "Brisbane Roar (W)"},
            "foPools": [
                {
                    "oddsType": "HAD",
                    "status": "SELL",
                    "inplay": False,
                    "lines": [
                        {
                            "lineId": "1",
                            "status": "SELL",
                            "condition": "",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "2.01"},
                                {"str": "D", "status": "SELL", "currentOdds": "2.76"},
                                {"str": "A", "status": "SELL", "currentOdds": "3.50"},
                            ],
                        }
                    ],
                }
            ],
        }
        mens_same_day_prematch = {
            "id": "M_AUS_M_20270102",
            "status": "Defined",
            "kickOffTime": "2027-01-02T16:40:00+08:00",
            "tournament": {"code": "AL", "name_en": "A-League", "name_ch": "澳洲職業聯賽"},
            "homeTeam": {"name_ch": "FC悉尼", "name_en": "Sydney FC"},
            "awayTeam": {"name_ch": "布里斯班獅吼", "name_en": "Brisbane Roar"},
            "foPools": [
                {
                    "oddsType": "HAD",
                    "status": "SELL",
                    "inplay": False,
                    "lines": [
                        {
                            "lineId": "1",
                            "status": "SELL",
                            "condition": "",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "1.54"},
                                {"str": "D", "status": "SELL", "currentOdds": "3.75"},
                                {"str": "A", "status": "SELL", "currentOdds": "4.60"},
                            ],
                        }
                    ],
                },
                {
                    "oddsType": "FHA",
                    "status": "SELL",
                    "inplay": False,
                    "lines": [
                        {
                            "lineId": "2",
                            "status": "SELL",
                            "condition": "",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "2.00"},
                                {"str": "D", "status": "SELL", "currentOdds": "2.28"},
                                {"str": "A", "status": "SELL", "currentOdds": "4.85"},
                            ],
                        }
                    ],
                },
                {
                    "oddsType": "HDC",
                    "status": "SELL",
                    "inplay": False,
                    "lines": [
                        {
                            "lineId": "3",
                            "status": "SELL",
                            "condition": "-0.5/-1.0",
                            "main": True,
                            "combinations": [
                                {"str": "H", "status": "SELL", "currentOdds": "1.82"},
                                {"str": "A", "status": "SELL", "currentOdds": "1.95"},
                            ],
                        }
                    ],
                },
            ],
        }

        pm_w = parse_hkjc_match_pools(womens_same_day_prematch)
        self.assertEqual(pm_w["gender"], "female")
        self.assertIsNone(pm_w["league"])

        pm_m = parse_hkjc_match_pools(mens_same_day_prematch)
        self.assertEqual(pm_m["gender"], "male")
        self.assertEqual(pm_m["league"], "AUS")
        self.assertFalse(pm_m["is_inplay"])

        # Simulate overlay matching onto men's AUS fixture table: Women's match MUST be skipped
        known = {"Sydney FC", "Brisbane Roar FC"}
        merged = {("AUS", "Sydney FC", "Brisbane Roar FC"): {"gender": "male"}}
        for pm in (pm_w, pm_m):
            if pm.get("is_inplay") or pm.get("gender") == "female":
                continue
            lg = pm.get("league")
            if lg != "AUS":
                continue
            h = resolve_hkjc_team_name(pm.get("home_team_obj"), known_teams=known, expected_gender="male")
            a = resolve_hkjc_team_name(pm.get("away_team_obj"), known_teams=known, expected_gender="male")
            if (lg, h, a) in merged:
                merged[(lg, h, a)].update(extract_hkjc_fixture_odds(pm))

        res_fx = merged[("AUS", "Sydney FC", "Brisbane Roar FC")]
        self.assertAlmostEqual(res_fx["odds_h"], 1.54)
        self.assertAlmostEqual(res_fx["odds_d"], 3.75)
        self.assertAlmostEqual(res_fx["odds_a"], 4.60)
        self.assertAlmostEqual(res_fx["odds_ht_h"], 2.00)
        self.assertAlmostEqual(res_fx["ah_line"], -0.75)


if __name__ == "__main__":
    unittest.main()
