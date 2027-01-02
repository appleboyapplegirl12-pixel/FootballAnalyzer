"""Unit & integration tests for HKJC Racing Quant v2."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from backtester import run_walkforward_backtest
from hkjc_racing_odds import (
    HKJCRacingOddsClient,
    build_dry_run_mock_odds,
    enrich_meeting_with_live_odds,
    parse_race_pm_pools,
)
from data_fetcher import (
    _detect_current_race_no,
    _parse_jockey,
    _parse_lbw,
    _parse_race_class,
    _parse_rating_band,
    _parse_time_seconds,
    load_racecard,
    load_recent_results,
    parse_running_style_and_kick,
)
from models import (
    _detect_gear_signal,
    _discounted_harville_exotics,
    _discounted_harville_place_probs,
    _score_draw_bias,
    analyze_full_meeting,
    analyze_race,
    blend_with_market_odds,
    build_history_stats,
)


class TestDataFetcherParsers(unittest.TestCase):
    def test_race_class_prioritizes_numbered_class_over_cup(self) -> None:
        header = "第 5 場 - 香港高爾夫球會百週年紀念盃（讓賽） 第四班 - 1200米 - (60-40)"
        self.assertEqual(_parse_race_class(header), "第四班")
        self.assertEqual(_parse_race_class("香港盃 一級賽 2000米"), "一級賽")

    def test_rating_band_parsing(self) -> None:
        self.assertEqual(_parse_rating_band("評分: 60-40"), ("60-40", 60, 40))
        self.assertEqual(_parse_rating_band("第四班 - 1650米 - (60-40)"), ("60-40", 60, 40))
        self.assertEqual(_parse_rating_band("評分: 80+"), ("80+", None, 80))

    def test_lbw_parsing(self) -> None:
        self.assertEqual(_parse_lbw("-"), 0.0)
        self.assertAlmostEqual(_parse_lbw("鼻位") or 0, 0.05)
        self.assertAlmostEqual(_parse_lbw("短馬頭位") or 0, 0.1)
        self.assertAlmostEqual(_parse_lbw("頸位") or 0, 0.3)
        self.assertAlmostEqual(_parse_lbw("1/2") or 0, 0.5)
        self.assertAlmostEqual(_parse_lbw("1-1/4") or 0, 1.25)
        self.assertAlmostEqual(_parse_lbw("2-3/4") or 0, 2.75)

    def test_running_style_and_late_kick(self) -> None:
        # Mid-race mover to lead should be classified as 領放, not 居中
        style, kick = parse_running_style_and_kick("5 1 1 1 4", 12)
        self.assertEqual(style, "領放")
        self.assertLess(kick, 0.0)

        # Deep closer finishing fast
        style2, kick2 = parse_running_style_and_kick("11 11 10 2", 12)
        self.assertEqual(style2, "後上")
        self.assertGreater(kick2, 0.5)

    def test_jockey_claim_and_time(self) -> None:
        self.assertEqual(_parse_jockey("袁幸堯 (-7)"), ("袁幸堯", 7))
        self.assertAlmostEqual(_parse_time_seconds("2.17.73") or 0, 137.73)
        self.assertAlmostEqual(_parse_time_seconds("1:09.94") or 0, 69.94)

    def test_detect_current_race_no_handles_post_meeting_default_r9(self) -> None:
        class _FakeEl:
            def __init__(self, text: str) -> None:
                self._text = text

            def get_text(self, *_args: object, **_kwargs: object) -> str:
                return self._text

        class _FakeSoup:
            def __init__(self, text: str) -> None:
                self._el = _FakeEl(text)

            def select(self, _sel: str) -> list[_FakeEl]:
                return [self._el]

            def get_text(self, *_args: object, **_kwargs: object) -> str:
                return self._el._text

        self.assertEqual(_detect_current_race_no(_FakeSoup("第 9 場 - 海鵰讓賽 2026年12月16日")), 9)
        self.assertEqual(_detect_current_race_no(_FakeSoup("第 1 場 - 蒼鷺讓賽 2026年12月16日")), 1)


def _build_synthetic_racecard_fixture() -> dict[str, object]:
    """Deterministic self-contained racecard fixture for clean-checkout unit tests (no local cache needed)."""
    jockeys = ["潘頓", "布文", "田泰安", "何澤堯", "艾兆禮", "班德禮", "希威森", "巴度", "董明朗", "梁家俊"]
    trainers = ["蔡約翰", "呂健威", "羅富全", "告東尼", "伍鵬志", "沈集成", "姚本輝", "大衛希斯", "方嘉柏", "廖康銘"]
    races: list[dict[str, object]] = []
    for rno, (dist, post_time) in enumerate([(1200, "18:40"), (1400, "19:10"), (1650, "19:45")], start=1):
        runners = []
        for idx in range(1, 11):
            is_top = idx == 1
            runners.append(
                {
                    "horse_no": idx,
                    "horse_name": f"測試賽駒{rno}_{idx}",
                    "brand_no": f"T{rno}{idx:02d}",
                    "draw": idx,
                    "weight": 124 + (idx % 6) * 2,
                    "jockey": jockeys[(idx - 1) % len(jockeys)],
                    "jockey_allowance": 0,
                    "trainer": trainers[(idx - 1) % len(trainers)],
                    "rating": 66 - idx * 2,
                    "rating_change": 2 if is_top else -1,
                    "prev_class_num": 3 if is_top else 4,
                    "last6": ["1", "2", "1", "3"] if is_top else [str(min(12, idx + 1)), str(min(12, idx + 2)), "6", "7"],
                    "days_since_last": 21 + idx * 3,
                    "gear": "B" if is_top else "",
                }
            )
        races.append(
            {
                "race_no": rno,
                "race_name": f"測試讓賽第{rno}場",
                "race_class": "第四班",
                "class_num": 4,
                "class_str": "第四班",
                "rating_band": "60-40",
                "distance": dist,
                "surface": "草地",
                "track": "A",
                "going": "好地",
                "post_time": post_time,
                "runners": runners,
            }
        )
    return {
        "meeting": {
            "date": "2026-12-30",
            "weekday": "星期三",
            "venue": "跑馬地",
            "venue_code": "HV",
            "total_races": len(races),
            "updated_at": "2026-12-28 10:00 HKT",
        },
        "races": races,
    }


def _build_synthetic_recent_results_fixture() -> list[dict[str, object]]:
    """Deterministic multi-meeting historical results fixture for walk-forward backtest on clean checkouts."""
    jockeys = ["潘頓", "布文", "田泰安", "何澤堯", "艾兆禮", "班德禮", "希威森", "巴度", "董明朗", "梁家俊"]
    trainers = ["蔡約翰", "呂健威", "羅富全", "告東尼", "伍鵬志", "沈集成", "姚本輝", "大衛希斯", "方嘉柏", "廖康銘"]
    dates = ["2026-12-01", "2026-12-05", "2026-12-09", "2026-12-13", "2026-12-17", "2026-12-21"]
    rows: list[dict[str, object]] = []
    for d_idx, d_str in enumerate(dates):
        for rno in range(1, 5):
            # Consistent strong signal: jockey/trainer/horse rank correlates with finish order,
            # while market odds are slightly noisier so blended beats pure market cleanly.
            order = list(range(1, 11))
            if (d_idx + rno) % 3 == 1:
                order[0], order[1] = order[1], order[0]
            for place_idx, h_idx in enumerate(order, start=1):
                win_odds = round(2.6 + (h_idx - 1) * 2.4 + ((d_idx + h_idx) % 3) * 0.7, 1)
                rows.append(
                    {
                        "date": d_str,
                        "venue": "沙田" if d_idx % 2 == 0 else "跑馬地",
                        "venue_code": "ST" if d_idx % 2 == 0 else "HV",
                        "race_no": rno,
                        "class_num": 4,
                        "distance": 1200 if rno % 2 == 1 else 1400,
                        "surface": "草地",
                        "going": "好地",
                        "field_size": 10,
                        "place": place_idx,
                        "horse_name": f"測試賽駒{(rno % 3) + 1}_{h_idx}",
                        "brand_no": f"T{(rno % 3) + 1}{h_idx:02d}",
                        "jockey": jockeys[(h_idx - 1) % len(jockeys)],
                        "trainer": trainers[(h_idx - 1) % len(trainers)],
                        "actual_weight": 124 + (h_idx % 5) * 2,
                        "draw": h_idx,
                        "win_odds": win_odds,
                        "finish_time_sec": round(69.2 + place_idx * 0.25, 2),
                    }
                )
    return rows


def _load_or_build_fixture_racecard() -> dict[str, object]:
    rc = load_racecard()
    if isinstance(rc, dict) and rc.get("races"):
        return rc
    return _build_synthetic_racecard_fixture()


def _load_or_build_fixture_recent_results() -> list[dict[str, object]]:
    rr = load_recent_results()
    if isinstance(rr, list) and len(rr) >= 120:
        return rr
    return _build_synthetic_recent_results_fixture()


class TestRacingModelV2(unittest.TestCase):
    def test_draw_bias_tracks(self) -> None:
        # Sha Tin 1000m straight favors wide draw
        s_in, _ = _score_draw_bias("ST", "草地", "A", 1000, 1, 14)
        s_out, _ = _score_draw_bias("ST", "草地", "A", 1000, 14, 14)
        self.assertGreater(s_out, s_in)

        # Happy Valley C course amplifies inner draw advantage over A course
        hv_c_in, _ = _score_draw_bias("HV", "草地", "C", 1200, 1, 12)
        hv_a_in, _ = _score_draw_bias("HV", "草地", "A", 1200, 1, 12)
        self.assertGreater(hv_c_in, hv_a_in)

    def test_gear_signals(self) -> None:
        s1, tag1 = _detect_gear_signal("B1/TT")
        self.assertGreater(s1, 70.0)
        self.assertIn("B1", tag1 or "")
        s2, tag2 = _detect_gear_signal("B-/TT")
        self.assertGreater(s2, 55.0)
        self.assertIn("B-", tag2 or "")

    def test_discounted_harville_invariants(self) -> None:
        wp = [0.25, 0.18, 0.14, 0.11, 0.09, 0.07, 0.06, 0.05, 0.03, 0.02]
        pp = _discounted_harville_place_probs(wp, place_spots=3)
        self.assertEqual(len(pp), len(wp))
        self.assertAlmostEqual(sum(pp), 3.0, delta=0.08)
        for w, p in zip(wp, pp):
            self.assertGreaterEqual(p, w)

        runners = [
            {"horse_no": i + 1, "horse_name": f"H{i+1}", "win_prob": p}
            for i, p in enumerate(wp)
        ]
        qs, qps = _discounted_harville_exotics(runners, top_k=6)
        self.assertTrue(len(qs) > 0 and len(qps) > 0)
        # Quinella Place prob must be >= Quinella prob for the same top pair
        self.assertGreaterEqual(qps[0]["prob"], qs[0]["prob"])

    def test_class_dropper_and_effective_weight(self) -> None:
        race = {
            "race_no": 1,
            "venue": "跑馬地",
            "venue_code": "HV",
            "surface": "草地",
            "track": "C",
            "distance": 1200,
            "race_class": "第四班",
            "rating_band": "60-40",
            "runners": [
                {
                    "horse_no": 1,
                    "horse_name": "降班減磅馬",
                    "brand_no": "X001",
                    "draw": 2,
                    "weight": 132,
                    "claim": 7,
                    "jockey": "見習生",
                    "trainer": "練馬師A",
                    "rating": 60,
                    "rating_change": -2,
                    "last6": ["4", "5", "6"],
                    "days_since_last": 21,
                    "gear": "B1",
                },
                {
                    "horse_no": 2,
                    "horse_name": "普通馬",
                    "brand_no": "X002",
                    "draw": 11,
                    "weight": 132,
                    "claim": 0,
                    "jockey": "騎師B",
                    "trainer": "練馬師B",
                    "rating": 42,
                    "rating_change": 6,
                    "last6": ["10", "11", "9"],
                    "days_since_last": 100,
                    "gear": "",
                },
            ],
        }
        res = analyze_race(race, build_history_stats([]))
        top = res["runners"][0]
        self.assertEqual(top["horse_name"], "降班減磅馬")
        self.assertEqual(top["effective_weight"], 125)
        tag_texts = [t["text"] for t in top["tags"]]
        self.assertIn("降班着數", tag_texts)

    def test_full_meeting_and_walkforward_backtest(self) -> None:
        rc = _load_or_build_fixture_racecard()
        rr = _load_or_build_fixture_recent_results()
        analyzed = analyze_full_meeting(rc, rr)
        self.assertTrue(analyzed["ok"])
        self.assertEqual(len(analyzed["races"]), len(rc["races"]))
        for r in analyzed["races"]:
            wp_sum = sum(x["win_prob"] for x in r["runners"])
            self.assertAlmostEqual(wp_sum, 1.0, delta=0.01)
            self.assertIn(r["competitiveness"], ("重心分明", "形勢均勻", "混戰場次"))
            self.assertTrue(len(r["recommendations"]["qp_top"]) > 0)

        bt = run_walkforward_backtest(rr)
        self.assertTrue(bt["ok"])
        self.assertGreater(bt["summary"]["races_evaluated"], 0)
        # Pure model must beat naive uniform baseline in Log-Loss & Brier
        self.assertLess(bt["calibration"]["model_logloss"], bt["calibration"]["uniform_logloss"])
        self.assertLess(bt["calibration"]["model_brier"], bt["calibration"]["uniform_brier"])
        # Blended model + market must beat pure market odds on cached sample
        self.assertLess(bt["calibration"]["blended_logloss"], bt["calibration"]["market_logloss"])

    def test_blend_with_market_odds(self) -> None:
        runners = [{"horse_no": i, "win_prob": 0.1} for i in range(1, 11)]
        odds = {i: 8.5 for i in range(1, 11)}
        blended = blend_with_market_odds(runners, odds, model_weight=0.35)
        self.assertEqual(len(blended), 10)
        self.assertAlmostEqual(blended[1]["blended_prob"], 0.1, delta=0.01)

    def test_hkjc_racing_pm_pools_parser_and_enrichment(self) -> None:
        raw_resp = {
            "data": {
                "raceMeetings": [
                    {
                        "pmPools": [
                            {
                                "id": "WIN1",
                                "status": "SELLINGSTARTED",
                                "sellStatus": "SELLING",
                                "oddsType": "WIN",
                                "oddsLastUpdateTime": "2026-12-20T12:10:00+08:00",
                                "oddsNodes": [
                                    {"combString": "01", "oddsValue": "3.2", "hotFavourite": True, "oddsDropValue": 0},
                                    {"combString": "02", "oddsValue": "5.5", "hotFavourite": False, "oddsDropValue": 24},
                                    {"combString": "03", "oddsValue": "SCR", "hotFavourite": False, "oddsDropValue": 0},
                                    {"combString": "04", "oddsValue": "8.0", "hotFavourite": False, "oddsDropValue": 0},
                                    {"combString": "05", "oddsValue": "12.0", "hotFavourite": False, "oddsDropValue": 0},
                                ],
                            },
                            {
                                "id": "PLA1",
                                "status": "SELLINGSTARTED",
                                "sellStatus": "SELLING",
                                "oddsType": "PLA",
                                "oddsNodes": [
                                    {"combString": "01", "oddsValue": "1.5"},
                                    {"combString": "02", "oddsValue": "2.1"},
                                ],
                            },
                        ]
                    }
                ]
            }
        }
        parsed = parse_race_pm_pools(raw_resp, race_no=1)
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["win_odds"][1], 3.2)
        self.assertEqual(parsed["place_odds"][2], 2.1)
        self.assertNotIn(3, parsed["win_odds"])  # SCR skipped
        self.assertEqual(parsed["scratched_nos"], [3])
        self.assertEqual(parsed["hot_favs"], [1])
        self.assertEqual(parsed["odds_drops"][2], 24.0)

        # End-to-end mock client + meeting enrichment
        rc = _load_or_build_fixture_racecard()
        rr = _load_or_build_fixture_recent_results()
        analyzed = analyze_full_meeting(rc, rr)
        mock_odds = build_dry_run_mock_odds(rc)
        enriched = enrich_meeting_with_live_odds(analyzed, mock_odds)
        self.assertTrue(enriched["live_odds_summary"]["available"])
        self.assertEqual(enriched["live_odds_summary"]["open_races"], len(rc["races"]))
        self.assertTrue(enriched["races"][0]["live_odds_meta"]["available"])

        # Client fail-fast on whitelist error
        calls = {"n": 0}
        def _wl(_p: object) -> dict[str, object]:
            calls["n"] += 1
            return {"errors": [{"message": "WHITELIST_ERROR"}]}
        cli = HKJCRacingOddsClient(max_retries=3, request_delay_sec=0.0, transport=_wl)
        res = cli.fetch_meeting_odds("2026-12-20", "ST", [1, 2, 3])
        self.assertEqual(calls["n"], 1)
        self.assertEqual(res["open_races"], 0)

    def test_v21_small_sample_shrinkage_and_anchor_guardrails(self) -> None:
        from models import _score_recent_form, analyze_race

        # 1-start winner ['1'] must shrink well below 99/90 ceiling and below proven 4-start form
        f1, c1, t1 = _score_recent_form(["1"])
        f4, c4, _ = _score_recent_form(["1", "2", "1", "3"])
        self.assertLess(f1, 86.0)
        self.assertLess(c1, 75.0)
        self.assertGreater(f4, f1)
        self.assertIn("僅跑1仗", t1)

        # Race with a 1-start top contender + 3 debutants must NOT be marked is_safe_anchor
        fake_race = {
            "race_no": 3,
            "race_name": "新馬混戰盃",
            "post_time": "13:30",
            "venue": "沙田",
            "venue_code": "ST",
            "surface": "草地",
            "track": "C+3",
            "distance": 1000,
            "race_class": "第四班",
            "rating_band": "60-40",
            "runners": [
                {"horse_no": 1, "horse_name": "一仗新星", "draw": 11, "weight": 133, "jockey": "潘頓", "trainer": "廖康銘", "last6": ["1"], "rating": 58, "rating_change": 8},
                {"horse_no": 2, "horse_name": "初出甲", "draw": 10, "weight": 126, "jockey": "蔡明紹", "trainer": "蔡約翰", "last6": [], "rating": 52, "rating_change": 0},
                {"horse_no": 3, "horse_name": "初出乙", "draw": 9, "weight": 126, "jockey": "田泰安", "trainer": "呂健威", "last6": [], "rating": 52, "rating_change": 0},
                {"horse_no": 4, "horse_name": "初出丙", "draw": 8, "weight": 126, "jockey": "布文", "trainer": "告東尼", "last6": [], "rating": 52, "rating_change": 0},
                {"horse_no": 5, "horse_name": "舊馬甲", "draw": 4, "weight": 122, "jockey": "艾兆禮", "trainer": "賀賢", "last6": ["5", "6", "7", "8"], "rating": 48, "rating_change": -2},
            ],
        }
        res = analyze_race(fake_race, {"jockeys": {}, "trainers": {}, "combos": {}, "dominant_style": {}, "avg_late_gain": {}, "horse_runs": {}})
        bk = res["recommendations"]["banker"]
        self.assertEqual(res["competitiveness"], "新馬混戰")
        self.assertFalse(bk["is_safe_anchor"])
        self.assertTrue(any("僅跑1仗" in x for x in bk["anchor_risk_flags"]))
        self.assertTrue(any("初出新馬" in x for x in bk["anchor_risk_flags"]))

    def test_weather_track_parsers_and_specs(self) -> None:
        from weather_track import (
            classify_going_condition,
            evaluate_straight_wind_effect,
            get_course_spec,
            parse_hkjc_track_conditions_html,
            parse_hko_fnd,
            parse_hko_rhrread,
            parse_hko_warnsum,
            parse_open_meteo_race_window,
            penetrometer_to_going,
        )

        # Official HKJC course geometry
        st_c3 = get_course_spec("ST", "草地", "C+3")
        self.assertEqual(st_c3["width_m"], 18.3)
        self.assertEqual(st_c3["straight_m"], 430)
        hv_c = get_course_spec("HV", "草地", "C")
        self.assertEqual(hv_c["width_m"], 22.5)
        self.assertEqual(hv_c["straight_m"], 334)
        awt = get_course_spec("ST", "全天候跑道", "AWT")
        self.assertEqual(awt["straight_m"], 365)

        # Penetrometer thresholds
        self.assertEqual(penetrometer_to_going(2.42), "快地")
        self.assertEqual(penetrometer_to_going(2.70), "好至快地")
        self.assertEqual(penetrometer_to_going(2.88), "好地")
        self.assertEqual(penetrometer_to_going(3.15), "好至黏地")
        self.assertEqual(penetrometer_to_going(3.40), "黏地")
        self.assertEqual(penetrometer_to_going(3.70), "黏至軟地")

        # HKO parsers
        rhr = parse_hko_rhrread(
            {
                "temperature": {"data": [{"place": "沙田", "value": 24}, {"place": "跑馬地", "value": 25}]},
                "rainfall": {"data": [{"place": "沙田", "max": 3.5}, {"place": "灣仔", "max": 0.0}]},
                "humidity": {"data": [{"place": "香港天文台", "value": 82}]},
                "warningMessage": ["雷暴警告現正生效。"],
            },
            venue_code="ST",
        )
        self.assertEqual(rhr["temp_c"], 24.0)
        self.assertEqual(rhr["rain_1h_mm"], 3.5)
        self.assertEqual(rhr["humidity_pct"], 82.0)

        fnd = parse_hko_fnd(
            {
                "generalSituation": "一道低壓槽帶來驟雨",
                "weatherForecast": [
                    {
                        "forecastDate": "20261223",
                        "forecastWeather": "多雲，有幾陣驟雨。",
                        "forecastWind": "西南風4至5級。",
                        "forecastMintemp": {"value": 18},
                        "forecastMaxtemp": {"value": 23},
                        "PSR": "高",
                    }
                ],
            },
            target_date="2026-12-23",
        )
        self.assertEqual(fnd["psr"], "高")
        self.assertEqual(fnd["psr_rain_prob_est"], 75)

        warns = parse_hko_warnsum(
            {
                "WRAINA": {"name": "黃色暴雨警告信號", "code": "WRAINA", "actionCode": "ISSUE"},
                "WCOLD": {"name": "寒冷天氣警告", "code": "WCOLD", "actionCode": "CANCEL"},
            }
        )
        self.assertTrue(warns["has_rain_or_storm_warning"])
        self.assertEqual(len(warns["active_warnings"]), 1)

        # Open-Meteo race window & Sha Tin straight headwind vs tailwind
        om = parse_open_meteo_race_window(
            {
                "hourly": {
                    "time": [f"2026-12-23T{h:02d}:00" for h in range(24)],
                    "temperature_2m": [20.0] * 24,
                    "relative_humidity_2m": [85] * 24,
                    "precipitation_probability": [70 if 18 <= h <= 23 else 10 for h in range(24)],
                    "precipitation": [2.0 if 18 <= h <= 22 else 0.0 for h in range(24)],
                    "wind_speed_10m": [28.0] * 24,
                    "wind_direction_10m": [225.0] * 24,  # SW wind = headwind on ST straight
                }
            },
            meeting_date="2026-12-23",
            post_times=["19:15", "22:50"],
            venue_code="ST",
        )
        self.assertEqual(om["rain_prob_max_pct"], 70)
        self.assertAlmostEqual(om["rain_window_mm"], 10.0)
        self.assertEqual(om["wind_effect"], "直路逆風")
        self.assertEqual(om["wind_impact_level"], 2)

        tail = evaluate_straight_wind_effect("ST", 26.0, 45.0)
        self.assertEqual(tail["effect"], "直路順風")

        # HKJC Track Condition HTML parser
        html_sample = (
            "<div>草地跑道：好至黏地，度地儀指數 3.12。全天候跑道：濕慢地，硬度計指數 64.5。"
            "過去24小時雨量 18.5 毫米，灑水量 0 毫米。</div>"
        )
        hkjc = parse_hkjc_track_conditions_html(html_sample)
        self.assertEqual(hkjc["turf_going"], "好至黏地")
        self.assertEqual(hkjc["awt_going"], "濕慢地")
        self.assertAlmostEqual(hkjc["penetrometer"], 3.12)
        self.assertAlmostEqual(hkjc["clegg_hammer"], 64.5)
        self.assertAlmostEqual(hkjc["hkjc_rain_mm"], 18.5)

        # Going classification upgrades wetness when heavy rain is forecast
        gc = classify_going_condition("好地", surface="草地", rain_mm_window=12.0, has_rain_warning=True)
        self.assertEqual(gc["wetness_level"], 2)
        self.assertTrue(gc["is_affected_going"])

    def test_weather_track_model_integration_and_wet_guardrails(self) -> None:
        from weather_track import compile_weather_track_summary

        # Build history: Horse A won on 黏地 (proven wet), Horse B only ran on 好地 (unproven wet)
        hist_results = [
            {
                "date": "2026-11-10",
                "venue_code": "ST",
                "surface": "草地",
                "track": "C",
                "going": "黏地",
                "distance": 1400,
                "race_no": 1,
                "field_size": 12,
                "place": 1,
                "horse_name": "濕地專家",
                "brand_no": "W001",
                "jockey": "潘頓",
                "trainer": "蔡約翰",
                "draw": 3,
                "running_pos": "4 4 3 1",
                "win_odds": 4.0,
            },
            {
                "date": "2026-11-10",
                "venue_code": "ST",
                "surface": "草地",
                "track": "C",
                "going": "好地",
                "distance": 1400,
                "race_no": 2,
                "field_size": 12,
                "place": 1,
                "horse_name": "乾地霸王",
                "brand_no": "D001",
                "jockey": "潘頓",
                "trainer": "蔡約翰",
                "draw": 3,
                "running_pos": "1 1 1 1",
                "win_odds": 2.2,
            },
            {
                "date": "2026-11-24",
                "venue_code": "ST",
                "surface": "草地",
                "track": "C",
                "going": "好地",
                "distance": 1400,
                "race_no": 2,
                "field_size": 12,
                "place": 1,
                "horse_name": "乾地霸王",
                "brand_no": "D001",
                "jockey": "潘頓",
                "trainer": "蔡約翰",
                "draw": 2,
                "running_pos": "1 1 1 1",
                "win_odds": 2.0,
            },
        ]
        hstats = build_history_stats(hist_results)
        wt_wet = compile_weather_track_summary(
            venue_code="ST",
            meeting_date="2026-12-23",
            dominant_track="C",
            racecard_turf_going="黏地",
            hko_warnings={"active_warnings": [{"code": "WRAINA", "name": "黃色暴雨警告信號"}], "has_rain_or_storm_warning": True},
        )
        wet_race = {
            "race_no": 4,
            "race_name": "大雨泥濘讓賽",
            "post_time": "14:30",
            "venue": "沙田",
            "venue_code": "ST",
            "surface": "草地",
            "track": "C",
            "going": "黏地",
            "distance": 1400,
            "race_class": "第三班",
            "rating_band": "80-60",
            "runners": [
                {"horse_no": 1, "horse_name": "乾地霸王", "brand_no": "D001", "draw": 2, "weight": 128, "jockey": "潘頓", "trainer": "蔡約翰", "last6": ["1", "1", "2", "1"], "rating": 78, "rating_change": 0},
                {"horse_no": 2, "horse_name": "濕地專家", "brand_no": "W001", "draw": 3, "weight": 128, "jockey": "潘頓", "trainer": "蔡約翰", "last6": ["3", "2", "1", "4"], "rating": 75, "rating_change": 0},
                {"horse_no": 3, "horse_name": "普通甲", "brand_no": "N001", "draw": 8, "weight": 125, "jockey": "布文", "trainer": "呂健威", "last6": ["6", "7", "8", "5"], "rating": 68, "rating_change": -2},
                {"horse_no": 4, "horse_name": "普通乙", "brand_no": "N002", "draw": 10, "weight": 122, "jockey": "田泰安", "trainer": "告東尼", "last6": ["9", "8", "7", "6"], "rating": 65, "rating_change": -2},
            ],
        }
        res = analyze_race(wet_race, hstats, weather_track=wt_wet)
        self.assertEqual(res["track_profile"]["wetness_level"], 2)
        self.assertEqual(res["track_profile"]["width_m"], 21.3)

        by_name = {r["horse_name"]: r for r in res["runners"]}
        wet_tags = [t["text"] for t in by_name["濕地專家"]["tags"]]
        self.assertIn("🌧️ 變化地有實績", wet_tags)
        self.assertTrue(by_name["乾地霸王"]["is_wet_unproven"])

        # Anchor guardrail must flag storm warning & wet-unproven banker
        bk = res["recommendations"]["banker"]
        self.assertFalse(bk["is_safe_anchor"])
        self.assertTrue(any("暴雨／風暴警告" in x for x in bk["anchor_risk_flags"]))

    def test_post_race_snapshot_immutability_and_overwrite_guards(self) -> None:
        import tempfile
        from datetime import datetime, timedelta
        from post_race_review import HKT, load_all_prediction_snapshots, save_prediction_snapshot

        rc = _load_or_build_fixture_racecard()
        rr = _load_or_build_fixture_recent_results()
        analyzed_no_odds = analyze_full_meeting(rc, rr)
        mock_odds = build_dry_run_mock_odds(rc)
        analyzed_with_odds = enrich_meeting_with_live_odds(analyze_full_meeting(rc, rr), mock_odds)

        m_date = analyzed_no_odds["meeting"]["date"]
        r1_post_str = analyzed_no_odds["races"][0].get("post_time") or "18:40"
        r1_h, r1_m = (int(x) for x in r1_post_str.split(":"))
        r1_post_dt = datetime.strptime(m_date, "%Y-%m-%d").replace(hour=r1_h, minute=r1_m, tzinfo=HKT)
        pre_race_dt = r1_post_dt - timedelta(hours=4)

        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir)

            # 1. Initial save without live odds
            r1 = save_prediction_snapshot(analyzed_no_odds, recent_results=[], snapshots_dir=snap_dir, now_hkt=pre_race_dt)
            self.assertTrue(r1["saved"])
            self.assertEqual(r1["reason"], "created")
            snaps = load_all_prediction_snapshots(snap_dir, archives_dir=None)
            self.assertEqual(len(snaps), 1)
            first_ts = snaps[0]["first_captured_at"]
            self.assertFalse(snaps[0]["live_odds_available"])

            # 2. Pre-race upgrade with live odds (before post time) preserves first_captured_at
            r2 = save_prediction_snapshot(
                analyzed_with_odds,
                recent_results=[],
                snapshots_dir=snap_dir,
                now_hkt=r1_post_dt - timedelta(hours=2),
            )
            self.assertTrue(r2["saved"])
            self.assertEqual(r2["reason"], "updated_pre_race")
            snaps2 = load_all_prediction_snapshots(snap_dir, archives_dir=None)
            self.assertTrue(snaps2[0]["live_odds_available"])
            self.assertEqual(snaps2[0]["first_captured_at"], first_ts)
            r1_banker_before = snaps2[0]["races"][0]["banker"]["horse_no"]

            # 3. Subsequent no-odds run must NOT downgrade live-odds snapshot
            r3 = save_prediction_snapshot(
                analyzed_no_odds,
                recent_results=[],
                snapshots_dir=snap_dir,
                now_hkt=r1_post_dt - timedelta(hours=1),
            )
            self.assertFalse(r3["saved"])
            self.assertEqual(r3["reason"], "preserved_existing_snapshot")
            snaps3 = load_all_prediction_snapshots(snap_dir, archives_dir=None)
            self.assertTrue(snaps3[0]["live_odds_available"])

            # 4. Mid-meeting after R1 post time: R1 is frozen even if incoming banker changes
            mutated = analyze_full_meeting(rc, rr)
            mutated = enrich_meeting_with_live_odds(mutated, mock_odds)
            mutated["races"][0]["recommendations"]["banker"]["horse_no"] = 99
            save_prediction_snapshot(
                mutated,
                recent_results=[],
                snapshots_dir=snap_dir,
                now_hkt=r1_post_dt + timedelta(minutes=10),
            )
            snaps4 = load_all_prediction_snapshots(snap_dir, archives_dir=None)
            self.assertTrue(snaps4[0]["races"][0]["locked"])
            self.assertEqual(snaps4[0]["races"][0]["banker"]["horse_no"], r1_banker_before)

            # 5. Once all races appear in recent_results, meeting is locked & never overwritten
            fake_settled = [
                {
                    "date": m_date,
                    "race_no": r["race_no"],
                    "place": idx,
                    "horse_name": h["horse_name"],
                    "brand_no": h.get("brand_no", ""),
                    "win_odds": 3.5,
                    "field_size": len(r["runners"]),
                }
                for r in rc["races"]
                for idx, h in enumerate(r["runners"], start=1)
            ]
            r5 = save_prediction_snapshot(
                mutated,
                recent_results=fake_settled,
                snapshots_dir=snap_dir,
                now_hkt=r1_post_dt + timedelta(hours=5),
            )
            self.assertFalse(r5["saved"])
            self.assertEqual(r5["reason"], "meeting_locked_settled")

            # 6. Fresh dir with already-settled meeting must not fabricate post-hoc snapshot
            snap_dir2 = Path(tmpdir) / "fresh"
            r6 = save_prediction_snapshot(
                analyzed_with_odds,
                recent_results=fake_settled,
                snapshots_dir=snap_dir2,
                now_hkt=r1_post_dt + timedelta(hours=5),
            )
            self.assertFalse(r6["saved"])
            self.assertEqual(r6["reason"], "meeting_already_settled_no_prior_snapshot")

    def test_post_race_settlement_metrics_tiers_ev_and_telegram(self) -> None:
        import json
        import tempfile
        from datetime import datetime, timedelta
        from post_race_review import (
            HKT,
            build_and_save_post_race_review,
            save_prediction_snapshot,
        )
        from telegram_notifier import build_post_race_review_messages

        rc = _load_or_build_fixture_racecard()
        rr = _load_or_build_fixture_recent_results()
        mock_odds = build_dry_run_mock_odds(rc)
        analyzed = enrich_meeting_with_live_odds(analyze_full_meeting(rc, rr), mock_odds)
        m_date = analyzed["meeting"]["date"]
        r1_post_str = analyzed["races"][0].get("post_time") or "18:40"
        r1_h, r1_m = (int(x) for x in r1_post_str.split(":"))
        pre_race_dt = datetime.strptime(m_date, "%Y-%m-%d").replace(hour=r1_h, minute=r1_m, tzinfo=HKT) - timedelta(hours=4)

        # Build realistic official results (without horse_no, matching data_fetcher.py schema):
        # Race 1: Banker wins (1st) and leg #1 finishes 2nd -> Win + Place + Q + QP all hit!
        # Remaining races: leg #1 wins (1st), Banker finishes 2nd -> Place + Q + QP hit, no Win.
        synthetic_results: list[dict[str, object]] = []
        for race in analyzed["races"]:
            rno = race["race_no"]
            runners = sorted(
                race["runners"],
                key=lambda x: x.get("blended_win_prob_norm") if x.get("blended_win_prob_norm") is not None else x.get("win_prob", 0.0),
                reverse=True,
            )
            bk_no = race["recommendations"]["banker"]["horse_no"]
            ordered = [r for r in runners if r["horse_no"] == bk_no] + [r for r in runners if r["horse_no"] != bk_no]
            if rno != 1 and len(ordered) >= 3:
                finish_order = [ordered[1], ordered[0], ordered[2], *ordered[3:]]
            else:
                finish_order = ordered
            for pla, runner in enumerate(finish_order, start=1):
                synthetic_results.append(
                    {
                        "date": m_date,
                        "venue_code": race.get("venue_code", "HV"),
                        "surface": race.get("surface", "草地"),
                        "track": race.get("track", "C"),
                        "going": "好地",
                        "distance": race.get("distance", 1200),
                        "race_no": rno,
                        "field_size": len(finish_order),
                        "place": pla,
                        "horse_name": runner["horse_name"],
                        "brand_no": runner.get("brand_no", ""),
                        "draw": runner.get("draw"),
                        "win_odds": runner.get("live_win_odds") or 5.0,
                    }
                )

        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir) / "snapshots"
            out_json = Path(tmpdir) / "post_race_review.json"
            save_res = save_prediction_snapshot(
                analyzed,
                recent_results=[],
                snapshots_dir=snap_dir,
                now_hkt=pre_race_dt,
            )
            self.assertTrue(save_res["saved"])

            rev = build_and_save_post_race_review(
                recent_results=synthetic_results,
                snapshots_dir=snap_dir,
                output_path=out_json,
                archives_dir=Path(tmpdir) / "no_archives",
            )
            self.assertTrue(out_json.exists())
            parsed_file = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(parsed_file["latest_settled_date"], m_date)
            self.assertTrue(rev["has_settled_reviews"])

            cum = rev["cumulative"]
            n_races = len(analyzed["races"])
            self.assertEqual(cum["meetings_settled"], 1)
            self.assertEqual(cum["races_settled"], n_races)
            self.assertEqual(cum["banker_wins"], 1)
            self.assertEqual(cum["banker_places"], n_races)
            self.assertGreaterEqual(cum["banker_3legs_q_hits"], 1)
            self.assertEqual(cum["banker_3legs_qp_hits"], n_races)

            # Tier breakdown must sum to total settled races
            tier_total_races = sum(t["races"] for t in rev["tier_breakdown"])
            self.assertEqual(tier_total_races, n_races)

            # EV breakdown must cover matched runners
            ev_total_count = sum(e["count"] for e in rev["ev_breakdown"])
            self.assertGreater(ev_total_count, 0)

            # Daily review & Telegram message formatting
            self.assertEqual(len(rev["daily_reviews"]), 1)
            msgs = build_post_race_review_messages(
                dashboard_url="https://example.github.io/racing/",
                review_data=rev,
            )
            self.assertTrue(len(msgs) >= 1)
            joined = "\n".join(msgs)
            self.assertIn("HKJC 賽後檢討報告", joined)
            self.assertIn(m_date, joined)
            self.assertIn("#review", joined)

            # Settled snapshot should now be locked and repeated review runs should be idempotent (no noisy timestamp churn)
            locked_snap = json.loads(next(snap_dir.glob("*.json")).read_text(encoding="utf-8"))
            self.assertTrue(locked_snap.get("locked"))
            raw_before = out_json.read_text(encoding="utf-8")
            rev2 = build_and_save_post_race_review(
                recent_results=synthetic_results,
                snapshots_dir=snap_dir,
                output_path=out_json,
                archives_dir=Path(tmpdir) / "no_archives",
            )
            self.assertEqual(out_json.read_text(encoding="utf-8"), raw_before)
            self.assertEqual(rev2["generated_at"], rev["generated_at"])

    def test_hko_warning_classifier_tiers_and_no_false_downgrade(self) -> None:
        from weather_track import (
            classify_hko_warnings,
            compile_weather_track_summary,
            parse_hko_warnsum,
        )

        # 1. Strong Monsoon + Cold Weather (Chinese HKO warnsum) -> wet_track_risk MUST be False, strong_wind_advisory True
        monsoon_cold = parse_hko_warnsum(
            {
                "WMSGNL": {"name": "強烈季候風信號", "code": "WMSGNL", "actionCode": "ISSUE"},
                "WCOLD": {"name": "寒冷天氣警告", "code": "WCOLD", "actionCode": "ISSUE"},
            }
        )
        self.assertFalse(monsoon_cold["wet_track_risk"])
        self.assertFalse(monsoon_cold["has_rain_or_storm_warning"])
        self.assertTrue(monsoon_cold["strong_wind_advisory"])
        self.assertEqual(len(monsoon_cold["wet_warnings"]), 0)
        self.assertEqual(len(monsoon_cold["wind_warnings"]), 1)
        self.assertEqual(len(monsoon_cold["non_wet_warnings"]), 1)

        # 2. English bilingual non-wet + monsoon warnings -> wet_track_risk False
        en_non_wet = classify_hko_warnings(
            [
                "Strong Monsoon Signal",
                "Cold Weather Warning",
                "Very Hot Weather Warning",
                "Frost Warning",
                "Yellow Fire Danger Warning (Dry)",
            ]
        )
        self.assertFalse(en_non_wet["wet_track_risk"])
        self.assertTrue(en_non_wet["strong_wind_advisory"])
        self.assertEqual(len(en_non_wet["wind_warnings"]), 1)
        self.assertEqual(len(en_non_wet["non_wet_warnings"]), 4)

        # 3. Red Rainstorm / Signal No. 8 / Typhoon / Gale -> wet_track_risk MUST be True
        red_rain = parse_hko_warnsum(
            {"WRAINR": {"name": "紅色暴雨警告信號", "code": "WRAINR", "actionCode": "ISSUE"}}
        )
        self.assertTrue(red_rain["wet_track_risk"])
        self.assertTrue(red_rain["has_rain_or_storm_warning"])
        self.assertFalse(red_rain["strong_wind_advisory"])

        t8 = classify_hko_warnings(["八號東北烈風或暴風信號"])
        self.assertTrue(t8["wet_track_risk"])
        self.assertFalse(t8["strong_wind_advisory"])

        en_storm = classify_hko_warnings(["No. 8 Northeast Gale or Storm Signal", "Thunderstorm Warning"])
        self.assertTrue(en_storm["wet_track_risk"])
        self.assertEqual(len(en_storm["wet_warnings"]), 2)

        # 4. Mixed warnings -> accurately routed into wet_warnings, wind_warnings, non_wet_warnings
        mixed = parse_hko_warnsum(
            {
                "WMSGNL": {"name": "強烈季候風信號", "code": "WMSGNL", "actionCode": "ISSUE"},
                "WCOLD": {"name": "寒冷天氣警告", "code": "WCOLD", "actionCode": "ISSUE"},
                "WRAINR": {"name": "紅色暴雨警告信號", "code": "WRAINR", "actionCode": "ISSUE"},
                "WTCSGNL": {"name": "八號烈風或暴風信號", "code": "TC8NW", "actionCode": "CANCEL"},
            }
        )
        self.assertTrue(mixed["wet_track_risk"])
        self.assertTrue(mixed["strong_wind_advisory"])
        self.assertEqual(len(mixed["wet_warnings"]), 1)
        self.assertEqual(len(mixed["wind_warnings"]), 1)
        self.assertEqual(len(mixed["non_wet_warnings"]), 1)

        # 5. End-to-end model & live-odds check: Strong Monsoon + Cold on Good turf MUST NOT inflate wetness or downgrade safe anchor
        wt_monsoon_cold = compile_weather_track_summary(
            venue_code="ST",
            meeting_date="2026-12-26",
            dominant_track="A",
            racecard_turf_going="好地",
            hko_warnings=monsoon_cold,
        )
        self.assertEqual(wt_monsoon_cold["track"]["turf_wetness_level"], 0)
        self.assertEqual(wt_monsoon_cold["track"]["rain_alert"], "")
        self.assertFalse(wt_monsoon_cold["weather"]["wet_track_risk"])
        self.assertTrue(wt_monsoon_cold["weather"]["strong_wind_advisory"])

        dry_race = {
            "race_no": 1,
            "race_name": "清涼大風讓賽",
            "post_time": "13:00",
            "venue": "沙田",
            "venue_code": "ST",
            "surface": "草地",
            "track": "A",
            "going": "好地",
            "distance": 1400,
            "race_class": "第三班",
            "rating_band": "80-60",
            "runners": [
                {"horse_no": 1, "horse_name": "超班重心", "brand_no": "S001", "draw": 3, "weight": 124, "jockey": "潘頓", "trainer": "蔡約翰", "last6": ["2", "1", "2", "1"], "rating": 78, "rating_change": 2},
                {"horse_no": 2, "horse_name": "普通甲", "brand_no": "S002", "draw": 9, "weight": 130, "jockey": "田泰安", "trainer": "賀賢", "last6": ["6", "7", "8", "9"], "rating": 68, "rating_change": -2},
                {"horse_no": 3, "horse_name": "普通乙", "brand_no": "S003", "draw": 11, "weight": 130, "jockey": "艾兆禮", "trainer": "告東尼", "last6": ["8", "9", "10", "7"], "rating": 65, "rating_change": -2},
                {"horse_no": 4, "horse_name": "普通丙", "brand_no": "S004", "draw": 12, "weight": 130, "jockey": "布文", "trainer": "呂健威", "last6": ["10", "9", "8", "11"], "rating": 63, "rating_change": -2},
            ],
        }
        empty_hist = {"jockeys": {}, "trainers": {}, "combos": {}, "dominant_style": {}, "avg_late_gain": {}, "horse_runs": {}}
        res = analyze_race(dry_race, empty_hist, weather_track=wt_monsoon_cold)
        self.assertEqual(res["track_profile"]["wetness_level"], 0)
        self.assertFalse(res["track_profile"]["wet_track_risk"])
        self.assertTrue(res["track_profile"]["strong_wind_advisory"])
        self.assertEqual(res["competitiveness"], "重心分明")
        bk = res["recommendations"]["banker"]
        self.assertTrue(bk["is_safe_anchor"])
        self.assertEqual(bk["anchor_risk_flags"], [])

        # Live odds enrichment must also preserve is_safe_anchor under Strong Monsoon + Cold
        meeting_analyzed = {"meeting": {"date": "2026-12-26", "venue_code": "ST"}, "races": [res]}
        live_payload = {
            "fetched_at": "2026-12-26 11:00 HKT",
            "by_race": {
                1: {
                    "race_no": 1,
                    "available": True,
                    "sell_status": "SELLING",
                    "updated_at": "2026-12-26 11:00 HKT",
                    "win_odds": {1: 2.0, 2: 6.5, 3: 11.0, 4: 18.0},
                    "place_odds": {1: 1.2, 2: 2.3, 3: 3.5, 4: 5.0},
                    "hot_favs": [1],
                    "odds_drops": {},
                }
            },
        }
        enriched = enrich_meeting_with_live_odds(meeting_analyzed, live_payload)
        bk_live = enriched["races"][0]["recommendations"]["banker"]
        self.assertTrue(bk_live["is_safe_anchor"])
        self.assertEqual(bk_live["anchor_risk_flags"], [])

    def test_scratchings_detection_filter_normalization_invalidation_and_cache_key(self) -> None:
        import json
        import tempfile
        from datetime import datetime, timedelta, timezone

        from data_fetcher import (
            _parse_racecard_runners,
            build_cache_key,
            compute_scratched_hash,
            filterScratchedRunners,
        )
        from models import analyze_full_meeting, analyze_race, apply_scratchings_to_race
        from post_race_review import save_prediction_snapshot

        empty_hist = {
            "jockeys": {},
            "trainers": {},
            "combos": {},
            "dominant_style": {},
            "avg_late_gain": {},
            "horse_runs": {},
        }

        # 1. RaceCard HTML parser must keep scratched horse #3 with runners[].scratched = True
        class _FakeCell:
            def __init__(self, text: str, style: str = "") -> None:
                self._text = text
                self._style = style

            def get_text(self, *_args: object, **_kwargs: object) -> str:
                return self._text

            def get(self, key: str, default: object = None) -> object:
                return self._style if key == "style" else default

        class _FakeRow:
            def __init__(self, cells: list[str], classes: list[str] | None = None, strike: bool = False) -> None:
                self._cells = [_FakeCell(c) for c in cells]
                self._classes = classes or []
                self._strike = strike

            def find_all(self, *_args: object, **_kwargs: object) -> list[_FakeCell]:
                return self._cells

            def find(self, *_args: object, **_kwargs: object) -> object:
                return True if self._strike else None

            def get(self, key: str, default: object = None) -> object:
                if key == "class":
                    return self._classes
                if key == "style":
                    return "text-decoration:line-through;" if self._strike else ""
                return default

        class _FakeTable:
            def __init__(self, rows: list[_FakeRow]) -> None:
                self._rows = rows

            def find_all(self, *_args: object, **_kwargs: object) -> list[_FakeRow]:
                return self._rows

        class _FakeRacecardSoup:
            def __init__(self, tbl: _FakeTable) -> None:
                self._tbl = tbl

            def find(self, *_args: object, **_kwargs: object) -> _FakeTable:
                return self._tbl

        headers = ["馬匹編號", "馬名", "烙號", "負磅", "騎師", "檔位", "練馬師", "評分", "評分+/-", "6次近績"]
        fake_tbl = _FakeTable(
            [
                _FakeRow(headers),
                _FakeRow(["1", "頭馬一號", "A001", "128", "潘頓", "3", "蔡約翰", "72", "2", "1/2/1/3"]),
                _FakeRow(["2", "亞軍二號", "A002", "126", "布文", "4", "呂健威", "70", "1", "2/3/2/4"]),
                _FakeRow(["3", "退出三號 (退出)", "A003", "125", "田泰安", "-", "告東尼", "69", "0", "1/1/2/2"], classes=["scratched"], strike=True),
                _FakeRow(["4", "四號實力", "A004", "124", "艾兆禮", "6", "賀賢", "67", "0", "3/4/3/5"]),
            ]
        )
        parsed_runners = _parse_racecard_runners(_FakeRacecardSoup(fake_tbl))
        self.assertEqual(len(parsed_runners), 4)
        r3_html = next(r for r in parsed_runners if r["horse_no"] == 3)
        self.assertTrue(r3_html["scratched"])
        self.assertEqual(r3_html["status"], "SCRATCHED")
        self.assertEqual(r3_html["horse_name"], "退出三號")
        self.assertFalse(next(r for r in parsed_runners if r["horse_no"] == 1)["scratched"])

        # 2. GraphQL pmPools parser detects SCR, empty odds on open pool, and suspended markers
        raw_pm_r1 = {
            "data": {
                "raceMeetings": [
                    {
                        "pmPools": [
                            {
                                "id": "WIN1",
                                "status": "SELLINGSTARTED",
                                "sellStatus": "SELLING",
                                "oddsType": "WIN",
                                "oddsLastUpdateTime": "2026-12-26T12:30:00+08:00",
                                "oddsNodes": [
                                    {"combString": "01", "oddsValue": "2.4", "hotFavourite": True},
                                    {"combString": "02", "oddsValue": "4.8"},
                                    {"combString": "03", "oddsValue": "SCR"},
                                    {"combString": "04", "oddsValue": "6.5"},
                                    {"combString": "05", "oddsValue": "9.0"},
                                    {"combString": "06", "oddsValue": "12.0"},
                                    {"combString": "07", "oddsValue": "16.0"},
                                    {"combString": "08", "oddsValue": "22.0"},
                                    {"combString": "09", "oddsValue": ""},
                                ],
                            },
                            {
                                "id": "PLA1",
                                "status": "SELLINGSTARTED",
                                "sellStatus": "SELLING",
                                "oddsType": "PLA",
                                "oddsNodes": [
                                    {"combString": "01", "oddsValue": "1.3"},
                                    {"combString": "02", "oddsValue": "1.8"},
                                    {"combString": "03", "oddsValue": "SCR"},
                                ],
                            },
                        ]
                    }
                ]
            }
        }
        pm_parsed = parse_race_pm_pools(raw_pm_r1, race_no=1)
        self.assertEqual(pm_parsed["scratched_nos"], [3, 9])
        self.assertNotIn(3, pm_parsed["win_odds"])
        self.assertNotIn(9, pm_parsed["win_odds"])

        # 3. Race 1 with 8 runners where #3 is initially a LEG (#1 is banker, #2/#3/#4 are legs)
        def _make_race1(make_h3_banker: bool = False) -> dict[str, object]:
            runners_spec = [
                (1, "穩膽一號", 2, 122, ["1", "2", "1", "2"], 76, 1),
                (2, "強配二號", 3, 124, ["2", "3", "2", "2"], 72, 0),
                (3, "三號焦點", 4, 125, ["2", "2", "3", "3"], 71, 0),
                (4, "四號次選", 5, 126, ["3", "4", "3", "4"], 69, -1),
                (5, "五號替補", 6, 127, ["4", "3", "5", "4"], 67, -1),
                (6, "六號中游", 7, 128, ["5", "6", "5", "6"], 65, -2),
                (7, "七號冷門", 8, 129, ["7", "8", "6", "7"], 63, -2),
                (8, "八號大冷", 9, 130, ["9", "8", "9", "10"], 61, -2),
            ]
            if make_h3_banker:
                # Promote #3 to unmistakable Model #1 banker
                runners_spec[0] = (1, "原一號退居", 8, 130, ["5", "6", "7", "6"], 65, -1)
                runners_spec[2] = (3, "超級三號膽", 2, 120, ["1", "1", "1", "2"], 80, 2)
            return {
                "race_no": 1,
                "race_name": "沙田第一場讓賽",
                "post_time": "13:00",
                "venue": "沙田",
                "venue_code": "ST",
                "surface": "草地",
                "track": "A",
                "going": "好地",
                "distance": 1200,
                "race_class": "第三班",
                "rating_band": "80-60",
                "runners": [
                    {
                        "horse_no": hno,
                        "horse_name": name,
                        "brand_no": f"T{hno:03d}",
                        "draw": draw,
                        "weight": wt,
                        "jockey": "潘頓" if idx == 0 else "田泰安",
                        "trainer": "蔡約翰",
                        "last6": last6,
                        "rating": rtg,
                        "rating_change": rc,
                    }
                    for idx, (hno, name, draw, wt, last6, rtg, rc) in enumerate(runners_spec)
                ],
            }

        # --- Case A: Race 1 #3 is a RECOMMENDED LEG -> scratched via live odds ---
        r1_leg = analyze_race(_make_race1(make_h3_banker=False), empty_hist)
        meeting_leg = {"meeting": {"date": "2026-12-26", "venue_code": "ST", "venue": "沙田"}, "races": [r1_leg]}
        hash_before = compute_scratched_hash(meeting_leg)
        key_before = build_cache_key("2026-12-26", "ST", hash_before)
        self.assertEqual(r1_leg["recommendations"]["banker"]["horse_no"], 1)
        self.assertIn(3, [x["horse_no"] for x in r1_leg["recommendations"]["legs"]])
        self.assertEqual(r1_leg["place_spots"], 3)  # 8 active -> 3 place spots

        live_leg_scr3 = {
            "fetched_at": "2026-12-26 12:35 HKT",
            "by_race": {
                1: {
                    "race_no": 1,
                    "available": True,
                    "sell_status": "SELLING",
                    "updated_at": "2026-12-26 12:35 HKT",
                    "win_odds": {1: 2.3, 2: 4.5, 4: 6.2, 5: 8.5, 6: 14.0, 7: 22.0, 8: 35.0},
                    "place_odds": {1: 1.3, 2: 1.8, 4: 2.2, 5: 2.8, 6: 4.0, 7: 5.5, 8: 8.0},
                    "hot_favs": [1],
                    "odds_drops": {},
                    "scratched_nos": [3],
                    "scratched_reasons": {"3": "馬會實盤標示 SCR"},
                }
            },
        }
        enriched_leg = enrich_meeting_with_live_odds(meeting_leg, live_leg_scr3)
        r1_after = enriched_leg["races"][0]
        active_after, scr_after = filterScratchedRunners(r1_after["runners"])
        self.assertEqual(len(active_after), 7)
        self.assertEqual([x["horse_no"] for x in scr_after], [3])
        self.assertTrue(scr_after[0]["scratched"])
        self.assertEqual(scr_after[0]["win_prob"], 0.0)
        self.assertEqual(scr_after[0]["place_prob"], 0.0)
        self.assertEqual(scr_after[0]["blended_win_prob_norm"], 0.0)
        self.assertEqual(scr_after[0]["blended_place_prob"], 0.0)
        self.assertIsNone(scr_after[0]["live_win_odds"])

        # Probability normalization: 8 -> 7 active drops place_spots to 2; win sums to 1.0, place sums to ~2.0
        self.assertEqual(r1_after["place_spots"], 2)
        self.assertAlmostEqual(sum(x["win_prob"] for x in active_after), 1.0, delta=0.005)
        self.assertAlmostEqual(sum(x["blended_win_prob_norm"] for x in active_after), 1.0, delta=0.005)
        self.assertAlmostEqual(sum(x["place_prob"] for x in active_after), 2.0, delta=0.08)
        self.assertAlmostEqual(sum(x["blended_place_prob"] for x in active_after), 2.0, delta=0.08)

        # Banker intact (#1), leg #3 removed and replaced with notice, #3 absent from exotics
        rec_leg = r1_after["recommendations"]
        self.assertFalse(r1_after["needs_review"])
        self.assertFalse(rec_leg["banker_invalidated"])
        self.assertEqual(rec_leg["banker"]["horse_no"], 1)
        self.assertTrue(rec_leg["legs_replaced"])
        self.assertNotIn(3, [x["horse_no"] for x in rec_leg["legs"]])
        self.assertEqual(len(rec_leg["legs"]), 3)
        self.assertIn("已自動剔除", rec_leg["legs_replacement_note"])
        self.assertIn("替換", rec_leg["legs_replacement_note"])
        for q in rec_leg["quinella_top"] + rec_leg["qp_top"]:
            self.assertNotIn(3, q["nos"])

        # Cache key / scratched_hash changed cleanly
        hash_after = enriched_leg["scratched_hash"]
        key_after = enriched_leg["cache_key"]
        self.assertNotEqual(hash_after, hash_before)
        self.assertNotEqual(key_after, key_before)
        self.assertIn(hash_after, key_after)

        # --- Case B: Race 1 #3 is the RECOMMENDED BANKER -> scratched -> MUST flag needs_review ---
        r1_bk = analyze_race(_make_race1(make_h3_banker=True), empty_hist)
        self.assertEqual(r1_bk["recommendations"]["banker"]["horse_no"], 3)
        meeting_bk = {"meeting": {"date": "2026-12-26", "venue_code": "ST", "venue": "沙田"}, "races": [r1_bk]}
        live_bk_scr3 = {
            "fetched_at": "2026-12-26 12:35 HKT",
            "by_race": {
                1: {
                    "race_no": 1,
                    "available": True,
                    "sell_status": "SELLING",
                    "updated_at": "2026-12-26 12:35 HKT",
                    "win_odds": {1: 11.0, 2: 2.8, 4: 4.2, 5: 6.5, 6: 12.0, 7: 18.0, 8: 28.0},
                    "place_odds": {1: 3.1, 2: 1.4, 4: 1.8, 5: 2.3, 6: 3.5, 7: 4.8, 8: 7.0},
                    "hot_favs": [2],
                    "odds_drops": {},
                    "scratched_nos": [3],
                    "scratched_reasons": {"3": "馬會實盤標示 SCR"},
                }
            },
        }
        enriched_bk = enrich_meeting_with_live_odds(meeting_bk, live_bk_scr3)
        r1_bk_after = enriched_bk["races"][0]
        rec_bk = r1_bk_after["recommendations"]
        self.assertTrue(r1_bk_after["needs_review"])
        self.assertTrue(rec_bk["banker_invalidated"])
        self.assertEqual(rec_bk["scratched_banker"]["horse_no"], 3)
        self.assertNotEqual(rec_bk["banker"]["horse_no"], 3)
        self.assertFalse(rec_bk["banker"]["is_safe_anchor"])
        self.assertIn("需重新審視", rec_bk["review_alert"])
        self.assertIn("需重新審視", rec_bk["banker_legs_str"])
        self.assertNotIn("3 超級三號膽", rec_bk["banker_legs_str"])
        self.assertIn(1, enriched_bk["scratched_summary"]["needs_review_races"])

        # --- Case C: Pre-race snapshot key changes & forces refresh on scratching change ---
        hkt = timezone(timedelta(hours=8))
        pre_post_dt = datetime(2026, 12, 26, 11, 30, tzinfo=hkt)
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir)
            base_meeting = analyze_full_meeting(
                {"meeting": {"date": "2026-12-26", "venue_code": "ST", "venue": "沙田"}, "races": [_make_race1(make_h3_banker=False)]},
                [],
            )
            base_with_odds = enrich_meeting_with_live_odds(
                base_meeting,
                {
                    "fetched_at": "2026-12-26 11:20 HKT",
                    "by_race": {
                        1: {
                            "race_no": 1,
                            "available": True,
                            "sell_status": "SELLING",
                            "win_odds": {1: 2.5, 2: 4.5, 3: 5.0, 4: 7.0, 5: 9.0, 6: 14.0, 7: 22.0, 8: 35.0},
                            "place_odds": {1: 1.3, 2: 1.8, 3: 1.9, 4: 2.3, 5: 2.9, 6: 4.0, 7: 5.5, 8: 8.0},
                            "scratched_nos": [],
                        }
                    },
                },
            )
            res1 = save_prediction_snapshot(base_with_odds, recent_results=[], snapshots_dir=snap_dir, now_hkt=pre_post_dt)
            self.assertTrue(res1["saved"])
            snap_key_1 = res1["snapshot_key"]

            # Simulate #3 scratched BEFORE post time (even if live odds temporarily unavailable!)
            updated_no_odds = analyze_full_meeting(
                {"meeting": {"date": "2026-12-26", "venue_code": "ST", "venue": "沙田"}, "races": [_make_race1(make_h3_banker=False)]},
                [],
            )
            apply_scratchings_to_race(updated_no_odds["races"][0], extra_scratched_nos=[3])
            res2 = save_prediction_snapshot(
                updated_no_odds,
                recent_results=[],
                snapshots_dir=snap_dir,
                now_hkt=datetime(2026, 12, 26, 12, 15, tzinfo=hkt),
            )
            self.assertTrue(res2["saved"])
            self.assertEqual(res2["reason"], "updated_scratched_refresh")
            self.assertEqual(res2["scratched_changed_races"], [1])
            self.assertNotEqual(res2["snapshot_key"], snap_key_1)

            # Verify persisted snapshot contains updated scratched_nos=[3] and excludes #3 from legs
            saved_doc = json.loads(Path(res2["path"]).read_text(encoding="utf-8"))
            self.assertEqual(saved_doc["snapshot_key"], res2["snapshot_key"])
            self.assertEqual(saved_doc["races"][0]["scratched_nos"], [3])
            self.assertNotIn(3, [x["horse_no"] for x in saved_doc["races"][0]["legs"]])
            self.assertNotIn(3, [x["horse_no"] for x in saved_doc["races"][0]["runners"]])

    def test_race_day_archive_incremental_scratchings_timestamp_guards_and_date_review(self) -> None:
        import json
        import tempfile
        from datetime import datetime, timedelta, timezone

        from models import analyze_full_meeting
        from post_race_review import review_for_date
        from race_day_archive import (
            archive_latest_odds_snapshot,
            archive_pre_race_snapshot,
            archive_race_results,
            archive_scratched_runners,
            sync_race_day_archive,
        )
        from telegram_notifier import build_post_race_review_messages

        hkt = timezone(timedelta(hours=8))
        race_date = "2026-12-26"

        def _build_meeting_input() -> dict[str, object]:
            def _race(rno: int, post_time: str) -> dict[str, object]:
                return {
                    "race_no": rno,
                    "race_name": f"沙田第{rno}場",
                    "post_time": post_time,
                    "venue": "沙田",
                    "venue_code": "ST",
                    "surface": "草地",
                    "track": "A",
                    "going": "好地",
                    "distance": 1200,
                    "race_class": "第三班",
                    "rating_band": "80-60",
                    "runners": [
                        {"horse_no": 1, "horse_name": f"R{rno}一號膽", "brand_no": f"X{rno}01", "draw": 2, "weight": 122, "jockey": "潘頓", "trainer": "蔡約翰", "last6": ["1", "2", "1", "2"], "rating": 76, "rating_change": 1},
                        {"horse_no": 2, "horse_name": f"R{rno}二號腳", "brand_no": f"X{rno}02", "draw": 3, "weight": 124, "jockey": "布文", "trainer": "呂健威", "last6": ["2", "3", "2", "2"], "rating": 72, "rating_change": 0},
                        {"horse_no": 3, "horse_name": f"R{rno}三號焦點", "brand_no": f"X{rno}03", "draw": 4, "weight": 125, "jockey": "田泰安", "trainer": "告東尼", "last6": ["2", "2", "3", "3"], "rating": 71, "rating_change": 0},
                        {"horse_no": 4, "horse_name": f"R{rno}四號替補", "brand_no": f"X{rno}04", "draw": 5, "weight": 126, "jockey": "艾兆禮", "trainer": "賀賢", "last6": ["3", "4", "3", "4"], "rating": 69, "rating_change": -1},
                        {"horse_no": 5, "horse_name": f"R{rno}五號黑馬", "brand_no": f"X{rno}05", "draw": 6, "weight": 127, "jockey": "賀銘年", "trainer": "羅富全", "last6": ["4", "5", "4", "3"], "rating": 66, "rating_change": -1},
                    ],
                }

            return {
                "meeting": {"date": race_date, "weekday": "星期六", "venue": "沙田", "venue_code": "ST"},
                "races": [_race(1, "13:00"), _race(2, "13:30")],
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            archives_dir = root / "archives"
            snapshots_dir = root / "prediction_snapshots"
            review_out = root / "post_race_review.json"
            dist_dir = root / "dist_racing"
            (dist_dir / "data").mkdir(parents=True, exist_ok=True)
            (dist_dir / "data" / "racing_snapshot.json").write_text(
                json.dumps({"meeting": {"date": race_date}, "races": []}),
                encoding="utf-8",
            )

            # Step 1: Initial 11:00 HKT pre-race archive (no scratchings)
            t_1100 = datetime(2026, 12, 26, 11, 0, tzinfo=hkt)
            analyzed_1 = analyze_full_meeting(_build_meeting_input(), [])
            odds_1 = {
                "date": race_date,
                "venue_code": "ST",
                "snapshot_timestamp": t_1100.isoformat(),
                "fetched_at": "2026-12-26 11:00 HKT",
                "by_race": {
                    1: {"race_no": 1, "available": True, "sell_status": "SELLING", "win_odds": {1: 2.6, 2: 4.5, 3: 5.2, 4: 8.0, 5: 14.0}, "place_odds": {1: 1.3, 2: 1.8, 3: 2.0, 4: 2.6, 5: 3.8}, "scratched_nos": []},
                    2: {"race_no": 2, "available": True, "sell_status": "SELLING", "win_odds": {1: 2.8, 2: 4.8, 3: 6.0, 4: 9.0, 5: 15.0}, "place_odds": {1: 1.4, 2: 1.9, 3: 2.1, 4: 2.8, 5: 4.0}, "scratched_nos": []},
                },
            }
            sync_1 = sync_race_day_archive(
                analyzed_1,
                odds_payload=odds_1,
                recent_results=[],
                archives_dir=archives_dir,
                snapshots_dir=snapshots_dir,
                now_hkt=t_1100,
                snapshot_ts=t_1100,
            )
            self.assertTrue(sync_1["ok"])
            self.assertEqual(sync_1["archived_races_count"], 2)
            self.assertEqual(sync_1["scratched_count"], 0)
            self.assertEqual(sync_1["settled_races_count"], 0)
            day_dir = archives_dir / race_date
            self.assertTrue((day_dir / "pre_race_snapshot.json").exists())
            self.assertTrue((day_dir / "latest_odds_snapshot.json").exists())
            self.assertTrue((day_dir / "scratched_runners.json").exists())
            hash_1 = sync_1["scratched_hash"]

            # Step 2: 12:00 HKT incremental scratching update (Race 1 #3 scratched)
            t_1200 = datetime(2026, 12, 26, 12, 0, tzinfo=hkt)
            analyzed_2 = analyze_full_meeting(_build_meeting_input(), [])
            odds_2 = {
                "date": race_date,
                "venue_code": "ST",
                "snapshot_timestamp": t_1200.isoformat(),
                "fetched_at": "2026-12-26 12:00 HKT",
                "by_race": {
                    1: {"race_no": 1, "available": True, "sell_status": "SELLING", "win_odds": {1: 2.2, 2: 4.0, 4: 6.8, 5: 12.0}, "place_odds": {1: 1.2, 2: 1.6, 4: 2.2, 5: 3.4}, "scratched_nos": [3], "scratched_reasons": {"3": "馬會實盤標示 SCR"}},
                    2: {"race_no": 2, "available": True, "sell_status": "SELLING", "win_odds": {1: 2.8, 2: 4.8, 3: 6.0, 4: 9.0, 5: 15.0}, "place_odds": {1: 1.4, 2: 1.9, 3: 2.1, 4: 2.8, 5: 4.0}, "scratched_nos": []},
                },
            }
            sync_2 = sync_race_day_archive(
                analyzed_2,
                odds_payload=odds_2,
                recent_results=[],
                archives_dir=archives_dir,
                snapshots_dir=snapshots_dir,
                now_hkt=t_1200,
                snapshot_ts=t_1200,
            )
            self.assertTrue(sync_2["scratched_changed"])
            self.assertEqual(sync_2["scratched_count"], 1)
            self.assertNotEqual(sync_2["scratched_hash"], hash_1)
            self.assertTrue(sync_2["pre_race_result"]["audit_path"])
            self.assertTrue(Path(sync_2["pre_race_result"]["audit_path"]).exists())
            self.assertTrue(sync_2["latest_odds_result"]["audit_path"])
            self.assertTrue(Path(sync_2["latest_odds_result"]["audit_path"]).exists())

            scr_doc = json.loads((day_dir / "scratched_runners.json").read_text(encoding="utf-8"))
            self.assertEqual(scr_doc["by_race"], {"1": [3]})
            self.assertEqual(len(scr_doc["history"]), 2)
            self.assertEqual(scr_doc["history"][-1]["added_by_race"], {"1": [3]})

            odds_doc = json.loads((day_dir / "latest_odds_snapshot.json").read_text(encoding="utf-8"))
            r1_odds_runners = odds_doc["races"][0]["runners"]
            active_r1 = [r for r in r1_odds_runners if not r["scratched"]]
            self.assertEqual(len(active_r1), 4)
            self.assertAlmostEqual(sum(r["win_prob"] for r in active_r1), 1.0, delta=0.005)
            self.assertAlmostEqual(sum(r["blended_win_prob_norm"] for r in active_r1), 1.0, delta=0.005)
            self.assertNotIn(3, [x["horse_no"] for x in odds_doc["races"][0]["legs"]])

            # Step 3: Stale timestamp (11:30 HKT < 12:00 HKT) MUST be rejected across all archive files
            t_1130_stale = datetime(2026, 12, 26, 11, 30, tzinfo=hkt)
            stale_pre = archive_pre_race_snapshot(
                analyzed_1,
                recent_results=[],
                archives_dir=archives_dir,
                snapshots_dir=snapshots_dir,
                now_hkt=t_1200,
                snapshot_ts=t_1130_stale,
            )
            stale_odds = archive_latest_odds_snapshot(
                analyzed_1,
                odds_payload=odds_1,
                archives_dir=archives_dir,
                now_hkt=t_1200,
                snapshot_ts=t_1130_stale,
            )
            stale_scr = archive_scratched_runners(
                race_date,
                "ST",
                analyzed_1,
                archives_dir=archives_dir,
                now_hkt=t_1200,
                snapshot_ts=t_1130_stale,
            )
            self.assertFalse(stale_pre["saved"])
            self.assertEqual(stale_pre["reason"], "stale_timestamp_rejected")
            self.assertFalse(stale_odds["saved"])
            self.assertEqual(stale_odds["reason"], "stale_timestamp_rejected")
            self.assertFalse(stale_scr["saved"])
            self.assertEqual(stale_scr["reason"], "stale_timestamp_rejected")
            # Confirm newer 12:00 HKT snapshot with #3 scratched was NOT overwritten
            pre_after_stale = json.loads((day_dir / "pre_race_snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(pre_after_stale["races"][0]["scratched_nos"], [3])

            # Step 4: Archive official race_results.json and run --date 2026-12-26 post-race review
            t_1900 = datetime(2026, 12, 26, 19, 0, tzinfo=hkt)
            official_results = [
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 1, "horse_no": 1, "horse_name": "R1一號膽", "brand_no": "X101", "place": 1, "win_odds": 2.2},
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 1, "horse_no": 2, "horse_name": "R1二號腳", "brand_no": "X102", "place": 2, "win_odds": 4.0},
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 1, "horse_no": 4, "horse_name": "R1四號替補", "brand_no": "X104", "place": 3, "win_odds": 6.8},
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 1, "horse_no": 5, "horse_name": "R1五號黑馬", "brand_no": "X105", "place": 4, "win_odds": 12.0},
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 2, "horse_no": 2, "horse_name": "R2二號腳", "brand_no": "X202", "place": 1, "win_odds": 4.8},
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 2, "horse_no": 1, "horse_name": "R2一號膽", "brand_no": "X201", "place": 2, "win_odds": 2.8},
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 2, "horse_no": 3, "horse_name": "R2三號焦點", "brand_no": "X203", "place": 3, "win_odds": 6.0},
                {"date": race_date, "venue": "沙田", "venue_code": "ST", "race_no": 2, "horse_no": 4, "horse_name": "R2四號替補", "brand_no": "X204", "place": 4, "win_odds": 9.0},
            ]
            res_arch = archive_race_results(
                race_date,
                official_results,
                venue="沙田",
                venue_code="ST",
                archives_dir=archives_dir,
                now_hkt=t_1900,
                snapshot_ts=t_1900,
            )
            self.assertTrue(res_arch["saved"])
            self.assertEqual(res_arch["settled_races_count"], 2)
            self.assertTrue((day_dir / "race_results.json").exists())

            # Locked post-race snapshot MUST refuse later overwrite even with a newer timestamp!
            t_2000 = datetime(2026, 12, 26, 20, 0, tzinfo=hkt)
            locked_try = archive_pre_race_snapshot(
                analyzed_1,
                recent_results=official_results,
                archives_dir=archives_dir,
                snapshots_dir=snapshots_dir,
                now_hkt=t_2000,
                snapshot_ts=t_2000,
            )
            self.assertFalse(locked_try["saved"])
            self.assertEqual(locked_try["reason"], "meeting_locked_settled")

            # Review strictly by --date 2026-12-26 from archives_dir (passing empty snapshots_dir & recent_results!)
            empty_snaps = root / "empty_snaps"
            empty_snaps.mkdir()
            rev_out = review_for_date(
                race_date=race_date,
                recent_results=[],
                snapshots_dir=empty_snaps,
                archives_dir=archives_dir,
                output_path=review_out,
                dist_dir=dist_dir,
            )
            self.assertEqual(rev_out["race_date"], race_date)
            self.assertEqual(rev_out["settled_races_count"], 2)
            self.assertTrue(rev_out["dist_updated"])
            self.assertIsNotNone(rev_out["daily_review"])
            self.assertEqual(rev_out["daily_review"]["summary"]["banker_wins"], 1)
            self.assertEqual(rev_out["daily_review"]["summary"]["banker_places"], 2)

            # Verify static site review JSON + inline racing_snapshot.json were updated
            dist_rev = json.loads((dist_dir / "data" / "post_race_review.json").read_text(encoding="utf-8"))
            self.assertEqual(dist_rev["latest_settled_date"], race_date)
            dist_snap = json.loads((dist_dir / "data" / "racing_snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(dist_snap["post_race_review"]["latest_settled_date"], race_date)

            # Verify Telegram dry-run summary renders cleanly for the specified date
            tg_msgs = build_post_race_review_messages(
                dashboard_url="https://example.github.io/racing/",
                review_date=race_date,
                review_data=rev_out["review"],
            )
            self.assertTrue(len(tg_msgs) >= 1)
            self.assertIn(race_date, tg_msgs[0])
            self.assertIn("沙田", tg_msgs[0])

    def test_anti_overbet_banker_gate_downgrade_and_loss_taxonomy(self) -> None:
        import tempfile
        from datetime import datetime, timedelta
        from models import evaluate_banker_overbet_gate
        from post_race_review import (
            HKT,
            build_and_save_post_race_review,
            save_prediction_snapshot,
        )
        from telegram_notifier import build_post_race_review_messages

        # 1. Low-odds hot favorite (< 1.8) with solid place prob -> OVERBET_NO_EDGE & routed to PQ_BANKER_ONLY
        clean_race = {
            "race_no": 1,
            "race_name": "低水熱膽測試讓賽",
            "post_time": "13:00",
            "venue": "沙田",
            "venue_code": "ST",
            "surface": "草地",
            "track": "A",
            "going": "好地",
            "distance": 1200,
            "race_class": "第三班",
            "rating_band": "80-60",
            "runners": [
                {"horse_no": 1, "horse_name": "超低水大熱", "brand_no": "OB01", "draw": 2, "weight": 124, "jockey": "潘頓", "trainer": "蔡約翰", "last6": ["2", "1", "2", "1"], "rating": 78, "rating_change": 2},
                {"horse_no": 2, "horse_name": "次選對手", "brand_no": "OB02", "draw": 5, "weight": 126, "jockey": "布文", "trainer": "呂健威", "last6": ["4", "5", "4", "3"], "rating": 71, "rating_change": 0},
                {"horse_no": 3, "horse_name": "三選對手", "brand_no": "OB03", "draw": 7, "weight": 127, "jockey": "田泰安", "trainer": "賀賢", "last6": ["6", "5", "7", "6"], "rating": 68, "rating_change": -1},
                {"horse_no": 4, "horse_name": "四選冷馬", "brand_no": "OB04", "draw": 9, "weight": 128, "jockey": "艾兆禮", "trainer": "告東尼", "last6": ["8", "9", "7", "8"], "rating": 65, "rating_change": -2},
                {"horse_no": 5, "horse_name": "五選冷馬", "brand_no": "OB05", "draw": 10, "weight": 128, "jockey": "梁家俊", "trainer": "方嘉柏", "last6": ["9", "10", "8", "9"], "rating": 63, "rating_change": -2},
                {"horse_no": 6, "horse_name": "六選冷馬", "brand_no": "OB06", "draw": 11, "weight": 129, "jockey": "何澤堯", "trainer": "羅富全", "last6": ["10", "9", "11", "10"], "rating": 61, "rating_change": -2},
                {"horse_no": 7, "horse_name": "七選冷馬", "brand_no": "OB07", "draw": 12, "weight": 129, "jockey": "班德禮", "trainer": "伍鵬志", "last6": ["11", "10", "9", "11"], "rating": 60, "rating_change": -2},
                {"horse_no": 8, "horse_name": "八選冷馬", "brand_no": "OB08", "draw": 13, "weight": 130, "jockey": "董明朗", "trainer": "蘇偉賢", "last6": ["12", "11", "10", "12"], "rating": 60, "rating_change": -2},
            ],
        }
        empty_hist = {"jockeys": {}, "trainers": {}, "combos": {}, "dominant_style": {}, "avg_late_gain": {}, "horse_runs": {}}
        an_r1 = analyze_race(clean_race, empty_hist)
        # Active probabilities strictly normalized to 1.0
        self.assertAlmostEqual(sum(r["win_prob"] for r in an_r1["runners"]), 1.0, delta=0.01)

        meeting_ob = {"meeting": {"date": "2026-12-26", "venue": "沙田", "venue_code": "ST"}, "races": [an_r1]}
        low_odds_payload = {
            "fetched_at": "2026-12-26 12:00 HKT",
            "by_race": {
                1: {
                    "race_no": 1,
                    "available": True,
                    "sell_status": "SELLING",
                    "updated_at": "2026-12-26 12:00 HKT",
                    "win_odds": {1: 1.45, 2: 7.5, 3: 11.0, 4: 18.0, 5: 25.0, 6: 35.0, 7: 45.0, 8: 60.0},
                    "place_odds": {1: 1.1, 2: 2.2, 3: 3.1, 4: 4.5, 5: 6.0, 6: 8.0, 7: 10.0, 8: 12.0},
                    "hot_favs": [1],
                    "odds_drops": {},
                }
            },
        }
        enr_ob = enrich_meeting_with_live_odds(meeting_ob, low_odds_payload)
        bk_ob = enr_ob["races"][0]["recommendations"]["banker"]
        self.assertEqual(bk_ob["gate_status"], "OVERBET_NO_EDGE")
        self.assertTrue(bk_ob["is_overbet_no_edge"])
        self.assertFalse(bk_ob["allow_win_q_banker"])
        self.assertFalse(bk_ob["is_safe_anchor"])
        self.assertEqual(bk_ob["recommended_action"], "PQ_BANKER_ONLY")
        self.assertIn("OVERBET_NO_EDGE", enr_ob["races"][0]["recommendations"]["banker_legs_str"])
        self.assertIn("位置Q膽", enr_ob["races"][0]["recommendations"]["banker_legs_str"])
        self.assertAlmostEqual(
            sum(r["blended_win_prob_norm"] for r in enr_ob["races"][0]["runners"]),
            1.0,
            delta=0.01,
        )

        # 2. Multi-condition downgrade: WEIGHT_TAX + PACE_LOCK + CHAOS_FIELD + SCRATCHING_PACE_SHIFT
        multi_risk_runner = {
            "horse_no": 1,
            "horse_name": "高危熱膽",
            "win_prob": 0.28,
            "place_prob": 0.54,
            "blended_win_prob_norm": 0.30,
            "blended_place_prob": 0.55,
            "effective_weight": 134,
            "rating_change": 8,
            "post_win_heavy_weight": True,
            "style": "後上",
            "draw": 11,
            "starts_count": 2,
            "factors": {"pace": 36.0},
            "tags": [{"text": "贏後加磅考驗", "tone": "amber"}],
        }
        multi_risk_race = {
            "pace": {"type": "偏慢步速"},
            "debutants_count": 4,
            "competitiveness": "新馬混戰",
            "entropy": 0.96,
            "scratched_count": 2,
            "scratched_front_runners_count": 1,
            "runners": [multi_risk_runner],
        }
        gate_multi = evaluate_banker_overbet_gate(
            multi_risk_runner,
            multi_risk_race,
            live_win_odds=2.3,  # < model_fair (3.57) * 0.78 = 2.78 AND negative EV
            live_ev=-0.18,
            base_is_safe_anchor=True,
            margin_over_2nd=5.5,
            avg_eff_weight=125.0,
        )
        self.assertEqual(gate_multi["gate_status"], "OVERBET_NO_EDGE")
        self.assertEqual(gate_multi["recommended_action"], "SKIP_RACE")
        self.assertEqual(gate_multi["confidence_tier"], "SKIP")
        self.assertEqual(gate_multi["downgrade_count"], 4)
        for code in ("WEIGHT_TAX", "PACE_LOCK", "CHAOS_FIELD", "SCRATCHING_PACE_SHIFT"):
            self.assertIn(code, gate_multi["downgrade_codes"])

        # Same multi-risk race WITHOUT live odds still auto-downgrades via DOWNGRADED_MULTI_RISK
        gate_pre = evaluate_banker_overbet_gate(
            multi_risk_runner,
            multi_risk_race,
            live_win_odds=None,
            base_is_safe_anchor=True,
            margin_over_2nd=5.5,
            avg_eff_weight=125.0,
        )
        self.assertEqual(gate_pre["gate_status"], "DOWNGRADED_MULTI_RISK")
        self.assertFalse(gate_pre["allow_win_q_banker"])
        self.assertFalse(gate_pre["is_safe_anchor"])
        self.assertIn(gate_pre["confidence_tier"], ("C", "SKIP"))

        # 3. Post-race review hot-banker loss taxonomy + 4-layer snapshot lock preservation
        race_date = "2026-12-26"
        # Construct 4 distinct losing hot-banker races (one per taxonomy bucket)
        def _build_analyzed_stub(
            rno: int,
            *,
            bk_name: str,
            brand: str,
            odds: float,
            gate_status: str = "PASS",
            dg_codes: list[str] | None = None,
            pace_type: str = "正常步速",
            style: str = "跟前",
            eff_w: int = 125,
            deb_cnt: int = 0,
            comp: str = "重心分明",
        ) -> dict[str, object]:
            return {
                "race_no": rno,
                "race_name": f"敗因測試第{rno}場",
                "post_time": f"{12 + rno}:00",
                "venue": "沙田",
                "venue_code": "ST",
                "surface": "草地",
                "track": "A",
                "going": "好地",
                "distance": 1400,
                "race_class": "第三班",
                "rating_band": "80-60",
                "field_size": 8,
                "active_field_size": 8,
                "place_spots": 3,
                "debutants_count": deb_cnt,
                "competitiveness": comp,
                "entropy": 0.88,
                "pace": {"type": pace_type, "hint": "", "buckets": {}},
                "live_odds_meta": {"available": True, "updated_at": "2026-12-26 11:30 HKT"},
                "recommendations": {
                    "banker": {
                        "horse_no": 1,
                        "horse_name": bk_name,
                        "score": 72.0,
                        "win_prob": 0.30,
                        "place_prob": 0.65,
                        "blended_win_prob": 0.32,
                        "blended_place_prob": 0.66,
                        "fair_win_odds": 3.1,
                        "model_fair_win_odds": 3.3,
                        "live_win_odds": odds,
                        "mkt_rank": 1,
                        "margin_over_2nd": 5.0,
                        "starts_count": 1 if "CHAOS_FIELD" in (dg_codes or []) else 5,
                        "style": style,
                        "effective_weight": eff_w,
                        "post_win_heavy_weight": "WEIGHT_TAX" in (dg_codes or []),
                        "is_safe_anchor": gate_status == "PASS" and not dg_codes,
                        "anchor_risk_flags": [],
                        "gate_status": gate_status,
                        "is_overbet_no_edge": gate_status == "OVERBET_NO_EDGE",
                        "allow_win_q_banker": gate_status != "OVERBET_NO_EDGE",
                        "recommended_action": "PQ_BANKER_ONLY" if gate_status == "OVERBET_NO_EDGE" else "WIN_Q_BANKER",
                        "downgrade_codes": dg_codes or [],
                        "downgrade_count": len(dg_codes or []),
                    },
                    "legs": [{"horse_no": 2, "horse_name": f"對手{rno}A"}, {"horse_no": 3, "horse_name": f"對手{rno}B"}],
                },
                "runners": [
                    {"horse_no": 1, "horse_name": bk_name, "brand_no": brand, "draw": 3, "model_rank": 1, "score": 72.0, "win_prob": 0.30, "place_prob": 0.65, "blended_win_prob_norm": 0.32, "blended_place_prob": 0.66, "fair_win_odds": 3.3, "live_win_odds": odds, "live_ev": round(0.32 * odds - 1.0, 4), "hot_favourite": True},
                    {"horse_no": 2, "horse_name": f"對手{rno}A", "brand_no": f"R{rno}B2", "draw": 4, "model_rank": 2, "score": 66.0, "win_prob": 0.25, "place_prob": 0.55, "blended_win_prob_norm": 0.25, "blended_place_prob": 0.55, "fair_win_odds": 4.0, "live_win_odds": 4.5, "live_ev": 0.125},
                    {"horse_no": 3, "horse_name": f"對手{rno}B", "brand_no": f"R{rno}B3", "draw": 5, "model_rank": 3, "score": 62.0, "win_prob": 0.20, "place_prob": 0.45, "blended_win_prob_norm": 0.20, "blended_place_prob": 0.45, "fair_win_odds": 5.0, "live_win_odds": 6.0, "live_ev": 0.20},
                    {"horse_no": 4, "horse_name": f"對手{rno}C", "brand_no": f"R{rno}B4", "draw": 6, "model_rank": 4, "score": 58.0, "win_prob": 0.25, "place_prob": 0.40, "blended_win_prob_norm": 0.23, "blended_place_prob": 0.40, "fair_win_odds": 4.3, "live_win_odds": 8.0, "live_ev": 0.84},
                ],
            }

        analyzed_4 = {
            "meeting": {"date": race_date, "weekday": "星期六", "venue": "沙田", "venue_code": "ST"},
            "races": [
                _build_analyzed_stub(1, bk_name="低水陷阱馬", brand="L001", odds=1.5, gate_status="OVERBET_NO_EDGE"),
                _build_analyzed_stub(2, bk_name="慢步速受困馬", brand="L002", odds=3.2, dg_codes=["PACE_LOCK"], pace_type="偏慢步速", style="後上"),
                _build_analyzed_stub(3, bk_name="負重加磅馬", brand="L003", odds=3.3, dg_codes=["WEIGHT_TAX"], eff_w=134),
                _build_analyzed_stub(4, bk_name="混戰新馬膽", brand="L004", odds=3.4, dg_codes=["CHAOS_FIELD"], deb_cnt=4, comp="新馬混戰"),
            ],
        }
        # All 4 hot bankers lose (finish 4th -> missed place as well)
        results_4: list[dict[str, object]] = []
        for rno, (bk_name, brand, odds) in enumerate(
            [("低水陷阱馬", "L001", 1.5), ("慢步速受困馬", "L002", 3.2), ("負重加磅馬", "L003", 3.3), ("混戰新馬膽", "L004", 3.4)],
            start=1,
        ):
            results_4.extend(
                [
                    {"date": race_date, "venue_code": "ST", "race_no": rno, "field_size": 8, "place": 1, "horse_name": f"對手{rno}A", "brand_no": f"R{rno}B2", "win_odds": 4.5},
                    {"date": race_date, "venue_code": "ST", "race_no": rno, "field_size": 8, "place": 2, "horse_name": f"對手{rno}B", "brand_no": f"R{rno}B3", "win_odds": 6.0},
                    {"date": race_date, "venue_code": "ST", "race_no": rno, "field_size": 8, "place": 3, "horse_name": f"對手{rno}C", "brand_no": f"R{rno}B4", "win_odds": 8.0},
                    {"date": race_date, "venue_code": "ST", "race_no": rno, "field_size": 8, "place": 4, "horse_name": bk_name, "brand_no": brand, "win_odds": odds},
                ]
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir) / "snapshots"
            out_json = Path(tmpdir) / "post_race_review.json"
            pre_dt = datetime(2026, 12, 26, 11, 0, tzinfo=HKT)
            s_res = save_prediction_snapshot(analyzed_4, recent_results=[], snapshots_dir=snap_dir, now_hkt=pre_dt)
            self.assertTrue(s_res["saved"])

            rev = build_and_save_post_race_review(
                recent_results=results_4,
                snapshots_dir=snap_dir,
                output_path=out_json,
                archives_dir=Path(tmpdir) / "no_archives",
            )
            self.assertEqual(rev["cumulative"]["hot_banker_losses"], 4)
            self.assertEqual(rev["cumulative"]["overbet_gate_blocked"], 1)
            by_code = {x["code"]: x for x in rev["hot_banker_loss_breakdown"]}
            for code in ("PRICE_TRAP", "PACE_LOCK", "WEIGHT_TAX", "CHAOS_FIELD"):
                self.assertEqual(by_code[code]["win_losses"], 1)
                self.assertEqual(by_code[code]["primary_count"], 1)

            day_by_code = {x["code"]: x for x in rev["daily_reviews"][0]["hot_banker_loss_breakdown"]}
            self.assertEqual(day_by_code["PRICE_TRAP"]["win_losses"], 1)

            # 4-layer snapshot overwrite protection must still lock & refuse overwrite after settlement
            s_after = save_prediction_snapshot(
                analyzed_4,
                recent_results=results_4,
                snapshots_dir=snap_dir,
                now_hkt=pre_dt + timedelta(hours=8),
            )
            self.assertFalse(s_after["saved"])
            self.assertEqual(s_after["reason"], "meeting_locked_settled")

            tg_msgs = build_post_race_review_messages(review_data=rev)
            joined = "\n".join(tg_msgs)
            self.assertIn("PRICE_TRAP", joined)
            self.assertIn("PACE_LOCK", joined)
            self.assertIn("WEIGHT_TAX", joined)
            self.assertIn("CHAOS_FIELD", joined)

    def test_post_race_review_insights_soft_risk_advisory_and_review_url_fix(self) -> None:
        from post_race_review import (
            attach_review_insights_to_meeting,
            build_review_insights_index,
            evaluate_banker_soft_risk_advisory,
        )
        from telegram_notifier import (
            _build_review_dashboard_url,
            _normalize_racing_dashboard_url,
            build_post_race_review_messages,
        )

        # Synthetic cumulative post_race_review fixture matching 2026-12-26 schema
        review_fixture = {
            "ok": True,
            "has_settled_reviews": True,
            "latest_settled_date": "2026-12-26",
            "cumulative": {
                "meetings_settled": 1,
                "races_settled": 11,
                "hot_banker_losses": 7,
                "hot_banker_place_losses": 3,
                "banker_win_rate": 0.0909,
                "banker_place_rate": 0.4545,
                "banker_3legs_q_rate": 0.1818,
                "banker_3legs_qp_rate": 0.2727,
                "value_bets": 6,
                "flat_profit": -6.0,
                "flat_roi_pct": -100.0,
                "kelly_final_bankroll": 97.61,
                "kelly_roi_pct": -2.39,
                "kelly_max_drawdown_pct": 2.39,
            },
            "tier_breakdown": [
                {"tier": "S", "races": 2, "banker_win_rate": 0.0, "banker_place_rate": 0.0, "q_rate": 0.0, "qp_rate": 0.0, "banker_flat_roi_pct": -100.0},
                {"tier": "A", "races": 0, "banker_win_rate": 0.0, "banker_place_rate": 0.0, "q_rate": 0.0, "qp_rate": 0.0, "banker_flat_roi_pct": 0.0},
                {"tier": "B", "races": 6, "banker_win_rate": 0.1667, "banker_place_rate": 0.6667, "q_rate": 0.1667, "qp_rate": 0.3333, "banker_flat_roi_pct": -30.0},
                {"tier": "C", "races": 3, "banker_win_rate": 0.3333, "banker_place_rate": 0.3333, "q_rate": 0.3333, "qp_rate": 0.3333, "banker_flat_roi_pct": 20.0},
            ],
            "ev_breakdown": [
                {"key": "neg", "bucket": "< 0%（負EV）", "count": 113, "actual_win_pct": 9.73, "actual_place_pct": 23.89, "flat_roi_pct": -9.12},
                {"key": "low", "bucket": "0% ~ +5%", "count": 3, "actual_win_pct": 0.0, "actual_place_pct": 33.3, "flat_roi_pct": -100.0},
                {"key": "mid", "bucket": "+5% ~ +12%", "count": 5, "actual_win_pct": 20.0, "actual_place_pct": 60.0, "flat_roi_pct": 45.0},
                {"key": "high", "bucket": "+12% ~ +25%", "count": 10, "actual_win_pct": 10.0, "actual_place_pct": 30.0, "flat_roi_pct": -20.0},
                {"key": "ultra", "bucket": "≥ +25%（高值博）", "count": 2, "actual_win_pct": 0.0, "actual_place_pct": 0.0, "flat_roi_pct": -100.0},
            ],
            "hot_banker_loss_breakdown": [
                {"code": "PRICE_TRAP", "win_losses": 7, "place_losses": 3, "primary_count": 7, "share_pct": 100.0},
                {"code": "PACE_LOCK", "win_losses": 0, "place_losses": 0, "primary_count": 0, "share_pct": 0.0},
                {"code": "WEIGHT_TAX", "win_losses": 4, "place_losses": 2, "primary_count": 0, "share_pct": 57.1},
                {"code": "CHAOS_FIELD", "win_losses": 4, "place_losses": 2, "primary_count": 0, "share_pct": 57.1},
            ],
            "daily_reviews": [
                {
                    "date": "2026-12-26",
                    "weekday": "星期六",
                    "venue": "沙田",
                    "races_settled": 11,
                    "races_total": 11,
                    "summary": {"banker_wins": 1, "banker_places": 5},
                    "races": [
                        {"race_no": 1, "hot_banker_loss": {"causes": ["PRICE_TRAP", "WEIGHT_TAX", "CHAOS_FIELD"], "missed_place": True}},
                        {"race_no": 3, "hot_banker_loss": {"causes": ["PRICE_TRAP", "WEIGHT_TAX"], "missed_place": False}},
                        {"race_no": 5, "hot_banker_loss": {"causes": ["PRICE_TRAP", "CHAOS_FIELD"], "missed_place": True}},
                    ],
                }
            ],
        }

        # 1. Tier & EV sample-size gating (<5 -> 樣本累積中; >=5 -> historical hit/ROI)
        idx = build_review_insights_index(review_fixture)
        self.assertFalse(idx["tiers"]["S"]["sufficient"])
        self.assertIn("樣本累積中", idx["tiers"]["S"]["summary_text"])
        self.assertFalse(idx["tiers"]["A"]["sufficient"])
        self.assertIn("樣本累積中", idx["tiers"]["A"]["compact_text"])
        self.assertTrue(idx["tiers"]["B"]["sufficient"])
        self.assertIn("67%", idx["tiers"]["B"]["summary_text"])
        self.assertIn("-30%", idx["tiers"]["B"]["summary_text"])
        self.assertFalse(idx["ev_buckets"]["low"]["sufficient"])
        self.assertIn("樣本累積中", idx["ev_buckets"]["low"]["compact_text"])
        self.assertTrue(idx["ev_buckets"]["mid"]["sufficient"])
        self.assertIn("+45%", idx["ev_buckets"]["mid"]["compact_text"])
        self.assertEqual(idx["loss_combos"]["PRICE_TRAP+WEIGHT_TAX"]["win_losses"], 2)
        self.assertEqual(idx["loss_combos"]["PRICE_TRAP+CHAOS_FIELD"]["win_losses"], 2)

        # 2. Soft risk advisory triggers on PRICE_TRAP + WEIGHT_TAX and PRICE_TRAP + CHAOS_FIELD
        race_pw = {
            "race_no": 1,
            "debutants_count": 0,
            "competitiveness": "重心分明",
            "runners": [{"horse_no": 1, "win_prob": 0.25, "effective_weight": 133, "post_win_heavy_weight": True}],
        }
        bk_pw = {
            "horse_no": 1,
            "horse_name": "負重熱膽",
            "win_prob": 0.25,
            "live_win_odds": 1.6,
            "gate_status": "OVERBET_NO_EDGE",
            "is_overbet_no_edge": True,
            "downgrade_codes": ["WEIGHT_TAX"],
            "anchor_risk_flags": ["上仗贏馬後負重磅／大幅加分"],
        }
        adv_pw = evaluate_banker_soft_risk_advisory(race_pw, bk_pw, review_data=review_fixture)
        self.assertTrue(adv_pw["triggered"])
        self.assertEqual(adv_pw["severity"], "high")
        self.assertIn("PRICE_TRAP", adv_pw["active_codes"])
        self.assertIn("WEIGHT_TAX", adv_pw["active_codes"])
        self.assertIn("避開重注獨贏", adv_pw["badge_text"])
        self.assertIn("歷史同組合倒灶 2 場", adv_pw["detail_text"])

        race_pc = {
            "race_no": 2,
            "debutants_count": 4,
            "competitiveness": "新馬混戰",
            "runners": [{"horse_no": 2, "win_prob": 0.24, "effective_weight": 122, "starts_count": 2}],
        }
        bk_pc = {
            "horse_no": 2,
            "horse_name": "新馬低水膽",
            "win_prob": 0.24,
            "live_win_odds": 1.7,
            "is_overbet_no_edge": True,
            "downgrade_codes": ["CHAOS_FIELD"],
            "starts_count": 2,
        }
        adv_pc = evaluate_banker_soft_risk_advisory(race_pc, bk_pc, review_data=review_fixture)
        self.assertTrue(adv_pc["triggered"])
        self.assertIn("CHAOS_FIELD", adv_pc["active_codes"])
        self.assertIn("避開重注獨贏", adv_pc["badge_text"])

        # Clean banker with fair value odds and no stacked risk does NOT trigger soft risk advisory
        race_clean = {
            "race_no": 3,
            "debutants_count": 0,
            "competitiveness": "重心分明",
            "runners": [{"horse_no": 5, "win_prob": 0.30, "effective_weight": 124, "starts_count": 8}],
        }
        bk_clean = {
            "horse_no": 5,
            "horse_name": "合理穩膽",
            "win_prob": 0.30,
            "live_win_odds": 3.5,
            "live_ev": 0.05,
            "is_safe_anchor": True,
            "gate_status": "PASS",
            "downgrade_codes": [],
            "starts_count": 8,
        }
        adv_clean = evaluate_banker_soft_risk_advisory(race_clean, bk_clean, review_data=review_fixture)
        self.assertFalse(adv_clean["triggered"])

        # 3. attach_review_insights_to_meeting enriches metadata without modifying runner win_prob
        meeting_stub = {
            "races": [
                {
                    **race_pw,
                    "recommendations": {"banker": dict(bk_pw)},
                }
            ],
            "best_bets": [{"race_no": 1, "horse_no": 1, "horse_name": "負重熱膽"}],
        }
        attach_review_insights_to_meeting(meeting_stub, review_fixture)
        self.assertEqual(meeting_stub["races"][0]["runners"][0]["win_prob"], 0.25)
        self.assertTrue(meeting_stub["races"][0]["recommendations"]["soft_risk_advisory"]["triggered"])
        self.assertTrue(meeting_stub["best_bets"][0]["soft_risk_advisory"]["triggered"])
        self.assertIn("樣本累積中", meeting_stub["best_bets"][0]["tier_history"]["compact_text"])

        # 4. Telegram GitHub Pages #review URL 404 fix
        legacy_url = "https://appleboyapplegirl12-pixel.github.io/AutoStockScreener/racing/?r=998877"
        fixed_review_url = _build_review_dashboard_url(legacy_url)
        self.assertEqual(
            fixed_review_url,
            "https://appleboyapplegirl12-pixel.github.io/FootballAnalyzer/racing/index.html?r=998877&tab=review#review",
        )
        self.assertEqual(
            _build_review_dashboard_url("https://appleboyapplegirl12-pixel.github.io/FootballAnalyzer/racing"),
            "https://appleboyapplegirl12-pixel.github.io/FootballAnalyzer/racing/index.html?tab=review#review",
        )
        self.assertEqual(
            _normalize_racing_dashboard_url(legacy_url),
            "https://appleboyapplegirl12-pixel.github.io/FootballAnalyzer/racing/index.html?r=998877",
        )
        import html as _html
        tg_rev_msgs = build_post_race_review_messages(dashboard_url=legacy_url, review_data=review_fixture)
        self.assertIn(_html.escape(fixed_review_url), tg_rev_msgs[0])

        # 5. Static frontend & workflow regression assertions
        app_js = (BASE_DIR / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('"X-Normalize-Scratchings": "1"', app_js)
        self.assertIn("樣本累積中", app_js)
        self.assertIn("避開重注獨贏", app_js)
        for wf_name in ("racing_archive.yml", "racing_review.yml", "football_daily.yml"):
            wf_path = BASE_DIR.parent / ".github" / "workflows" / wf_name
            if wf_path.exists():
                wf_txt = wf_path.read_text(encoding="utf-8")
                self.assertNotIn("${{ github.event.repository.name }}/racing/", wf_txt)

    def test_worker_and_python_client_headers_no_origin_403(self) -> None:
        import json
        import shutil
        import subprocess
        from hkjc_racing_odds import _build_request_headers as racing_headers

        fb_dir = str(BASE_DIR.parent / "football_analyzer")
        if fb_dir not in sys.path:
            sys.path.insert(0, fb_dir)
        from hkjc_odds_fetcher import _build_request_headers as football_headers

        proxy_url = "https://hkjc-odds-proxy.example.workers.dev"
        direct_url = "https://info.cld.hkjc.com/graphql/base/"

        # Direct HKJC keeps Origin/Referer and omits proxy-only X-Normalize-Scratchings
        r_direct = racing_headers(direct_url)
        self.assertEqual(r_direct.get("Origin"), "https://bet.hkjc.com")
        self.assertNotIn("X-Normalize-Scratchings", r_direct)

        # Proxy calls omit Origin/Referer so Cloudflare Worker never rejects Python with 403
        r_proxy = racing_headers(proxy_url)
        self.assertNotIn("Origin", r_proxy)
        self.assertNotIn("Referer", r_proxy)
        self.assertEqual(r_proxy.get("X-Normalize-Scratchings"), "1")

        f_proxy = football_headers(proxy_url)
        self.assertNotIn("Origin", f_proxy)
        self.assertNotIn("Referer", f_proxy)

        # Execute cloudflare_worker/hkjc_proxy_worker.js directly under Node if installed
        node_bin = shutil.which("node")
        worker_file = BASE_DIR.parent / "cloudflare_worker" / "hkjc_proxy_worker.js"
        if node_bin and worker_file.exists():
            from data_fetcher import compute_scratched_hash

            js_script = f"""
import worker from {json.dumps(worker_file.as_uri())};
globalThis.fetch = async () => new Response(JSON.stringify({{
  data: {{ raceMeetings: [{{ pmPools: [{{ oddsType: "WIN", sellStatus: "SELLING", oddsNodes: [
    {{ combString: "01", oddsValue: "2.5" }},
    {{ combString: "02", oddsValue: "4.0" }},
    {{ combString: "03", oddsValue: "SCR" }}
  ]}}] }}] }}
}}), {{ status: 200, headers: {{ "Content-Type": "application/json" }} }});

const health = await worker.fetch(new Request("https://proxy.test/", {{ method: "GET" }}), {{}});
const badOrigin = await worker.fetch(new Request("https://proxy.test/", {{
  method: "POST",
  headers: {{ "Content-Type": "application/json", "Origin": "https://bet.hkjc.com" }},
  body: JSON.stringify({{ query: "query {{ raceMeetings(date:\\"2026-12-29\\", venueCode:\\"HV\\") {{ pmPools {{ id }} }} }}" }})
}}), {{}});
const pythonNoOrigin = await worker.fetch(new Request("https://proxy.test/", {{
  method: "POST",
  headers: {{ "Content-Type": "application/json", "X-Normalize-Scratchings": "1" }},
  body: JSON.stringify({{
    variables: {{ date: "2026-12-29", venueCode: "HV", raceNo: 1 }},
    query: "query {{ raceMeetings(date:\\"2026-12-29\\", venueCode:\\"HV\\") {{ pmPools {{ id }} }} }}"
  }})
}}), {{}});
const pyBody = await pythonNoOrigin.json();
console.log(JSON.stringify({{
  healthStatus: health.status,
  badOriginStatus: badOrigin.status,
  pythonStatus: pythonNoOrigin.status,
  headerHash: pythonNoOrigin.headers.get("X-Scratched-Hash"),
  headerNos: pythonNoOrigin.headers.get("X-Scratched-Nos"),
  proxyScratchings: pyBody._proxy_scratchings
}}));
"""
            proc = subprocess.run(
                [node_bin, "--input-type=module", "-e", js_script],
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["healthStatus"], 200)
            self.assertEqual(out["badOriginStatus"], 403)
            self.assertEqual(out["pythonStatus"], 200)
            self.assertEqual(out["headerNos"], "3")
            expected_hash = compute_scratched_hash({1: [3]})
            self.assertEqual(out["headerHash"], expected_hash)
            self.assertEqual(out["proxyScratchings"]["scratched_hash"], expected_hash)

    def test_late_scratched_exclusion_notified_dedup_and_timestamp_priority(self) -> None:
        import tempfile
        from post_race_review import (
            _snapshot_priority_key,
            evaluate_post_race_review,
            is_review_already_notified,
            load_last_review_notified_date,
            mark_review_notified_date,
        )

        # 1. Timestamp priority must compare chronologically across ISO-8601 and HKT strings
        older_iso = {"locked": False, "live_odds_open_races": 0, "races": [1], "snapshot_timestamp": "2026-12-27T18:45:05+08:00"}
        newer_hkt = {"locked": False, "live_odds_open_races": 0, "races": [1], "updated_at": "2026-12-27 18:50 HKT"}
        self.assertGreater(_snapshot_priority_key(newer_hkt), _snapshot_priority_key(older_iso))

        # 2. Multi-date notified deduplication + partial settlement upgrade
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "last_review_notified.json"
            mark_review_notified_date("2026-12-26", path=p, races_settled=11, races_total=11)
            self.assertTrue(is_review_already_notified("2026-12-26", races_settled=11, races_total=11, path=p))
            # Backfilling an older date must NOT overwrite last_notified_date or lose 2026-12-26
            mark_review_notified_date("2026-12-20", path=p, races_settled=10, races_total=10)
            self.assertEqual(load_last_review_notified_date(path=p), "2026-12-26")
            self.assertTrue(is_review_already_notified("2026-12-26", races_settled=11, races_total=11, path=p))
            self.assertTrue(is_review_already_notified("2026-12-20", races_settled=10, races_total=10, path=p))
            # Partial notification (8/11) must NOT block subsequent full settlement (11/11)
            mark_review_notified_date("2026-12-29", path=p, races_settled=8, races_total=11)
            self.assertTrue(is_review_already_notified("2026-12-29", races_settled=8, races_total=11, path=p))
            self.assertFalse(is_review_already_notified("2026-12-29", races_settled=11, races_total=11, path=p))

        # 3. Late-scratched horse (absent from results, present in archived scratched_runners) excluded from review
        snap = {
            "meeting": {"date": "2026-12-26", "venue": "沙田", "venue_code": "ST", "total_races": 1},
            "races": [
                {
                    "race_no": 1,
                    "distance": 1200,
                    "tier": "A",
                    "banker": {"horse_no": 1, "horse_name": "頭馬", "brand_no": "B001", "win_prob": 0.4, "live_win_odds": 2.5},
                    "legs": [
                        {"horse_no": 3, "horse_name": "晚退馬", "brand_no": "B003"},
                        {"horse_no": 2, "horse_name": "亞軍", "brand_no": "B002"},
                    ],
                    "top3": [
                        {"horse_no": 1, "horse_name": "頭馬", "brand_no": "B001"},
                        {"horse_no": 3, "horse_name": "晚退馬", "brand_no": "B003"},
                        {"horse_no": 2, "horse_name": "亞軍", "brand_no": "B002"},
                    ],
                    "dark_horse": {"horse_no": 3, "horse_name": "晚退馬", "brand_no": "B003"},
                    "runners": [
                        {"horse_no": 1, "horse_name": "頭馬", "brand_no": "B001", "win_prob": 0.4, "live_win_odds": 2.5},
                        {"horse_no": 2, "horse_name": "亞軍", "brand_no": "B002", "win_prob": 0.25, "live_win_odds": 4.0},
                        {"horse_no": 3, "horse_name": "晚退馬", "brand_no": "B003", "win_prob": 0.15, "live_win_odds": 6.0},
                        {"horse_no": 4, "horse_name": "季軍", "brand_no": "B004", "win_prob": 0.10, "live_win_odds": 9.0},
                        {"horse_no": 5, "horse_name": "殿軍", "brand_no": "B005", "win_prob": 0.10, "live_win_odds": 12.0},
                    ],
                }
            ],
        }
        results = [
            {"date": "2026-12-26", "race_no": 1, "place": 1, "horse_name": "頭馬", "brand_no": "B001", "win_odds": 2.4, "field_size": 4},
            {"date": "2026-12-26", "race_no": 1, "place": 2, "horse_name": "亞軍", "brand_no": "B002", "win_odds": 4.2, "field_size": 4},
            {"date": "2026-12-26", "race_no": 1, "place": 3, "horse_name": "季軍", "brand_no": "B004", "win_odds": 8.5, "field_size": 4},
            {"date": "2026-12-26", "race_no": 1, "place": 4, "horse_name": "殿軍", "brand_no": "B005", "win_odds": 14.0, "field_size": 4},
        ]
        rev = evaluate_post_race_review(
            snapshots=[snap],
            recent_results=results,
            archived_scratched={"2026-12-26": {1: {3}}},
        )
        r1 = rev["daily_reviews"][0]["races"][0]
        self.assertNotIn("#3 晚退馬", r1["legs"])
        self.assertEqual(rev["cumulative"]["dark_horse_place_rate"], 0.0)
        self.assertEqual(rev["cumulative"]["runners_settled"], 4)

    def test_archive_cascading_lock_without_pre_race_and_noop_audit_dedup(self) -> None:
        import json
        import tempfile
        from datetime import datetime
        from post_race_review import HKT
        from race_day_archive import archive_pre_race_snapshot, archive_race_results

        rc = _build_synthetic_racecard_fixture()
        analyzed = analyze_full_meeting(rc, _build_synthetic_recent_results_fixture())
        m_date = analyzed["meeting"]["date"]
        t1 = datetime(2026, 12, 29, 12, 0, 0, tzinfo=HKT)
        t2 = datetime(2026, 12, 29, 12, 5, 0, tzinfo=HKT)

        with tempfile.TemporaryDirectory() as tmpdir:
            arch_root = Path(tmpdir) / "archives"
            snap_root = Path(tmpdir) / "snapshots"

            # 1. No-op repeat archive must NOT duplicate audit/ files
            res1 = archive_pre_race_snapshot(analyzed, archives_dir=arch_root, snapshots_dir=snap_root, now_hkt=t1)
            self.assertTrue(res1["saved"])
            res2 = archive_pre_race_snapshot(analyzed, archives_dir=arch_root, snapshots_dir=snap_root, now_hkt=t2)
            self.assertFalse(res2["saved"])
            self.assertEqual(res2["reason"], "unchanged_content")
            audit_dir = arch_root / m_date / "audit"
            audit_files = list(audit_dir.glob("*.json")) if audit_dir.exists() else []
            self.assertEqual(len(audit_files), 0)

            # 2. Cascading lock when pre_race_snapshot.json is absent (like 2026-12-26)
            d2 = "2026-12-26"
            d2_dir = arch_root / d2
            d2_dir.mkdir(parents=True, exist_ok=True)
            (d2_dir / "latest_odds_snapshot.json").write_text(
                json.dumps({"race_date": d2, "total_races": 1, "locked": False, "races": [{"race_no": 1}]}),
                encoding="utf-8",
            )
            (d2_dir / "scratched_runners.json").write_text(
                json.dumps({"race_date": d2, "locked": False, "by_race": {"1": [3]}}),
                encoding="utf-8",
            )
            archive_race_results(
                d2,
                [
                    {"date": d2, "race_no": 1, "place": 1, "horse_name": "勝馬", "brand_no": "X1", "win_odds": 3.0},
                    {"date": d2, "race_no": 1, "place": 2, "horse_name": "亞軍", "brand_no": "X2", "win_odds": 5.0},
                ],
                archives_dir=arch_root,
                now_hkt=t2,
            )
            self.assertTrue(json.loads((d2_dir / "latest_odds_snapshot.json").read_text(encoding="utf-8"))["locked"])
            self.assertTrue(json.loads((d2_dir / "scratched_runners.json").read_text(encoding="utf-8"))["locked"])

    def test_race_day_auto_probe_and_pre_race_window(self) -> None:
        import json
        import shutil
        import subprocess
        import tempfile
        from datetime import datetime
        from unittest.mock import patch
        from data_fetcher import (
            HKT,
            evaluate_pre_race_window,
            probe_race_day_via_graphql,
            probe_today_race_day,
        )

        # 1. Pre-race window evaluation: [post_time - 35m, post_time + 5m]
        races_sched = [
            {"race_no": 1, "post_time": "12:30"},
            {"race_no": 2, "post_time": "13:00"},
        ]
        # 11:50 HKT -> T-40m before R1 (outside window)
        w_before = evaluate_pre_race_window(races_sched, "2027-01-01", now_hkt=datetime(2027, 1, 1, 11, 50, tzinfo=HKT))
        self.assertFalse(w_before["window_active"])
        self.assertEqual(w_before["in_window_races"], [])
        self.assertEqual(w_before["next_race_no"], 1)

        # 11:55 HKT -> T-35m before R1 (inclusive start of window)
        w_start = evaluate_pre_race_window(races_sched, "2027-01-01", now_hkt=datetime(2027, 1, 1, 11, 55, tzinfo=HKT))
        self.assertTrue(w_start["window_active"])
        self.assertEqual(w_start["in_window_races"], [1])

        # 12:33 HKT -> R1 is +3m (late-gate grace inside window), R2 is T-27m (inside window)
        w_late_gate = evaluate_pre_race_window(races_sched, "2027-01-01", now_hkt=datetime(2027, 1, 1, 12, 33, tzinfo=HKT))
        self.assertTrue(w_late_gate["window_active"])
        self.assertEqual(w_late_gate["in_window_races"], [1, 2])

        # 13:06 HKT -> R2 is +6m (past +5m grace cap -> outside window)
        w_after = evaluate_pre_race_window(races_sched, "2027-01-01", now_hkt=datetime(2027, 1, 1, 13, 6, tzinfo=HKT))
        self.assertFalse(w_after["window_active"])
        self.assertEqual(w_after["in_window_races"], [])

        # 2. Non-race day probe -> is_race_day=False, does NOT write racecard.json
        with tempfile.TemporaryDirectory() as tmpdir:
            rc_path = Path(tmpdir) / "racecard.json"
            future_rc = {
                "ok": True,
                "meeting": {"date": "2027-01-01", "venue": "沙田", "venue_code": "ST"},
                "races": [{"race_no": 1, "post_time": "12:30", "runners": [{"horse_no": 1}]}],
            }
            with patch("data_fetcher.fetch_upcoming_meeting", return_value=future_rc):
                probe_off = probe_today_race_day(
                    target_date="2026-12-31",
                    now_hkt=datetime(2026, 12, 31, 12, 0, tzinfo=HKT),
                    sync_racecard=True,
                    graphql_transport=lambda payload: {"data": {"raceMeetings": []}},
                    racecard_path=rc_path,
                )
            self.assertFalse(probe_off["is_race_day"])
            self.assertEqual(probe_off["next_meeting_date"], "2027-01-01")
            self.assertFalse(probe_off["racecard_synced"])
            self.assertFalse(rc_path.exists())

            # 3. Holiday race day (e.g. Friday 2027-01-01 元旦賽) detected via RaceCard -> syncs racecard.json
            with patch("data_fetcher.fetch_upcoming_meeting", return_value=future_rc):
                probe_holiday = probe_today_race_day(
                    target_date="2027-01-01",
                    now_hkt=datetime(2027, 1, 1, 12, 10, tzinfo=HKT),
                    sync_racecard=True,
                    racecard_path=rc_path,
                )
            self.assertTrue(probe_holiday["is_race_day"])
            self.assertTrue(probe_holiday["racecard_synced"])
            self.assertTrue(probe_holiday["window_active"])
            self.assertEqual(probe_holiday["in_window_races"], [1])
            self.assertEqual(probe_holiday["source"], "racecard")
            self.assertTrue(rc_path.exists())

            # 4. GraphQL/Worker fallback when RaceCard.aspx fails
            def _mock_gql(payload: dict[str, object]) -> dict[str, object]:
                return {
                    "data": {
                        "raceMeetings": [
                            {
                                "id": "M1",
                                "date": "2027-01-01",
                                "venueCode": "ST",
                                "status": "DEFINED",
                                "races": [
                                    {"no": 1, "postTime": "2027-01-01T12:30:00+08:00", "status": "DEFINED"},
                                    {"no": 2, "postTime": "2027-01-01T13:00:00+08:00", "status": "DEFINED"},
                                ],
                            }
                        ]
                    }
                }

            gql_only = probe_race_day_via_graphql("2027-01-01", transport=_mock_gql)
            self.assertTrue(gql_only["is_race_day"])
            self.assertEqual(gql_only["races"][0]["post_time"], "12:30")

            # Live HKJC sp4e_racing_pmPool format: MTG_20270101_0001WIN1 + START_SELL
            def _mock_pmpool(payload: dict[str, object]) -> dict[str, object]:
                return {
                    "data": {
                        "raceMeetings": [
                            {
                                "pmPools": [
                                    {
                                        "id": "MTG_20270101_0001WIN1",
                                        "status": "START_SELL",
                                        "sellStatus": "START_SELL",
                                        "oddsType": "WIN",
                                        "leg": {"number": 1, "races": [1]},
                                        "oddsNodes": [{"combString": "01", "oddsValue": "3.6"}],
                                    }
                                ]
                            }
                        ]
                    }
                }

            gql_pm_match = probe_race_day_via_graphql("2027-01-01", transport=_mock_pmpool)
            self.assertTrue(gql_pm_match["is_race_day"])
            self.assertEqual(gql_pm_match["date"], "2027-01-01")
            gql_pm_off = probe_race_day_via_graphql("2026-12-31", transport=_mock_pmpool)
            self.assertFalse(gql_pm_off["is_race_day"])
            self.assertEqual(gql_pm_off["next_meeting_date"], "2027-01-01")

            rc_path2 = Path(tmpdir) / "racecard2.json"
            with patch("data_fetcher.fetch_upcoming_meeting", side_effect=RuntimeError("network down")):
                probe_fb = probe_today_race_day(
                    target_date="2027-01-01",
                    now_hkt=datetime(2027, 1, 1, 12, 32, tzinfo=HKT),
                    sync_racecard=True,
                    graphql_transport=_mock_gql,
                    racecard_path=rc_path2,
                )
            self.assertTrue(probe_fb["is_race_day"])
            self.assertEqual(probe_fb["source"], "graphql_proxy")
            self.assertTrue(probe_fb["window_active"])
            self.assertEqual(probe_fb["in_window_races"], [1, 2])

        # 5. Cloudflare Worker exposes X-Race-Day-Found, X-Race-Count & X-Pool-Meeting-Date
        node_bin = shutil.which("node")
        worker_file = BASE_DIR.parent / "cloudflare_worker" / "hkjc_proxy_worker.js"
        if node_bin and worker_file.exists():
            js_script = f"""
import worker from {json.dumps(worker_file.as_uri())};
globalThis.fetch = async () => new Response(JSON.stringify({{
  data: {{ raceMeetings: [{{ pmPools: [{{ id: "MTG_20270101_0001WIN1", status: "START_SELL", sellStatus: "START_SELL", oddsType: "WIN", oddsNodes: [{{ combString: "01", oddsValue: "3.6" }}] }}] }}] }}
}}), {{ status: 200, headers: {{ "Content-Type": "application/json" }} }});
const respMatch = await worker.fetch(new Request("https://proxy.test/", {{
  method: "POST",
  headers: {{ "Content-Type": "application/json" }},
  body: JSON.stringify({{
    variables: {{ date: "2027-01-01", venueCode: "ST", raceNo: 1 }},
    query: "query sp4e_racing_pmPool($date: String) {{ raceMeetings(date: $date) {{ pmPools {{ id }} }} }}"
  }})
}}), {{}});
const respOff = await worker.fetch(new Request("https://proxy.test/", {{
  method: "POST",
  headers: {{ "Content-Type": "application/json" }},
  body: JSON.stringify({{
    variables: {{ date: "2026-12-31", venueCode: "ST", raceNo: 1 }},
    query: "query sp4e_racing_pmPool($date: String) {{ raceMeetings(date: $date) {{ pmPools {{ id }} }} }}"
  }})
}}), {{}});
console.log(JSON.stringify({{
  status: respMatch.status,
  foundMatch: respMatch.headers.get("X-Race-Day-Found"),
  foundOff: respOff.headers.get("X-Race-Day-Found"),
  poolDate: respMatch.headers.get("X-Pool-Meeting-Date")
}}));
"""
            proc = subprocess.run([node_bin, "--input-type=module", "-e", js_script], capture_output=True, text=True, check=True)
            out = json.loads(proc.stdout.strip())
            self.assertEqual(out["status"], 200)
            self.assertEqual(out["foundMatch"], "1")
            self.assertEqual(out["foundOff"], "0")
            self.assertEqual(out["poolDate"], "2027-01-01")

    def test_dynamic_pool_locking_late_gate_tolerance_and_odds_history(self) -> None:
        import tempfile
        from datetime import datetime, timedelta
        from post_race_review import HKT, evaluate_race_lock_state, load_all_prediction_snapshots, save_prediction_snapshot

        rc = _build_synthetic_racecard_fixture()
        rr = _build_synthetic_recent_results_fixture()
        m_date = rc["meeting"]["date"]
        r1_post_str = rc["races"][0]["post_time"]  # "18:40"
        r1_h, r1_m = (int(x) for x in r1_post_str.split(":"))
        r1_post_dt = datetime.strptime(m_date, "%Y-%m-%d").replace(hour=r1_h, minute=r1_m, tzinfo=HKT)

        def _make_odds_payload(h1_win: float, sell_status: str = "SELLING", pool_status: str = "SELLINGSTARTED", upd: str = "") -> dict[str, object]:
            by_race = {}
            for r in rc["races"]:
                rno = int(r["race_no"])
                win_map = {}
                pla_map = {}
                for idx, h in enumerate(r["runners"]):
                    hno = int(h["horse_no"])
                    w = h1_win if (rno == 1 and idx == 0) else round(3.0 + idx * 1.8, 1)
                    win_map[hno] = w
                    pla_map[hno] = round(max(1.2, 1.0 + (w - 1.0) * 0.3), 1)
                by_race[rno] = {
                    "race_no": rno,
                    "available": sell_status not in ("STOP_SELL", "CLOSED"),
                    "sell_status": sell_status,
                    "pool_status": pool_status,
                    "updated_at": upd,
                    "win_odds": win_map if sell_status not in ("STOP_SELL", "CLOSED") else {},
                    "place_odds": pla_map if sell_status not in ("STOP_SELL", "CLOSED") else {},
                    "hot_favs": [int(r["runners"][0]["horse_no"])],
                    "odds_drops": {},
                    "scratched_nos": [],
                }
            return {
                "ok": True,
                "date": m_date,
                "venue_code": rc["meeting"]["venue_code"],
                "open_races": len(by_race) if sell_status not in ("STOP_SELL", "CLOSED") else 0,
                "by_race": by_race,
                "fetched_at": upd,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir)

            # 1. Early odds capture at T-120m (horse #1 @ 3.2)
            an_early = enrich_meeting_with_live_odds(
                analyze_full_meeting(rc, rr),
                _make_odds_payload(3.2, upd=f"{m_date} 16:40 HKT"),
            )
            res1 = save_prediction_snapshot(an_early, recent_results=[], snapshots_dir=snap_dir, now_hkt=r1_post_dt - timedelta(hours=2))
            self.assertTrue(res1["saved"])
            snap1 = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
            r1_s1 = snap1["races"][0]
            self.assertEqual(r1_s1["early_odds"]["win_odds"]["1"], 3.2)
            self.assertEqual(r1_s1["last_pre_race_odds"]["win_odds"]["1"], 3.2)
            self.assertEqual(len(r1_s1["odds_snapshots"]), 1)

            # 2. Pre-race odds move at T-20m (horse #1 drops to 2.5) -> early_odds stays 3.2!
            an_mid = enrich_meeting_with_live_odds(
                analyze_full_meeting(rc, rr),
                _make_odds_payload(2.5, upd=f"{m_date} 18:20 HKT"),
            )
            res2 = save_prediction_snapshot(an_mid, recent_results=[], snapshots_dir=snap_dir, now_hkt=r1_post_dt - timedelta(minutes=20))
            self.assertTrue(res2["saved"])
            snap2 = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
            r1_s2 = snap2["races"][0]
            self.assertEqual(r1_s2["early_odds"]["win_odds"]["1"], 3.2)
            self.assertEqual(r1_s2["last_pre_race_odds"]["win_odds"]["1"], 2.5)
            self.assertEqual(len(r1_s2["odds_snapshots"]), 2)

            # 3. Late gate loading at post_time + 3m while HKJC pool is STILL START_SELL (horse #1 @ 2.1)
            # Must NOT dead-lock on scheduled post_time!
            an_late = enrich_meeting_with_live_odds(
                analyze_full_meeting(rc, rr),
                _make_odds_payload(2.1, sell_status="START_SELL", pool_status="START_SELL", upd=f"{m_date} 18:43 HKT"),
            )
            res3 = save_prediction_snapshot(an_late, recent_results=[], snapshots_dir=snap_dir, now_hkt=r1_post_dt + timedelta(minutes=3))
            self.assertTrue(res3["saved"])
            snap3 = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
            r1_s3 = snap3["races"][0]
            self.assertFalse(r1_s3["locked"])
            self.assertEqual(r1_s3["lock_reason"], "late_gate_open_pool")
            self.assertEqual(r1_s3["early_odds"]["win_odds"]["1"], 3.2)
            self.assertEqual(r1_s3["last_pre_race_odds"]["win_odds"]["1"], 2.1)
            self.assertEqual(len(r1_s3["odds_snapshots"]), 3)
            self.assertLess(r1_s3["last_pre_race_odds"]["minutes_to_post"], 0.0)

            # 4. No-odds run before pool closes must NEVER downgrade live odds or early/last history
            an_no_odds = analyze_full_meeting(rc, rr)
            res_nod = save_prediction_snapshot(an_no_odds, recent_results=[], snapshots_dir=snap_dir, now_hkt=r1_post_dt - timedelta(minutes=5))
            self.assertFalse(res_nod["saved"])
            snap_nod = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
            self.assertEqual(snap_nod["races"][0]["early_odds"]["win_odds"]["1"], 3.2)
            self.assertEqual(snap_nod["races"][0]["last_pre_race_odds"]["win_odds"]["1"], 2.1)

            # 5. Pool closes (STOP_SELL) at post_time + 4m -> IMMEDIATELY locks & preserves 2.1 last_pre_race_odds!
            an_closed = enrich_meeting_with_live_odds(
                analyze_full_meeting(rc, rr),
                _make_odds_payload(1.5, sell_status="STOP_SELL", pool_status="CLOSED", upd=f"{m_date} 18:44 HKT"),
            )
            res4 = save_prediction_snapshot(an_closed, recent_results=[], snapshots_dir=snap_dir, now_hkt=r1_post_dt + timedelta(minutes=4))
            self.assertTrue(res4["saved"])
            snap4 = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
            r1_s4 = snap4["races"][0]
            self.assertTrue(r1_s4["locked"])
            self.assertEqual(r1_s4["lock_reason"], "pool_closed")
            self.assertEqual(r1_s4["early_odds"]["win_odds"]["1"], 3.2)
            self.assertEqual(r1_s4["last_pre_race_odds"]["win_odds"]["1"], 2.1)
            self.assertEqual(len(r1_s4["odds_snapshots"]), 3)

            # 6. Direct check: official_result overrides SELLING; grace exceeded (> +5m) locks stale SELLING
            lk_res, reason_res = evaluate_race_lock_state(
                1, m_date, r1_post_str, r1_post_dt - timedelta(minutes=1), settled_rnos={1},
                new_r={"sell_status": "SELLING", "pool_status": "SELLINGSTARTED", "live_odds_available": True},
            )
            self.assertTrue(lk_res)
            self.assertEqual(reason_res, "official_result")

            lk_grace, reason_grace = evaluate_race_lock_state(
                1, m_date, r1_post_str, r1_post_dt + timedelta(minutes=6), settled_rnos=set(),
                new_r={"sell_status": "SELLING", "pool_status": "SELLINGSTARTED", "live_odds_available": True},
            )
            self.assertTrue(lk_grace)
            self.assertEqual(reason_grace, "post_time_grace_exceeded")

    def test_pre_race_odds_poll_and_workflow_concurrency_guards(self) -> None:
        import tempfile
        from datetime import datetime
        from unittest.mock import patch
        from build_static_site import run_pre_race_odds_poll
        from post_race_review import HKT

        rc = _build_synthetic_racecard_fixture()
        rr = _build_synthetic_recent_results_fixture()
        m_date = rc["meeting"]["date"]
        r1_post_str = rc["races"][0]["post_time"]  # "18:40"
        r1_h, r1_m = (int(x) for x in r1_post_str.split(":"))
        t_cycle1 = datetime.strptime(m_date, "%Y-%m-%d").replace(hour=r1_h, minute=r1_m, tzinfo=HKT)
        t_cycle2 = t_cycle1.replace(minute=r1_m + 2)

        class _FakeOddsClient:
            def __init__(self) -> None:
                self.calls = 0

            def fetch_meeting_odds(self, date_str: str, venue_code: str, race_numbers: list[int]) -> dict[str, object]:
                self.calls += 1
                is_closed = self.calls >= 2
                by_race = {}
                for r in rc["races"]:
                    rno = int(r["race_no"])
                    win_map = {int(h["horse_no"]): round(2.5 + i * 1.5, 1) for i, h in enumerate(r["runners"])}
                    pla_map = {k: round(1.0 + (v - 1.0) * 0.3, 1) for k, v in win_map.items()}
                    by_race[rno] = {
                        "race_no": rno,
                        "available": not is_closed,
                        "sell_status": "STOP_SELL" if is_closed else "SELLING",
                        "pool_status": "CLOSED" if is_closed else "SELLINGSTARTED",
                        "updated_at": f"{m_date} 18:4{self.calls} HKT",
                        "win_odds": {} if is_closed else win_map,
                        "place_odds": {} if is_closed else pla_map,
                        "hot_favs": [1],
                        "odds_drops": {},
                        "scratched_nos": [],
                    }
                return {
                    "ok": True,
                    "date": date_str,
                    "venue_code": venue_code,
                    "open_races": 0 if is_closed else len(by_race),
                    "total_races_queried": len(race_numbers),
                    "by_race": by_race,
                    "fetched_at": f"{m_date} 18:4{self.calls} HKT",
                }

        times = iter([t_cycle1, t_cycle2, t_cycle2])
        fake_cli = _FakeOddsClient()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            out_dir = root / "dist"
            snap_dir = root / "snapshots"
            with (
                patch("build_static_site.load_racecard", return_value=rc),
                patch("build_static_site.load_recent_results", return_value=rr),
                patch("build_static_site.load_weather_track_cache", return_value=None),
                patch("build_static_site.fetch_meeting_weather_and_track", side_effect=RuntimeError("offline test")),
                patch("build_static_site.save_weather_track_cache", return_value=None),
                patch("build_static_site.load_live_odds_cache", return_value=None),
                patch("build_static_site.save_live_odds_cache", return_value=None),
                patch("build_static_site.build_and_save_post_race_review", return_value={"cumulative": {}}),
            ):
                poll_res = run_pre_race_odds_poll(
                    output_dir=out_dir,
                    poll_cycles=4,
                    poll_interval_sec=1,
                    pre_window_minutes=35,
                    post_grace_minutes=5,
                    snapshots_only=True,
                    snapshots_dir=snap_dir,
                    odds_client=fake_cli,
                    going_fetcher=lambda *a, **kw: {},
                    sleep_fn=lambda _: None,
                    now_fn=lambda: next(times),
                )
            # Cycle 1 captures live odds; Cycle 2 sees STOP_SELL -> locks all in-window races -> stops early!
            self.assertEqual(poll_res["cycles_run"], 2)
            self.assertEqual(poll_res["stop_reason"], "all_in_window_races_locked")

        # Verify workflow concurrency, race-day auto-probing, short-interval polling & strict commit paths
        wf_dir = BASE_DIR.parent / ".github" / "workflows"
        fd_path = wf_dir / "football_daily.yml"
        if fd_path.exists():
            fd_txt = fd_path.read_text(encoding="utf-8")
            self.assertIn("concurrency:", fd_txt)
            self.assertIn("cancel-in-progress: false", fd_txt)

        if (wf_dir / "racing_review.yml").exists() and (wf_dir / "racing_archive.yml").exists():
            for wf_name in ("racing_review.yml", "racing_archive.yml", "football_daily.yml"):
                txt = (wf_dir / wf_name).read_text(encoding="utf-8")
                self.assertIn('group: "racing-data-sync"', txt, f"{wf_name} missing shared concurrency group")
                self.assertIn("cancel-in-progress: false", txt, f"{wf_name} must not cancel in-progress syncs")
                self.assertNotIn("git add racing_analyzer/data/archives", txt, f"{wf_name} should only commit snapshots/review/notified")

            rr_wf = (wf_dir / "racing_review.yml").read_text(encoding="utf-8")
            self.assertIn("--probe-race-day", rr_wf)
            self.assertIn("--pre-race-poll", rr_wf)
            self.assertIn("--pre-window-min 35", rr_wf)
            self.assertIn("--post-grace-min 5", rr_wf)
            self.assertIn("prediction_snapshots", rr_wf)
            self.assertIn("post_race_review.json", rr_wf)
            self.assertIn("last_review_notified.json", rr_wf)

            ra_wf = (wf_dir / "racing_archive.yml").read_text(encoding="utf-8")
            self.assertIn("--probe-race-day", ra_wf)

    def test_live_going_sync_placeholder_upgrade_and_locked_race_preservation(self) -> None:
        import copy
        import json
        import tempfile
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from build_static_site import export_racing_site, run_pre_race_odds_poll
        from data_fetcher import HKT, _parse_going, probe_today_race_day
        from post_race_review import load_all_prediction_snapshots
        from weather_track import compile_weather_track_summary, normalize_going_label

        # 1. Normalization of shorthand, full Chinese, English, and placeholder going labels
        self.assertEqual(normalize_going_label("好至快"), "好至快地")
        self.assertEqual(normalize_going_label("好至黏"), "好至黏地")
        self.assertEqual(normalize_going_label("黏至軟"), "黏至軟地")
        self.assertEqual(normalize_going_label("Good to Yielding"), "好至黏地")
        self.assertEqual(normalize_going_label("Soft"), "軟地")
        self.assertEqual(normalize_going_label("好地（待掛牌）"), "")
        self.assertEqual(_parse_going('草地, "B+2" 賽道, 1400米, 好至快 獎金'), "好至快地")
        self.assertEqual(_parse_going("好地（待掛牌）"), "")

        rc_base = _build_synthetic_racecard_fixture()
        rc_base["ok"] = True
        rr = _build_synthetic_recent_results_fixture()
        m_date = rc_base["meeting"]["date"]  # 2026-12-30
        m_venue = rc_base["meeting"]["venue_code"]  # HV
        # Start with un-posted going ("") on every race to simulate morning '好地（待掛牌）'
        for r in rc_base["races"]:
            r["going"] = ""

        r1_h, r1_m = (int(x) for x in rc_base["races"][0]["post_time"].split(":"))
        r1_post_dt = datetime.strptime(m_date, "%Y-%m-%d").replace(hour=r1_h, minute=r1_m, tzinfo=HKT)

        # Stale morning weather_track cache stuck on '好地（待掛牌）' for the SAME meeting_date
        stale_wt_cache = compile_weather_track_summary(
            venue_code=m_venue,
            meeting_date=m_date,
            dominant_track="A",
            racecard_turf_going="",
        )
        self.assertEqual(stale_wt_cache["track"]["turf_going"], "好地（待掛牌）")
        wt_store = {"current": copy.deepcopy(stale_wt_cache)}

        def _make_odds_client(r1_closed: bool = False) -> Any:
            class _Cli:
                def fetch_meeting_odds(self, date_str: str, venue_code: str, race_numbers: list[int]) -> dict[str, object]:
                    by_race = {}
                    for r in rc_base["races"]:
                        rno = int(r["race_no"])
                        closed = r1_closed and rno == 1
                        win_map = {int(h["horse_no"]): round(2.6 + i * 1.4, 1) for i, h in enumerate(r["runners"])}
                        pla_map = {k: round(1.0 + (v - 1.0) * 0.3, 1) for k, v in win_map.items()}
                        by_race[rno] = {
                            "race_no": rno,
                            "available": not closed,
                            "sell_status": "STOP_SELL" if closed else "START_SELL",
                            "pool_status": "CLOSED" if closed else "START_SELL",
                            "updated_at": f"{m_date} 18:45 HKT",
                            "win_odds": {} if closed else win_map,
                            "place_odds": {} if closed else pla_map,
                            "hot_favs": [1],
                            "odds_drops": {},
                            "scratched_nos": [],
                        }
                    return {
                        "ok": True,
                        "date": date_str,
                        "venue_code": venue_code,
                        "open_races": sum(1 for v in by_race.values() if v["available"]),
                        "total_races_queried": len(race_numbers),
                        "by_race": by_race,
                        "fetched_at": f"{m_date} 18:45 HKT",
                    }
            return _Cli()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            out_dir = root / "dist"
            snap_dir = root / "snapshots"
            rc_path = root / "racecard.json"

            # Step A: probe_today_race_day syncs racecard.json with initial placeholder -> '黏地' from going_fetcher
            with patch("data_fetcher.fetch_upcoming_meeting", return_value=copy.deepcopy(rc_base)):
                probe_res = probe_today_race_day(
                    target_date=m_date,
                    now_hkt=r1_post_dt - timedelta(minutes=25),
                    sync_racecard=True,
                    racecard_path=rc_path,
                    snapshots_dir=snap_dir,
                    going_fetcher=lambda *a, **kw: {"ok": True, "turf_going": "好地", "source": "馬會排位表掛牌"},
                )
            self.assertTrue(probe_res["is_race_day"])
            self.assertTrue(probe_res["racecard_synced"])
            self.assertEqual(probe_res["turf_going"], "好地")
            rc_disk = json.loads(rc_path.read_text(encoding="utf-8"))
            self.assertTrue(all(r["going"] == "好地" for r in rc_disk["races"]))

            # Reset racecard on disk to empty going ("待掛牌") to prove --pre-race-poll upgrades it end-to-end
            rc_placeholder = copy.deepcopy(rc_base)
            rc_path.write_text(json.dumps(rc_placeholder, ensure_ascii=False), encoding="utf-8")

            def _load_rc_from_disk() -> dict[str, Any]:
                return json.loads(rc_path.read_text(encoding="utf-8"))

            def _save_wt(payload: dict[str, Any]) -> None:
                wt_store["current"] = copy.deepcopy(payload)

            with (
                patch("build_static_site.load_racecard", side_effect=_load_rc_from_disk),
                patch("build_static_site.load_recent_results", return_value=rr),
                patch("build_static_site.load_weather_track_cache", side_effect=lambda: copy.deepcopy(wt_store["current"])),
                patch("build_static_site.save_weather_track_cache", side_effect=_save_wt),
                patch("build_static_site.load_live_odds_cache", return_value=None),
                patch("build_static_site.save_live_odds_cache", return_value=None),
                patch("build_static_site.build_and_save_post_race_review", return_value={"cumulative": {}}),
            ):
                # Step B: Initial capture at T-30m with stale '好地（待掛牌）' (no live going yet)
                export_racing_site(
                    output_dir=out_dir,
                    odds_only=True,
                    snapshots_only=True,
                    now_hkt=r1_post_dt - timedelta(minutes=30),
                    odds_client=_make_odds_client(r1_closed=False),
                    snapshots_dir=snap_dir,
                    going_fetcher=lambda *a, **kw: {},
                    racecard_path=rc_path,
                )
                snap_init = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
                self.assertEqual(snap_init["races"][0]["going"], "好地（待掛牌）")

                # Step C: --pre-race-poll at T-15m picks up official '好地' (overriding cached '好地（待掛牌）'!)
                run_pre_race_odds_poll(
                    output_dir=out_dir,
                    poll_cycles=1,
                    poll_interval_sec=0,
                    snapshots_only=True,
                    snapshots_dir=snap_dir,
                    odds_client=_make_odds_client(r1_closed=False),
                    going_fetcher=lambda *a, **kw: {"ok": True, "turf_going": "好地", "source": "馬會排位表掛牌"},
                    racecard_path=rc_path,
                    sleep_fn=lambda _: None,
                    now_fn=lambda: r1_post_dt - timedelta(minutes=15),
                )
                snap_good = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
                self.assertEqual(snap_good["races"][0]["going"], "好地")
                self.assertEqual(snap_good["races"][1]["going"], "好地")
                self.assertEqual(snap_good["weather_track_summary"]["turf_going"], "好地")
                site_good = json.loads((out_dir / "data" / "racing_snapshot.json").read_text(encoding="utf-8"))
                self.assertEqual(site_good["races"][0]["going"], "好地")

                # Step D: Mid-meeting rain! R1 pool closes (STOP_SELL -> locked at '好地'),
                # while HKJC updates going to '黏地' -> then '軟地' for unlocked R2 & R3!
                run_pre_race_odds_poll(
                    output_dir=out_dir,
                    poll_cycles=1,
                    poll_interval_sec=0,
                    snapshots_only=True,
                    snapshots_dir=snap_dir,
                    odds_client=_make_odds_client(r1_closed=True),
                    going_fetcher=lambda *a, **kw: {"ok": True, "turf_going": "黏地", "source": "馬會排位表掛牌"},
                    racecard_path=rc_path,
                    sleep_fn=lambda _: None,
                    now_fn=lambda: r1_post_dt + timedelta(minutes=2),
                )
                # Immediately after R1 locks on this cycle, racecard.json & snapshot must already keep R1='好地' and R2/R3='黏地'!
                rc_mid = json.loads(rc_path.read_text(encoding="utf-8"))
                self.assertEqual(rc_mid["races"][0]["going"], "好地")
                self.assertEqual(rc_mid["races"][1]["going"], "黏地")
                # Lock R1 is now persisted; next poll brings '軟地'
                run_pre_race_odds_poll(
                    output_dir=out_dir,
                    poll_cycles=1,
                    poll_interval_sec=0,
                    snapshots_only=True,
                    snapshots_dir=snap_dir,
                    odds_client=_make_odds_client(r1_closed=True),
                    going_fetcher=lambda *a, **kw: {"ok": True, "turf_going": "軟地", "source": "馬會排位表掛牌"},
                    racecard_path=rc_path,
                    sleep_fn=lambda _: None,
                    now_fn=lambda: r1_post_dt + timedelta(minutes=12),
                )

                # Verify prediction_snapshots: R1 locked & preserved at '好地'; R2/R3 updated to '軟地' with history!
                snap_rain = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
                self.assertTrue(snap_rain["races"][0]["locked"])
                self.assertEqual(snap_rain["races"][0]["going"], "好地")
                self.assertFalse(snap_rain["races"][1]["locked"])
                self.assertEqual(snap_rain["races"][1]["going"], "軟地")
                self.assertEqual(snap_rain["races"][2]["going"], "軟地")
                r2_hist_labels = [x["going"] for x in snap_rain["races"][1]["going_history"]]
                self.assertEqual(r2_hist_labels, ["好地（待掛牌）", "好地", "黏地", "軟地"])

                # Verify racecard.json on disk: R1 preserved at '好地', R2/R3 updated to '軟地'
                rc_after = json.loads(rc_path.read_text(encoding="utf-8"))
                self.assertEqual(rc_after["races"][0]["going"], "好地")
                self.assertEqual(rc_after["races"][1]["going"], "軟地")
                self.assertEqual(rc_after["races"][2]["going"], "軟地")

                # Verify racing_snapshot.json: R1 preserved at '好地', R2/R3 show '軟地' & wetness_level=2
                site_rain = json.loads((out_dir / "data" / "racing_snapshot.json").read_text(encoding="utf-8"))
                self.assertEqual(site_rain["races"][0]["going"], "好地")
                self.assertEqual(site_rain["races"][0]["track_profile"]["going_label"], "好地")
                self.assertEqual(site_rain["races"][1]["going"], "軟地")
                self.assertEqual(site_rain["races"][1]["track_profile"]["wetness_level"], 2)
                self.assertTrue(site_rain["races"][1]["track_profile"]["is_affected_going"])

                # Step E: Empty/failed going fetch must NOT downgrade '軟地' back to '好地（待掛牌）'
                run_pre_race_odds_poll(
                    output_dir=out_dir,
                    poll_cycles=1,
                    poll_interval_sec=0,
                    snapshots_only=True,
                    snapshots_dir=snap_dir,
                    odds_client=_make_odds_client(r1_closed=True),
                    going_fetcher=lambda *a, **kw: {},
                    racecard_path=rc_path,
                    sleep_fn=lambda _: None,
                    now_fn=lambda: r1_post_dt + timedelta(minutes=15),
                )
                snap_final = load_all_prediction_snapshots(snap_dir, archives_dir=None)[0]
                self.assertEqual(snap_final["races"][0]["going"], "好地")
                self.assertEqual(snap_final["races"][1]["going"], "軟地")

    def test_cross_date_result_contamination_and_999_sentinel_odds_guards(self) -> None:
        from unittest.mock import patch
        import data_fetcher as df_mod
        from data_fetcher import _extract_results_page_date_and_race, _parse_results_page
        from hkjc_racing_odds import _safe_odd, parse_race_pm_pools
        from post_race_review import evaluate_post_race_review

        # 1. _extract_results_page_date_and_race & _parse_results_page reject HKJC silent fallback page
        class _FakeEl:
            def __init__(self, text: str) -> None:
                self._text = text

            def get_text(self, *_args: object, **_kwargs: object) -> str:
                return self._text

        class _FakeResultsSoup:
            def __init__(self, date_hdr: str, race_tab: str) -> None:
                self._date_el = _FakeEl(date_hdr)
                self._tab_el = _FakeEl(race_tab)

            def select(self, sel: str) -> list[_FakeEl]:
                return [self._date_el] if "raceMeeting" in sel or "f_fs13" in sel else []

            def select_one(self, sel: str) -> _FakeEl | None:
                return self._tab_el if "race_tab" in sel else None

            def get_text(self, *_args: object, **_kwargs: object) -> str:
                return f"{self._date_el._text} {self._tab_el._text}"

            def find_all(self, *_args: object, **_kwargs: object) -> list[object]:
                return []

        fake_fallback_soup = _FakeResultsSoup(
            "賽事日期: 29/12/2026 跑馬地",
            "第 1 場 (298) 第五班 - 1650米 - (40-0) 好地",
        )
        p_date, p_rno = _extract_results_page_date_and_race(fake_fallback_soup)
        self.assertEqual(p_date, "2026-12-29")
        self.assertEqual(p_rno, 1)
        with patch.object(df_mod, "_make_soup", return_value=fake_fallback_soup):
            # Requesting 2027-01-01 when HKJC returned 2026-12-29 -> MUST return empty!
            self.assertEqual(_parse_results_page("<html></html>", "2027-01-01", 1), [])
            # Requesting Race 3 when page shows Race 1 -> MUST return empty!
            self.assertEqual(_parse_results_page("<html></html>", "2026-12-29", 3), [])

        if df_mod.BeautifulSoup is not None and df_mod.requests is not None:
            fallback_html = """
            <html><body>
              <div class="raceMeeting_select">賽事日期: 29/12/2026 跑馬地</div>
              <div class="race_tab">第 1 場 (298) 第五班 - 1650米 - (40-0) 好地</div>
              <table>
                <tr><th>名次</th><th>馬號</th><th>馬名</th><th>騎師</th><th>練馬師</th><th>實際負磅</th><th>排位體重</th><th>檔位</th><th>頭馬距離</th><th>沿途走位</th><th>完成時間</th><th>獨贏賠率</th></tr>
                <tr><td>1</td><td>8</td><td>銳一 (J037)</td><td>布文</td><td>方嘉柏</td><td>126</td><td>1100</td><td>3</td><td>-</td><td>4 4 3 1</td><td>1.40.10</td><td>2.7</td></tr>
                <tr><td>2</td><td>1</td><td>安定神駒 (L059)</td><td>潘頓</td><td>蔡約翰</td><td>128</td><td>1120</td><td>1</td><td>1</td><td>2 2 2 2</td><td>1.40.25</td><td>19</td></tr>
                <tr><td>3</td><td>2</td><td>無極勇將 (J169)</td><td>田泰安</td><td>告東尼</td><td>125</td><td>1090</td><td>4</td><td>2</td><td>3 3 4 3</td><td>1.40.40</td><td>10</td></tr>
                <tr><td>4</td><td>3</td><td>第四馬 (K111)</td><td>艾兆禮</td><td>呂健威</td><td>124</td><td>1080</td><td>5</td><td>3</td><td>5 5 5 4</td><td>1.40.60</td><td>8.5</td></tr>
              </table>
            </body></html>
            """
            self.assertEqual(_parse_results_page(fallback_html, "2027-01-01", 1), [])
            self.assertEqual(_parse_results_page(fallback_html, "2026-12-29", 3), [])
            valid_recs = _parse_results_page(fallback_html, "2026-12-29", 1)
            self.assertEqual(len(valid_recs), 4)
            self.assertEqual(valid_recs[0]["horse_name"], "銳一")

        # 2. HKJC 999 unopened-pool sentinel odds are rejected & not misclassified as scratched
        self.assertIsNone(_safe_odd("999"))
        self.assertIsNone(_safe_odd(999.0))
        self.assertEqual(_safe_odd("24.5"), 24.5)
        unopened_resp = {
            "data": {
                "raceMeetings": [
                    {
                        "pmPools": [
                            {
                                "id": "MTG_20270101_0003WIN3",
                                "status": "START_SELL",
                                "sellStatus": "START_SELL",
                                "oddsType": "WIN",
                                "oddsNodes": [
                                    {"combString": "01", "oddsValue": "1.6"},
                                    {"combString": "02", "oddsValue": "999"},
                                    {"combString": "03", "oddsValue": "999"},
                                    {"combString": "04", "oddsValue": "999"},
                                    {"combString": "05", "oddsValue": "999"},
                                    {"combString": "06", "oddsValue": "999"},
                                ],
                            }
                        ]
                    }
                ]
            }
        }
        parsed_unopened = parse_race_pm_pools(unopened_resp, race_no=3)
        self.assertFalse(parsed_unopened["available"])
        self.assertEqual(parsed_unopened["win_odds"], {})
        self.assertEqual(parsed_unopened["scratched_nos"], [])
        self.assertEqual(parsed_unopened["sentinel_999_nos"], [2, 3, 4, 5, 6])

        # 3. evaluate_post_race_review self-heals polluted results (duplicate 1. 銳一) & 999.0 EV explosions!
        poisoned_snap = {
            "meeting": {"date": "2027-01-01", "weekday": "星期五", "venue": "沙田", "venue_code": "ST", "total_races": 1},
            "locked": True,
            "live_odds_available": True,
            "races": [
                {
                    "race_no": 3,
                    "race_name": "洋紫荊短途錦標",
                    "post_time": "13:30",
                    "surface": "草地",
                    "going": "好地",
                    "distance": 1000,
                    "field_size": 5,
                    "place_spots": 2,
                    "tier": "C",
                    "live_odds_available": True,
                    "banker": {
                        "horse_no": 1,
                        "horse_name": "包裝戰仕",
                        "brand_no": "K001",
                        "win_prob": 0.40,
                        "place_prob": 0.72,
                        "blended_win_prob": 0.18,
                        "fair_win_odds": 2.5,
                        "live_win_odds": 999.0,
                        "ev": 178.2783,
                    },
                    "legs": [
                        {"horse_no": 2, "horse_name": "千帆駒", "brand_no": "L153"},
                        {"horse_no": 3, "horse_name": "櫻花酒杯", "brand_no": "L230"},
                        {"horse_no": 4, "horse_name": "一起美麗", "brand_no": "K600"},
                    ],
                    "top3": [
                        {"horse_no": 1, "horse_name": "包裝戰仕", "brand_no": "K001"},
                        {"horse_no": 2, "horse_name": "千帆駒", "brand_no": "L153"},
                        {"horse_no": 3, "horse_name": "櫻花酒杯", "brand_no": "L230"},
                    ],
                    "runners": [
                        {"horse_no": 1, "horse_name": "包裝戰仕", "brand_no": "K001", "win_prob": 0.40, "place_prob": 0.72, "live_win_odds": 999.0, "ev": 178.2783},
                        {"horse_no": 2, "horse_name": "千帆駒", "brand_no": "L153", "win_prob": 0.20, "place_prob": 0.50, "live_win_odds": 999.0, "ev": 43.76},
                        {"horse_no": 3, "horse_name": "櫻花酒杯", "brand_no": "L230", "win_prob": 0.15, "place_prob": 0.40, "live_win_odds": 999.0, "ev": 31.25},
                        {"horse_no": 4, "horse_name": "一起美麗", "brand_no": "K600", "win_prob": 0.15, "place_prob": 0.35, "live_win_odds": 999.0, "ev": 28.94},
                        {"horse_no": 5, "horse_name": "超輕鬆", "brand_no": "L148", "win_prob": 0.10, "place_prob": 0.25, "live_win_odds": 999.0, "ev": 20.0},
                    ],
                }
            ],
        }
        polluted_results = [
            # Foreign-race contaminants from 2026-12-29 HV R1 stamped with 2027-01-01
            {"date": "2027-01-01", "race_no": 3, "place": 1, "horse_name": "銳一", "brand_no": "J037", "win_odds": 2.7, "field_size": 12},
            {"date": "2027-01-01", "race_no": 3, "place": 2, "horse_name": "安定神駒", "brand_no": "L059", "win_odds": 19.0, "field_size": 12},
            {"date": "2027-01-01", "race_no": 3, "place": 3, "horse_name": "無極勇將", "brand_no": "J169", "win_odds": 10.0, "field_size": 12},
            # Real 2027-01-01 ST R3 results
            {"date": "2027-01-01", "race_no": 3, "place": 1, "horse_name": "櫻花酒杯", "brand_no": "L230", "win_odds": 11.0, "field_size": 5},
            {"date": "2027-01-01", "race_no": 3, "place": 2, "horse_name": "千帆駒", "brand_no": "L153", "win_odds": 5.9, "field_size": 5},
            {"date": "2027-01-01", "race_no": 3, "place": 3, "horse_name": "超輕鬆", "brand_no": "L148", "win_odds": 15.0, "field_size": 5},
            {"date": "2027-01-01", "race_no": 3, "place": 4, "horse_name": "包裝戰仕", "brand_no": "K001", "win_odds": 1.8, "field_size": 5},
            {"date": "2027-01-01", "race_no": 3, "place": 5, "horse_name": "一起美麗", "brand_no": "K600", "win_odds": 20.0, "field_size": 5},
        ]
        rev = evaluate_post_race_review(snapshots=[poisoned_snap], recent_results=polluted_results)
        r3 = rev["daily_reviews"][0]["races"][0]
        # Top 3 must be ONLY real ST R3 finishers (1, 2, 3), NEVER '銳一'!
        self.assertEqual([x["place"] for x in r3["actual_top3"]], [1, 2, 3])
        self.assertEqual([x["horse_name"] for x in r3["actual_top3"]], ["櫻花酒杯", "千帆駒", "超輕鬆"])
        # Poisoned 999.0 odds must be rejected -> falls back to official SP, EV is reasonable (not +17827%!)
        self.assertEqual(r3["odds_source"], "official_sp_fallback")
        self.assertIsNone(r3["banker"]["pre_race_odds"])
        self.assertLess(abs(r3["banker"]["ev"]), 2.0)
        # Positive-EV value picks are recovered (instead of dropped by 999.0 > max_odds=25.0)!
        self.assertGreaterEqual(rev["daily_reviews"][0]["summary"]["value_bets"], 1)

    def test_non_race_day_stale_racecard_skips_briefing_archive_and_gate(self) -> None:
        """
        Regression test for 3-layer stale-racecard protection on non-race days (e.g. 2027-01-02):
        1. telegram_notifier.build_racing_telegram_messages() blocks stale racecard (date < today_hkt) & empty races.
        2. build_static_site.export_racing_site(refresh=True) skips stale 2026-12-16 racecard when refresh returns 0 races
           and never triggers archives/2026-12-16/ writes or stale live-odds/weather fetches.
        3. .github/workflows/football_daily.yml includes racing_gate before racing Telegram briefing without blocking football.
        """
        import io
        import json
        import tempfile
        from contextlib import redirect_stdout
        from datetime import datetime
        from unittest.mock import patch
        import build_static_site as bss
        from data_fetcher import HKT
        import telegram_notifier as tn

        non_race_day_now = datetime(2027, 1, 2, 11, 4, tzinfo=HKT)
        stale_racecard = {
            "ok": True,
            "meeting": {
                "date": "2026-12-16",
                "weekday": "星期三",
                "venue": "跑馬地",
                "venue_code": "HV",
                "total_races": 1,
                "updated_at": "2026-12-14 09:25 HKT",
            },
            "races": [
                {
                    "race_no": 1,
                    "race_name": "舊賽日測試",
                    "post_time": "19:15",
                    "venue": "跑馬地",
                    "venue_code": "HV",
                    "surface": "草地",
                    "track": "C",
                    "going": None,
                    "distance": 1200,
                    "race_class": "第四班",
                    "rating_band": "60-40",
                    "runners": [
                        {"horse_no": 1, "horse_name": "舊馬甲", "brand_no": "K001", "draw": 1, "jockey": "潘頓", "trainer": "蔡約翰", "weight": 128, "rating": 55, "recent_form": "1/2/3"},
                        {"horse_no": 2, "horse_name": "舊馬乙", "brand_no": "K002", "draw": 2, "jockey": "布文", "trainer": "大衛希斯", "weight": 125, "rating": 52, "recent_form": "2/3/4"},
                        {"horse_no": 3, "horse_name": "舊馬丙", "brand_no": "K003", "draw": 3, "jockey": "田泰安", "trainer": "沈集成", "weight": 122, "rating": 50, "recent_form": "3/4/5"},
                        {"horse_no": 4, "horse_name": "舊馬丁", "brand_no": "K004", "draw": 4, "jockey": "何澤堯", "trainer": "呂健威", "weight": 120, "rating": 48, "recent_form": "4/5/6"},
                    ],
                }
            ],
        }
        empty_racecard = {
            "ok": False,
            "meeting": {"date": "", "total_races": 0},
            "races": [],
        }

        # Layer 1: Telegram notifier blocks stale racecard (2026-12-16 < 2027-01-02) and empty racecard
        buf_stale = io.StringIO()
        with redirect_stdout(buf_stale):
            msgs_stale = tn.build_racing_telegram_messages(
                now_hkt=non_race_day_now,
                racecard_override=stale_racecard,
            )
        self.assertEqual(msgs_stale, [])
        self.assertIn("2026-12-16", buf_stale.getvalue())
        self.assertIn("過期", buf_stale.getvalue())

        buf_empty = io.StringIO()
        with redirect_stdout(buf_empty):
            msgs_empty = tn.build_racing_telegram_messages(
                now_hkt=non_race_day_now,
                racecard_override=empty_racecard,
            )
        self.assertEqual(msgs_empty, [])
        self.assertIn("0 場", buf_empty.getvalue())

        # Valid racecard for today (>= 2027-01-02) is NOT blocked
        valid_today_rc = json.loads(json.dumps(stale_racecard))
        valid_today_rc["meeting"]["date"] = "2027-01-02"
        valid_today_rc["races"][0]["going"] = "好地"
        with patch.object(tn, "load_recent_results", return_value=[]), \
             patch.object(tn, "load_weather_track_cache", return_value=None), \
             patch.object(tn, "load_live_odds_cache", return_value=None), \
             patch.object(tn, "load_post_race_review", return_value={"ok": True, "daily_reviews": []}):
            msgs_valid = tn.build_racing_telegram_messages(
                now_hkt=non_race_day_now,
                racecard_override=valid_today_rc,
            )
        self.assertGreaterEqual(len(msgs_valid), 1)
        self.assertIn("2027-01-02", msgs_valid[0])

        # Layer 3: build_static_site(refresh=True) with 0 refreshed races + stale 2026-12-16 racecard on disk
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            out_dir = tmp_path / "dist_racing"
            snaps_dir = tmp_path / "snapshots"
            archive_called = {"count": 0}
            weather_called = {"count": 0}
            odds_called = {"count": 0}

            def _fake_refresh(max_meetings: int = 16) -> dict:
                return {"ok": True, "races_count": 0, "runners_count": 0, "history_starts": 100}

            def _spy_archive(*args, **kwargs):
                archive_called["count"] += 1
                return {"pre_race_result": {"reason": "should_not_run"}}

            def _spy_weather(*args, **kwargs):
                weather_called["count"] += 1
                return {}

            def _spy_odds(*args, **kwargs):
                odds_called["count"] += 1
                return {}

            with patch.object(bss, "refresh_racing_data", side_effect=_fake_refresh), \
                 patch.object(bss, "load_racecard", return_value=stale_racecard), \
                 patch.object(bss, "load_recent_results", return_value=[]), \
                 patch.object(bss, "sync_race_day_archive", side_effect=_spy_archive), \
                 patch.object(bss, "fetch_meeting_weather_and_track", side_effect=_spy_weather), \
                 patch.object(bss, "_fetch_live_odds_no_downgrade", side_effect=_spy_odds), \
                 patch.object(bss, "build_and_save_post_race_review", return_value={"ok": True, "cumulative": {}, "daily_reviews": []}):
                analyzed = bss.export_racing_site(
                    output_dir=out_dir,
                    refresh=True,
                    snapshots_dir=snaps_dir,
                    now_hkt=non_race_day_now,
                )

            self.assertTrue(analyzed.get("stale_racecard_skipped"))
            self.assertEqual(analyzed.get("skipped_stale_date"), "2026-12-16")
            self.assertEqual(analyzed.get("races"), [])
            self.assertEqual(analyzed.get("meeting", {}).get("date"), "")
            self.assertEqual(archive_called["count"], 0)
            self.assertEqual(weather_called["count"], 0)
            self.assertEqual(odds_called["count"], 0)
            self.assertFalse(snaps_dir.exists())
            snap_json = json.loads((out_dir / "data" / "racing_snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(snap_json.get("races"), [])
            self.assertTrue(snap_json.get("stale_racecard_skipped"))

        # Layer 2: workflow gate presence in .github/workflows/football_daily.yml
        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "football_daily.yml"
        if wf_path.exists():
            wf_txt = wf_path.read_text(encoding="utf-8")
            self.assertIn("id: racing_gate", wf_txt)
            self.assertIn("--probe-race-day", wf_txt)
            self.assertIn("allow_briefing", wf_txt)
            self.assertIn("Send Football Telegram Briefing", wf_txt)

        # Layer 4 (Frontend UI): app.js blocks stale meeting.date < today_hkt and shows non-race-day banner
        app_js = (BASE_DIR / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("isStaleMeetingDate", app_js)
        self.assertIn("getTodayHKTDateStr", app_js)
        self.assertIn("非賽日", app_js)
        self.assertIn("等待下一賽日排位公布", app_js)
        idx_html = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("app.js?v=14", idx_html)


if __name__ == "__main__":
    unittest.main()
