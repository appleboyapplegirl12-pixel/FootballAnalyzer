"""Hybrid football prediction models: Elo + Dixon-Coles Poisson + ML + Rule Engine."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from config import DEFAULT_MODEL_WEIGHTS, DEFAULT_SETTINGS, LEAGUES
from risk_controls import (
    assess_match_risk,
    calc_risk_adjusted_kelly_from_ev,
    enrich_market_risk,
    evaluate_parlay_anchor,
    select_best_value_bet,
)
from team_names_zh import to_zh


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _poisson_pmf(k: int, lam: float) -> float:
    lam = max(0.05, float(lam))
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _dixon_coles_tau(x: int, y: int, lam: float, mu: float, rho: float) -> float:
    if x == 0 and y == 0:
        return max(0.01, 1.0 - lam * mu * rho)
    if x == 0 and y == 1:
        return max(0.01, 1.0 + lam * rho)
    if x == 1 and y == 0:
        return max(0.01, 1.0 + mu * rho)
    if x == 1 and y == 1:
        return max(0.01, 1.0 - rho)
    return 1.0


def devig_odds(odds_list: list[float | None]) -> list[float | None]:
    """Convert raw bookmaker odds to fair (de-vigged) implied probabilities."""
    valid = [o for o in odds_list if o is not None and o > 1.0]
    if len(valid) != len(odds_list):
        return [None for _ in odds_list]
    inv = [1.0 / o for o in valid]
    total = sum(inv)
    if total <= 0:
        return [None for _ in odds_list]
    return [p / total for p in inv]


def calc_kelly(
    prob: float,
    odds: float,
    fraction: float = 0.25,
    max_pct: float = 0.05,
    high_odds_warning: bool = False,
) -> float:
    """Fractional Kelly criterion stake as fraction of bankroll with high-odds longshot discount."""
    if odds <= 1.0 or prob <= 0.0:
        return 0.0
    ev = prob * odds - 1.0
    if ev <= 0.0:
        return 0.0
    stake, _, _ = calc_risk_adjusted_kelly_from_ev(
        ev=ev,
        odds=odds,
        fraction=fraction,
        max_pct=max_pct,
        high_odds_warning=high_odds_warning,
    )
    return stake


_AH_ZH_LABELS = {
    0.0: "平手 (0)",
    -0.25: "讓平/半 (-0.25)",
    0.25: "受讓平/半 (+0.25)",
    -0.5: "讓半球 (-0.5)",
    0.5: "受讓半球 (+0.5)",
    -0.75: "讓半/一 (-0.75)",
    0.75: "受讓半/一 (+0.75)",
    -1.0: "讓一球 (-1)",
    1.0: "受讓一球 (+1)",
    -1.25: "讓一/球半 (-1.25)",
    1.25: "受讓一/球半 (+1.25)",
    -1.5: "讓球半 (-1.5)",
    1.5: "受讓球半 (+1.5)",
    -1.75: "讓球半/二 (-1.75)",
    1.75: "受讓球半/二 (+1.75)",
    -2.0: "讓兩球 (-2)",
    2.0: "受讓兩球 (+2)",
    -2.25: "讓兩/兩球半 (-2.25)",
    2.25: "受讓兩/兩球半 (+2.25)",
    -2.5: "讓兩球半 (-2.5)",
    2.5: "受讓兩球半 (+2.5)",
}


def format_ah_zh(line: float) -> str:
    """Format an Asian Handicap line into HK Cantonese label (e.g. -0.75 -> 讓半/一 (-0.75))."""
    key = round(float(line) * 4.0) / 4.0
    if abs(key) < 1e-6:
        key = 0.0
    if key in _AH_ZH_LABELS:
        return _AH_ZH_LABELS[key]
    return f"讓 {abs(key):g} ({key:+g})" if key < 0 else f"受讓 {abs(key):g} ({key:+g})"


def ah_settle_profit(gd: int, line: float, odds: float) -> tuple[float, str]:
    """Return (profit_per_1_unit, outcome_code) for exact quarter/half/whole AH line.

    `gd` is goals_for - goals_against for the backed side, and `line` is that side's handicap.
    Outcome codes: 'W' (Full Win), 'HW' (Half Win), 'P' (Push), 'HL' (Half Loss), 'L' (Full Loss).
    """
    q = round(float(line) * 4.0)
    if q % 2 != 0:
        h1 = (q - 1) / 4.0
        h2 = (q + 1) / 4.0
    else:
        h1 = h2 = q / 4.0

    def _half_res(h: float) -> float:
        diff = gd + h
        if diff > 1e-6:
            return odds - 1.0
        if diff < -1e-6:
            return -1.0
        return 0.0

    r1 = _half_res(h1)
    r2 = _half_res(h2)
    prof = 0.5 * (r1 + r2)
    if r1 > 0 and r2 > 0:
        return prof, "W"
    if (r1 > 0 and r2 == 0) or (r2 > 0 and r1 == 0):
        return prof, "HW"
    if r1 == 0 and r2 == 0:
        return 0.0, "P"
    if (r1 < 0 and r2 == 0) or (r2 < 0 and r1 == 0):
        return prof, "HL"
    return prof, "L"


def eval_asian_handicap(
    score_matrix: np.ndarray,
    home_line: float,
    side: str = "H",
    odds: float | None = None,
) -> dict[str, Any]:
    """Evaluate exact Asian Handicap probabilities, fair odds, EV, and 1/4 Kelly from score matrix."""
    eff_line = float(home_line) if side == "H" else -float(home_line)
    p_w = p_hw = p_p = p_hl = p_l = 0.0
    ev = 0.0
    use_odds = float(odds) if (odds is not None and odds > 1.0) else 2.0

    rows, cols = score_matrix.shape
    for i in range(rows):
        for j in range(cols):
            p = float(score_matrix[i, j])
            if p <= 0:
                continue
            gd = (i - j) if side == "H" else (j - i)
            prof, code = ah_settle_profit(gd, eff_line, use_odds)
            if code == "W":
                p_w += p
            elif code == "HW":
                p_hw += p
            elif code == "P":
                p_p += p
            elif code == "HL":
                p_hl += p
            else:
                p_l += p
            if odds is not None and odds > 1.0:
                ev += p * prof

    win_eq = p_w + 0.5 * p_hw
    loss_eq = p_l + 0.5 * p_hl
    active = win_eq + loss_eq
    eff_prob = (win_eq / active) if active > 1e-6 else 0.5
    fair_odds = (1.0 + loss_eq / win_eq) if win_eq > 1e-6 else 99.0

    kelly_pct = 0.0
    if odds is not None and odds > 1.0 and ev > 0:
        stake_f, _, _ = calc_risk_adjusted_kelly_from_ev(ev=ev, odds=odds)
        kelly_pct = stake_f * 100.0

    return {
        "line": round(eff_line, 2),
        "line_zh": format_ah_zh(eff_line),
        "eff_prob": round(eff_prob, 4),
        "fair_odds": round(fair_odds, 2),
        "p_win": round(p_w, 4),
        "p_half_win": round(p_hw, 4),
        "p_push": round(p_p, 4),
        "p_half_loss": round(p_hl, 4),
        "p_loss": round(p_l, 4),
        "ev": round(ev, 4) if (odds is not None and odds > 1.0) else None,
        "kelly_pct": round(kelly_pct, 2),
    }


def format_ou_zh(line: float) -> str:
    """Format an Over/Under line into HKJC-friendly label (e.g. 2.25 -> 2/2.5)."""
    q = round(float(line) * 4.0)
    if q % 2 != 0:
        lo = (q - 1) / 4.0
        hi = (q + 1) / 4.0
        return f"{lo:g}/{hi:g}"
    return f"{q / 4.0:g}"


def ou_settle_profit(total: int, line: float, side: str, odds: float) -> tuple[float, str]:
    """Exact settlement for Over ('O') or Under ('U') supporting quarter/half/whole lines."""
    q = round(float(line) * 4.0)
    if q % 2 != 0:
        l1 = (q - 1) / 4.0
        l2 = (q + 1) / 4.0
    else:
        l1 = l2 = q / 4.0

    def _half_res(ln: float) -> float:
        diff = (total - ln) if side == "O" else (ln - total)
        if diff > 1e-6:
            return odds - 1.0
        if diff < -1e-6:
            return -1.0
        return 0.0

    r1 = _half_res(l1)
    r2 = _half_res(l2)
    prof = 0.5 * (r1 + r2)
    if r1 > 0 and r2 > 0:
        return prof, "W"
    if (r1 > 0 and r2 == 0) or (r2 > 0 and r1 == 0):
        return prof, "HW"
    if r1 == 0 and r2 == 0:
        return 0.0, "P"
    if (r1 < 0 and r2 == 0) or (r2 < 0 and r1 == 0):
        return prof, "HL"
    return prof, "L"


def eval_over_under_matrix(
    score_matrix: np.ndarray,
    line: float,
    side: str = "O",
    odds: float | None = None,
) -> dict[str, Any]:
    """Evaluate exact Over/Under probabilities, fair odds, EV, and 1/4 Kelly for ANY goal line."""
    p_w = p_hw = p_p = p_hl = p_l = 0.0
    ev = 0.0
    use_odds = float(odds) if (odds is not None and odds > 1.0) else 2.0

    rows, cols = score_matrix.shape
    for i in range(rows):
        for j in range(cols):
            p = float(score_matrix[i, j])
            if p <= 0:
                continue
            prof, code = ou_settle_profit(i + j, line, side, use_odds)
            if code == "W":
                p_w += p
            elif code == "HW":
                p_hw += p
            elif code == "P":
                p_p += p
            elif code == "HL":
                p_hl += p
            else:
                p_l += p
            if odds is not None and odds > 1.0:
                ev += p * prof

    win_eq = p_w + 0.5 * p_hw
    loss_eq = p_l + 0.5 * p_hl
    active = win_eq + loss_eq
    eff_prob = (win_eq / active) if active > 1e-6 else 0.5
    fair_odds = (1.0 + loss_eq / win_eq) if win_eq > 1e-6 else 99.0

    kelly_pct = 0.0
    if odds is not None and odds > 1.0 and ev > 0:
        stake_f, _, _ = calc_risk_adjusted_kelly_from_ev(ev=ev, odds=odds)
        kelly_pct = stake_f * 100.0

    return {
        "line": round(float(line), 2),
        "line_zh": format_ou_zh(line),
        "eff_prob": round(eff_prob, 4),
        "fair_odds": round(fair_odds, 2),
        "p_win": round(p_w, 4),
        "p_half_win": round(p_hw, 4),
        "p_push": round(p_p, 4),
        "p_half_loss": round(p_hl, 4),
        "p_loss": round(p_l, 4),
        "ev": round(ev, 4) if (odds is not None and odds > 1.0) else None,
        "kelly_pct": round(kelly_pct, 2),
    }


def _negbin_pmf(k: int, mean: float, r: float = 12.0) -> float:
    """Negative Binomial PMF parameterized by mean and dispersion r (larger r -> closer to Poisson)."""
    mu = max(0.2, float(mean))
    p = r / (r + mu)
    log_coeff = math.lgamma(k + r) - math.lgamma(r) - math.lgamma(k + 1)
    return math.exp(log_coeff + r * math.log(p) + k * math.log(1.0 - p))


class CornerNegBinModel:
    """Time-decayed Negative Binomial model for match corners (HC / AC)."""

    def __init__(self, decay_rate: float = 0.0025, reg_strength: float = 4.0, dispersion_r: float = 12.0):
        self.decay_rate = decay_rate
        self.reg_strength = reg_strength
        self.dispersion_r = dispersion_r
        self.is_fitted: bool = False
        self.avg_home_corners: float = 5.4
        self.avg_away_corners: float = 4.4
        self.cf: dict[str, float] = {}  # Corners-For strength
        self.ca: dict[str, float] = {}  # Corners-Against strength

    def fit(self, df: pd.DataFrame, ref_date: pd.Timestamp | None = None) -> "CornerNegBinModel":
        if df.empty or "HC" not in df.columns or "AC" not in df.columns:
            self.is_fitted = False
            return self
        cdf = df.dropna(subset=["HC", "AC"]).copy()
        if len(cdf) < 30:
            self.is_fitted = False
            return self

        ref = ref_date or cdf["Date"].max()
        days_ago = np.maximum(0.0, (ref - cdf["Date"]).dt.days.to_numpy(dtype=float))
        weights = np.exp(-self.decay_rate * days_ago)
        w_sum = float(weights.sum())
        if w_sum <= 0:
            weights = np.ones(len(cdf), dtype=float)
            w_sum = float(len(cdf))

        hc = cdf["HC"].to_numpy(dtype=float)
        ac = cdf["AC"].to_numpy(dtype=float)
        self.avg_home_corners = _clamp(float(np.sum(weights * hc) / w_sum), 3.0, 8.0)
        self.avg_away_corners = _clamp(float(np.sum(weights * ac) / w_sum), 2.5, 7.0)

        teams = sorted(set(cdf["HomeTeam"].unique()) | set(cdf["AwayTeam"].unique()))
        t2i = {t: i for i, t in enumerate(teams)}
        n = len(teams)
        h_idx = cdf["HomeTeam"].map(t2i).to_numpy(dtype=int)
        a_idx = cdf["AwayTeam"].map(t2i).to_numpy(dtype=int)

        cf = np.ones(n, dtype=float)
        ca = np.ones(n, dtype=float)
        reg = self.reg_strength

        for _ in range(25):
            num_cf = np.full(n, reg, dtype=float)
            den_cf = np.full(n, reg, dtype=float)
            np.add.at(num_cf, h_idx, weights * hc)
            np.add.at(den_cf, h_idx, weights * self.avg_home_corners * ca[a_idx])
            np.add.at(num_cf, a_idx, weights * ac)
            np.add.at(den_cf, a_idx, weights * self.avg_away_corners * ca[h_idx])
            cf_new = np.clip(num_cf / np.maximum(den_cf, 1e-6), 0.55, 1.75)
            cf_new /= np.mean(cf_new)

            num_ca = np.full(n, reg, dtype=float)
            den_ca = np.full(n, reg, dtype=float)
            np.add.at(num_ca, h_idx, weights * ac)
            np.add.at(den_ca, h_idx, weights * self.avg_away_corners * cf_new[a_idx])
            np.add.at(num_ca, a_idx, weights * hc)
            np.add.at(den_ca, a_idx, weights * self.avg_home_corners * cf_new[h_idx])
            ca_new = np.clip(num_ca / np.maximum(den_ca, 1e-6), 0.55, 1.75)
            ca_new /= np.mean(ca_new)

            if np.max(np.abs(cf_new - cf)) < 1e-4 and np.max(np.abs(ca_new - ca)) < 1e-4:
                cf, ca = cf_new, ca_new
                break
            cf, ca = cf_new, ca_new

        self.cf = {t: float(cf[i]) for i, t in enumerate(teams)}
        self.ca = {t: float(ca[i]) for i, t in enumerate(teams)}
        self.is_fitted = True
        return self

    def predict(
        self,
        home: str,
        away: str,
        corner_line: float | None = None,
        odds_co: float | None = None,
        odds_cu: float | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_fitted:
            return None
        mu_h = _clamp(self.avg_home_corners * self.cf.get(home, 1.0) * self.ca.get(away, 1.0), 2.0, 11.0)
        mu_a = _clamp(self.avg_away_corners * self.cf.get(away, 1.0) * self.ca.get(home, 1.0), 1.5, 10.0)
        mu_tot = mu_h + mu_a

        max_c = 18
        ph = np.array([_negbin_pmf(k, mu_h, self.dispersion_r) for k in range(max_c + 1)])
        pa = np.array([_negbin_pmf(k, mu_a, self.dispersion_r) for k in range(max_c + 1)])
        ph /= ph.sum()
        pa /= pa.sum()
        mat = np.outer(ph, pa)

        p_home_more = float(np.tril(mat, k=-1).sum())
        p_tie = float(np.trace(mat))
        p_away_more = float(np.triu(mat, k=1).sum())

        std_lines = [7.5, 8.5, 9.5, 10.5, 11.5, 12.5]
        lines_table = []
        for ln in std_lines:
            eo = eval_over_under_matrix(mat, ln, side="O")
            eu = eval_over_under_matrix(mat, ln, side="U")
            lines_table.append(
                {
                    "line": ln,
                    "line_zh": format_ou_zh(ln),
                    "over_prob": eo["eff_prob"],
                    "over_fair": eo["fair_odds"],
                    "under_prob": eu["eff_prob"],
                    "under_fair": eu["fair_odds"],
                }
            )

        rec_line = round(mu_tot - 0.5) + 0.5
        rec_line = _clamp(rec_line, 7.5, 13.5)
        active_line = float(corner_line) if corner_line is not None else rec_line
        over_eval = eval_over_under_matrix(mat, active_line, side="O", odds=odds_co)
        under_eval = eval_over_under_matrix(mat, active_line, side="U", odds=odds_cu)

        return {
            "available": True,
            "exp_home": round(mu_h, 2),
            "exp_away": round(mu_a, 2),
            "exp_total": round(mu_tot, 2),
            "home_more": round(p_home_more, 4),
            "tie": round(p_tie, 4),
            "away_more": round(p_away_more, 4),
            "line": round(active_line, 2),
            "line_zh": format_ou_zh(active_line),
            "recommended_line": rec_line,
            "over_eval": over_eval,
            "under_eval": under_eval,
            "lines_table": lines_table,
        }


class HalfTimePoissonModel:
    """Time-decayed First-Half Dixon-Coles Poisson model trained on HTHG/HTAG (with FT-xG fallback)."""

    def __init__(
        self,
        decay_rate: float = 0.0040,
        rho: float = -0.10,
        reg_strength: float = 4.0,
        max_goals: int = 4,
        recent5_weight: float = 0.45,
    ):
        self.decay_rate = decay_rate
        self.rho = rho
        self.reg_strength = reg_strength
        self.max_goals = max_goals
        self.recent5_weight = recent5_weight
        self.is_fitted: bool = False
        self.avg_ht_home_goals: float = 0.67
        self.avg_ht_away_goals: float = 0.52
        self.attack: dict[str, float] = {}
        self.defense: dict[str, float] = {}

    def fit(self, df: pd.DataFrame, ref_date: pd.Timestamp | None = None) -> "HalfTimePoissonModel":
        if df.empty or "HTHG" not in df.columns or "HTAG" not in df.columns:
            self.is_fitted = False
            return self
        hdf = df.dropna(subset=["HTHG", "HTAG"]).copy()
        if len(hdf) < 30:
            self.is_fitted = False
            return self

        ref = ref_date or hdf["Date"].max()
        days_ago = np.maximum(0.0, (ref - hdf["Date"]).dt.days.to_numpy(dtype=float))
        weights = np.exp(-self.decay_rate * days_ago)
        w_sum = float(weights.sum())
        if w_sum <= 0:
            weights = np.ones(len(hdf), dtype=float)
            w_sum = float(len(hdf))

        hhg = hdf["HTHG"].to_numpy(dtype=float)
        hag = hdf["HTAG"].to_numpy(dtype=float)
        self.avg_ht_home_goals = _clamp(float(np.sum(weights * hhg) / w_sum), 0.35, 1.25)
        self.avg_ht_away_goals = _clamp(float(np.sum(weights * hag) / w_sum), 0.25, 1.05)

        teams = sorted(set(hdf["HomeTeam"].unique()) | set(hdf["AwayTeam"].unique()))
        t2i = {t: i for i, t in enumerate(teams)}
        n = len(teams)
        h_idx = hdf["HomeTeam"].map(t2i).to_numpy(dtype=int)
        a_idx = hdf["AwayTeam"].map(t2i).to_numpy(dtype=int)

        att = np.ones(n, dtype=float)
        defn = np.ones(n, dtype=float)
        reg = self.reg_strength

        for _ in range(28):
            num_att = np.full(n, reg, dtype=float)
            den_att = np.full(n, reg, dtype=float)
            np.add.at(num_att, h_idx, weights * hhg)
            np.add.at(den_att, h_idx, weights * self.avg_ht_home_goals * defn[a_idx])
            np.add.at(num_att, a_idx, weights * hag)
            np.add.at(den_att, a_idx, weights * self.avg_ht_away_goals * defn[h_idx])
            att_new = np.clip(num_att / np.maximum(den_att, 1e-6), 0.45, 2.25)
            att_new /= np.mean(att_new)

            num_def = np.full(n, reg, dtype=float)
            den_def = np.full(n, reg, dtype=float)
            np.add.at(num_def, h_idx, weights * hag)
            np.add.at(den_def, h_idx, weights * self.avg_ht_away_goals * att_new[a_idx])
            np.add.at(num_def, a_idx, weights * hhg)
            np.add.at(den_def, a_idx, weights * self.avg_ht_home_goals * att_new[h_idx])
            def_new = np.clip(num_def / np.maximum(den_def, 1e-6), 0.45, 2.25)
            def_new /= np.mean(def_new)

            if np.max(np.abs(att_new - att)) < 1e-4 and np.max(np.abs(def_new - defn)) < 1e-4:
                att, defn = att_new, def_new
                break
            att, defn = att_new, def_new

        self.attack = {t: float(att[i]) for i, t in enumerate(teams)}
        self.defense = {t: float(defn[i]) for i, t in enumerate(teams)}
        self.is_fitted = True
        return self

    @staticmethod
    def _classify_tempo(summary: dict[str, Any] | None) -> dict[str, Any]:
        if not summary or summary.get("ht_gf5") is None:
            return {"label": "常規節奏", "tone": "slate", "ht_gf5": None, "ht_ga5": None, "ht_o05_rate10": None, "ht_o15_rate10": None, "ht_goal_share": None}
        gf5 = float(summary["ht_gf5"])
        ga5 = float(summary.get("ht_ga5") or 0.0)
        share = summary.get("ht_goal_share")
        tot5 = gf5 + ga5
        if gf5 >= 0.85 or (share is not None and share >= 0.52 and gf5 >= 0.65):
            label, tone = "快熱搶攻", "amber"
        elif tot5 >= 1.55:
            label, tone = "上半場開放", "amber"
        elif tot5 <= 0.85 or (share is not None and share <= 0.35 and gf5 <= 0.45):
            label, tone = "慢熱偏穩", "sky"
        else:
            label, tone = "節奏平衡", "slate"
        return {
            "label": label,
            "tone": tone,
            "ht_gf5": round(gf5, 2),
            "ht_ga5": round(ga5, 2),
            "ht_o05_rate10": summary.get("ht_o05_rate10"),
            "ht_o15_rate10": summary.get("ht_o15_rate10"),
            "ht_goal_share": share,
        }

    def predict(
        self,
        home: str,
        away: str,
        ft_xg_home: float,
        ft_xg_away: float,
        home_recent: dict[str, Any] | None = None,
        away_recent: dict[str, Any] | None = None,
        ht_ou_line: float | None = None,
        odds_ht_h: float | None = None,
        odds_ht_d: float | None = None,
        odds_ht_a: float | None = None,
        odds_ht_o: float | None = None,
        odds_ht_u: float | None = None,
        match_risk: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Fallback baseline from full-time xG (~44.5% home, ~43.5% away first-half goal share)
        lam_h_fb = _clamp(float(ft_xg_home) * 0.445, 0.12, 2.2)
        lam_a_fb = _clamp(float(ft_xg_away) * 0.435, 0.10, 2.0)

        if self.is_fitted and (home in self.attack or away in self.attack):
            att_h = self.attack.get(home, 1.0)
            def_h = self.defense.get(home, 1.0)
            att_a = self.attack.get(away, 1.0)
            def_a = self.defense.get(away, 1.0)
            lam_h_struct = _clamp(self.avg_ht_home_goals * att_h * def_a, 0.12, 2.2)
            lam_a_struct = _clamp(self.avg_ht_away_goals * att_a * def_h, 0.10, 2.0)
            # Anchor lightly (25%) toward full-time xG share so cup/rotation & Elo form stay coherent
            lam_h_base = 0.75 * lam_h_struct + 0.25 * lam_h_fb
            lam_a_base = 0.75 * lam_a_struct + 0.25 * lam_a_fb

            if (
                home_recent
                and away_recent
                and home_recent.get("ht_gf5") is not None
                and away_recent.get("ht_gf5") is not None
            ):
                avg_g = max(0.25, 0.5 * (self.avg_ht_home_goals + self.avg_ht_away_goals))
                h_boost = self.avg_ht_home_goals / avg_g
                a_boost = self.avg_ht_away_goals / avg_g
                lam_h_rec = _clamp(0.5 * (float(home_recent["ht_gf5"]) + float(away_recent["ht_ga5"])) * h_boost, 0.12, 2.4)
                lam_a_rec = _clamp(0.5 * (float(away_recent["ht_gf5"]) + float(home_recent["ht_ga5"])) * a_boost, 0.10, 2.2)
                w_rec = self.recent5_weight
                lam_h = _clamp(w_rec * lam_h_rec + (1.0 - w_rec) * lam_h_base, 0.12, 2.3)
                lam_a = _clamp(w_rec * lam_a_rec + (1.0 - w_rec) * lam_a_base, 0.10, 2.1)
            else:
                lam_h, lam_a = lam_h_base, lam_a_base
            model_source = "獨立半場 Dixon-Coles 模型"
        else:
            lam_h, lam_a = lam_h_fb, lam_a_fb
            model_source = "全場 xG 半場比例推算"

        mg = self.max_goals
        matrix = np.zeros((mg + 1, mg + 1), dtype=float)
        for i in range(mg + 1):
            p_i = _poisson_pmf(i, lam_h)
            for j in range(mg + 1):
                p_j = _poisson_pmf(j, lam_a)
                tau = _dixon_coles_tau(i, j, lam_h, lam_a, self.rho)
                matrix[i, j] = p_i * p_j * tau
        tot = float(matrix.sum())
        if tot > 0:
            matrix /= tot

        p_h = float(np.tril(matrix, k=-1).sum())
        p_d = float(np.trace(matrix))
        p_a = float(np.triu(matrix, k=1).sum())

        p_u05 = float(matrix[0, 0])
        p_u15 = float(matrix[0, 0] + matrix[1, 0] + matrix[0, 1])
        scores = []
        for i in range(mg + 1):
            for j in range(mg + 1):
                scores.append({"score": f"{i}-{j}", "home": i, "away": j, "prob": round(float(matrix[i, j]), 4)})
        scores.sort(key=lambda x: x["prob"], reverse=True)
        heatmap = [[round(float(matrix[i, j]), 4) for j in range(mg + 1)] for i in range(mg + 1)]

        ou_table = []
        for gl in (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0):
            eo = eval_over_under_matrix(matrix, gl, side="O")
            eu = eval_over_under_matrix(matrix, gl, side="U")
            ou_table.append(
                {
                    "line": gl,
                    "line_zh": format_ou_zh(gl),
                    "over_prob": eo["eff_prob"],
                    "over_fair": eo["fair_odds"],
                    "under_prob": eu["eff_prob"],
                    "under_fair": eu["fair_odds"],
                    "push_prob": eo["p_push"],
                }
            )

        xg_tot = round(lam_h + lam_a, 2)
        rec_ou = _clamp(round(xg_tot * 4.0) / 4.0, 0.75, 1.75)
        active_ht_ou = float(ht_ou_line) if ht_ou_line is not None else rec_ou

        # Evaluate Half-Time FHA (1X2) & FHL (O/U) with 50% Model + 50% De-Vigged Market Blending
        home_zh = to_zh(home)
        away_zh = to_zh(away)
        fair_fha = devig_odds([odds_ht_h, odds_ht_d, odds_ht_a])
        fair_fhl = devig_odds([odds_ht_o, odds_ht_u])

        ht_markets: list[dict[str, Any]] = []
        for code, lbl, raw_p, odd, fair_p in [
            ("HT_H", f"半場主勝 ({home_zh})", p_h, odds_ht_h, fair_fha[0]),
            ("HT_D", "半場和局 (HT Draw)", p_d, odds_ht_d, fair_fha[1]),
            ("HT_A", f"半場客勝 ({away_zh})", p_a, odds_ht_a, fair_fha[2]),
        ]:
            blended_p = _clamp(0.50 * raw_p + 0.50 * fair_p, 0.01, 0.99) if (fair_p is not None and odd and odd > 1.0) else raw_p
            ev = (blended_p * odd - 1.0) if (odd is not None and odd > 1.0) else None
            m_item = {
                "market": "HT_1X2",
                "selection": code,
                "label": lbl,
                "model_prob": round(blended_p, 4),
                "raw_model_prob": round(raw_p, 4),
                "market_blended": bool(fair_p is not None and odd and odd > 1.0),
                "fair_odds": round(1.0 / max(blended_p, 0.01), 2),
                "book_odds": round(float(odd), 2) if (odd and odd > 1.0) else None,
                "implied_prob": round(fair_p, 4) if fair_p is not None else None,
                "ev": round(ev, 4) if ev is not None else None,
                "edge": round(blended_p - fair_p, 4) if fair_p is not None else None,
                "kelly_pct": 0.0,
            }
            ht_markets.append(enrich_market_risk(m_item, match_risk=match_risk))

        raw_ht_o = eval_over_under_matrix(matrix, active_ht_ou, side="O", odds=odds_ht_o)
        raw_ht_u = eval_over_under_matrix(matrix, active_ht_ou, side="U", odds=odds_ht_u)
        ht_o_eval = blend_market_eval(raw_ht_o, odds_ht_o, fair_fhl[0], model_weight=0.50)
        ht_u_eval = blend_market_eval(raw_ht_u, odds_ht_u, fair_fhl[1], model_weight=0.50)
        ht_ou_lbl = format_ou_zh(active_ht_ou)
        for code, lbl, ev_obj, book_o, fair_p in [
            ("HT_O", f"半場大 > {ht_ou_lbl}", ht_o_eval, odds_ht_o, fair_fhl[0]),
            ("HT_U", f"半場細 < {ht_ou_lbl}", ht_u_eval, odds_ht_u, fair_fhl[1]),
        ]:
            m_item = {
                "market": "HT_OU",
                "selection": code,
                "label": lbl,
                "line": round(active_ht_ou, 2),
                "model_prob": ev_obj["eff_prob"],
                "raw_model_prob": ev_obj.get("raw_model_prob", ev_obj["eff_prob"]),
                "market_blended": bool(ev_obj.get("blended", False)),
                "fair_odds": ev_obj["fair_odds"],
                "book_odds": round(float(book_o), 2) if (book_o and book_o > 1.0) else None,
                "implied_prob": round(fair_p, 4) if fair_p is not None else None,
                "ev": ev_obj["ev"],
                "edge": round(ev_obj["eff_prob"] - fair_p, 4) if fair_p is not None else None,
                "kelly_pct": ev_obj["kelly_pct"],
            }
            ht_markets.append(enrich_market_risk(m_item, match_risk=match_risk))

        best_ht_bet, _ = select_best_value_bet(ht_markets)

        home_tempo = self._classify_tempo(home_recent)
        away_tempo = self._classify_tempo(away_recent)
        tempo_tags: list[dict[str, str]] = []
        if home_tempo["label"] == "快熱搶攻":
            tempo_tags.append({"text": f"⚡ {home_zh}快熱", "tone": "amber"})
        elif home_tempo["label"] == "慢熱偏穩":
            tempo_tags.append({"text": f"🧊 {home_zh}慢熱", "tone": "sky"})
        if away_tempo["label"] == "快熱搶攻":
            tempo_tags.append({"text": f"⚡ {away_zh}快熱", "tone": "amber"})
        elif away_tempo["label"] == "慢熱偏穩":
            tempo_tags.append({"text": f"🧊 {away_zh}慢熱", "tone": "sky"})
        if xg_tot >= 1.38:
            tempo_tags.append({"text": "🔥 上半場搶攻格局", "tone": "amber"})
        elif xg_tot <= 0.96:
            tempo_tags.append({"text": "🧊 上半場偏悶格局", "tone": "sky"})

        return {
            "available": True,
            "is_fitted": self.is_fitted,
            "model_source": model_source,
            "xg_home": round(lam_h, 2),
            "xg_away": round(lam_a, 2),
            "xg_total": xg_tot,
            "probs": {"H": round(p_h, 4), "D": round(p_d, 4), "A": round(p_a, 4)},
            "over_05": round(1.0 - p_u05, 4),
            "under_05": round(p_u05, 4),
            "over_15": round(1.0 - p_u15, 4),
            "under_15": round(p_u15, 4),
            "top_scores": scores[:4],
            "score_matrix": heatmap,
            "ou_line": round(active_ht_ou, 2),
            "ou_line_zh": ht_ou_lbl,
            "recommended_ou_line": round(rec_ou, 2),
            "ou_table": ou_table,
            "home_tempo": home_tempo,
            "away_tempo": away_tempo,
            "tempo_tags": tempo_tags[:4],
            "markets": ht_markets,
            "best_ht_bet": best_ht_bet,
        }


# ---------------------------------------------------------------------------
# 1. Dynamic Elo Rating System
# ---------------------------------------------------------------------------
class EloRatingSystem:
    def __init__(
        self,
        k_factor: float = DEFAULT_SETTINGS["elo_k"],
        home_adv: float = DEFAULT_SETTINGS["elo_home_adv"],
        initial_rating: float = 1500.0,
        promoted_rating: float = 1425.0,
        season_regression: float = 0.22,
    ):
        self.k_factor = k_factor
        self.home_adv = home_adv
        self.initial_rating = initial_rating
        self.promoted_rating = promoted_rating
        self.season_regression = season_regression
        self.ratings: dict[str, float] = {}
        self.history: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._last_season: str | None = None
        self._season_transitions: int = 0

    def get(self, team: str) -> float:
        if team in self.ratings:
            return self.ratings[team]
        return self.promoted_rating if self._season_transitions > 0 else self.initial_rating

    def maybe_regress_season(self, season: str | None) -> None:
        if not season or self._last_season is None or season == self._last_season:
            self._last_season = season
            return
        self._season_transitions += 1
        # Mean-revert ratings slightly at season boundary
        for t in list(self.ratings.keys()):
            self.ratings[t] = (
                self.ratings[t] * (1.0 - self.season_regression)
                + self.initial_rating * self.season_regression
            )
        self._last_season = season

    def predict_1x2(self, home: str, away: str) -> dict[str, float]:
        r_h = self.get(home) + self.home_adv
        r_a = self.get(away)
        diff = r_h - r_a

        # Standard Elo win expectancy
        e_h = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))

        # Calibrated football draw probability curve (~28% at equal strength, decays with gap)
        p_d = 0.285 * math.exp(-((diff / 280.0) ** 2))
        p_d = _clamp(p_d, 0.08, 0.34)
        rem = 1.0 - p_d
        p_h = rem * e_h
        p_a = rem * (1.0 - e_h)
        s = p_h + p_d + p_a
        return {"H": p_h / s, "D": p_d / s, "A": p_a / s}

    def update(
        self,
        home: str,
        away: str,
        fthg: int,
        ftag: int,
        date_str: str = "",
        season: str | None = None,
    ) -> tuple[float, float]:
        self.maybe_regress_season(season)
        r_h = self.get(home)
        r_a = self.get(away)

        diff = (r_h + self.home_adv) - r_a
        e_h = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))
        e_a = 1.0 - e_h

        if fthg > ftag:
            s_h, s_a = 1.0, 0.0
        elif fthg < ftag:
            s_h, s_a = 0.0, 1.0
        else:
            s_h, s_a = 0.5, 0.5

        gd = abs(int(fthg) - int(ftag))
        gd_mult = 1.0 if gd <= 1 else (1.5 if gd == 2 else (11.0 + gd) / 8.0)
        k = self.k_factor * gd_mult

        new_h = r_h + k * (s_h - e_h)
        new_a = r_a + k * (s_a - e_a)
        self.ratings[home] = new_h
        self.ratings[away] = new_a

        if date_str:
            self.history[home].append({"date": date_str, "elo": round(new_h, 1)})
            self.history[away].append({"date": date_str, "elo": round(new_a, 1)})
        return r_h, r_a

    def fit(self, df: pd.DataFrame) -> "EloRatingSystem":
        self.ratings.clear()
        self.history.clear()
        self._last_season = None
        self._season_transitions = 0
        for row in df.itertuples(index=False):
            dt_str = row.Date.strftime("%Y-%m-%d") if pd.notna(row.Date) else ""
            self.update(
                row.HomeTeam,
                row.AwayTeam,
                int(row.FTHG),
                int(row.FTAG),
                date_str=dt_str,
                season=str(getattr(row, "Season", "")),
            )
        return self


# ---------------------------------------------------------------------------
# 2. Time-Decayed Dixon-Coles Poisson Goal Model
# ---------------------------------------------------------------------------
class DixonColesPoisson:
    def __init__(
        self,
        decay_rate: float = 0.0045,
        rho: float = DEFAULT_SETTINGS["dixon_coles_rho"],
        reg_strength: float = 3.0,
        max_goals: int = 6,
        recent5_weight: float = 0.60,
    ):
        self.decay_rate = decay_rate
        self.rho = rho
        self.reg_strength = reg_strength
        self.max_goals = max_goals
        self.recent5_weight = recent5_weight
        self.avg_home_goals: float = 1.50
        self.avg_away_goals: float = 1.18
        self.attack: dict[str, float] = {}
        self.defense: dict[str, float] = {}
        self.home_attack: dict[str, float] = {}
        self.away_attack: dict[str, float] = {}

    def fit(self, df: pd.DataFrame, ref_date: pd.Timestamp | None = None) -> "DixonColesPoisson":
        if df.empty or len(df) < 15:
            return self

        ref = ref_date or df["Date"].max()
        days_ago = np.maximum(0.0, (ref - df["Date"]).dt.days.to_numpy(dtype=float))
        weights = np.exp(-self.decay_rate * days_ago)
        w_sum = float(weights.sum())
        if w_sum <= 0:
            weights = np.ones(len(df), dtype=float)
            w_sum = float(len(df))

        hg = df["FTHG"].to_numpy(dtype=float)
        ag = df["FTAG"].to_numpy(dtype=float)
        self.avg_home_goals = _clamp(float(np.sum(weights * hg) / w_sum), 0.9, 2.5)
        self.avg_away_goals = _clamp(float(np.sum(weights * ag) / w_sum), 0.7, 2.2)

        teams = sorted(set(df["HomeTeam"].unique()) | set(df["AwayTeam"].unique()))
        t2i = {t: i for i, t in enumerate(teams)}
        n = len(teams)
        h_idx = df["HomeTeam"].map(t2i).to_numpy(dtype=int)
        a_idx = df["AwayTeam"].map(t2i).to_numpy(dtype=int)

        att = np.ones(n, dtype=float)
        defn = np.ones(n, dtype=float)

        # Iterative MLE multiplicative updates with Empirical Bayes shrinkage toward 1.0
        reg = self.reg_strength
        for _ in range(30):
            # Update attack strengths
            num_att = np.full(n, reg, dtype=float)
            den_att = np.full(n, reg, dtype=float)
            np.add.at(num_att, h_idx, weights * hg)
            np.add.at(den_att, h_idx, weights * self.avg_home_goals * defn[a_idx])
            np.add.at(num_att, a_idx, weights * ag)
            np.add.at(den_att, a_idx, weights * self.avg_away_goals * defn[h_idx])
            att_new = np.clip(num_att / np.maximum(den_att, 1e-6), 0.45, 2.35)
            att_new /= np.mean(att_new)

            # Update defense strengths (higher = concedes more)
            num_def = np.full(n, reg, dtype=float)
            den_def = np.full(n, reg, dtype=float)
            np.add.at(num_def, h_idx, weights * ag)
            np.add.at(den_def, h_idx, weights * self.avg_away_goals * att_new[a_idx])
            np.add.at(num_def, a_idx, weights * hg)
            np.add.at(den_def, a_idx, weights * self.avg_home_goals * att_new[h_idx])
            def_new = np.clip(num_def / np.maximum(den_def, 1e-6), 0.45, 2.35)
            def_new /= np.mean(def_new)

            if np.max(np.abs(att_new - att)) < 1e-4 and np.max(np.abs(def_new - defn)) < 1e-4:
                att, defn = att_new, def_new
                break
            att, defn = att_new, def_new

        self.attack = {t: float(att[i]) for i, t in enumerate(teams)}
        self.defense = {t: float(defn[i]) for i, t in enumerate(teams)}
        return self

    def predict(
        self,
        home: str,
        away: str,
        home_recent: dict[str, Any] | None = None,
        away_recent: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        att_h = self.attack.get(home, 1.0)
        def_h = self.defense.get(home, 1.0)
        att_a = self.attack.get(away, 1.0)
        def_a = self.defense.get(away, 1.0)

        lam_h_struct = _clamp(self.avg_home_goals * att_h * def_a, 0.25, 4.2)
        lam_a_struct = _clamp(self.avg_away_goals * att_a * def_h, 0.20, 3.8)

        # Blend 60% Recent-5-match scoring/conceding tempo + 40% structural Dixon-Coles xG
        w_rec = self.recent5_weight
        if (
            home_recent
            and away_recent
            and home_recent.get("matches_played", 0) >= 3
            and away_recent.get("matches_played", 0) >= 3
        ):
            avg_g = max(0.5, 0.5 * (self.avg_home_goals + self.avg_away_goals))
            home_boost = self.avg_home_goals / avg_g
            away_boost = self.avg_away_goals / avg_g

            h_gf5 = float(home_recent.get("gf5", avg_g))
            h_ga5 = float(home_recent.get("ga5", avg_g))
            a_gf5 = float(away_recent.get("gf5", avg_g))
            a_ga5 = float(away_recent.get("ga5", avg_g))

            lam_h_rec = _clamp(0.5 * (h_gf5 + a_ga5) * home_boost, 0.25, 4.5)
            lam_a_rec = _clamp(0.5 * (a_gf5 + h_ga5) * away_boost, 0.20, 4.2)

            # Scale recent weight smoothly if a team has only 3-4 matches
            n_eff = min(5, home_recent.get("matches_played", 5), away_recent.get("matches_played", 5))
            eff_w = w_rec * (n_eff / 5.0)
            lam_h = _clamp(eff_w * lam_h_rec + (1.0 - eff_w) * lam_h_struct, 0.25, 4.3)
            lam_a = _clamp(eff_w * lam_a_rec + (1.0 - eff_w) * lam_a_struct, 0.20, 4.0)
        else:
            lam_h = lam_h_struct
            lam_a = lam_a_struct

        mg = self.max_goals
        matrix = np.zeros((mg + 1, mg + 1), dtype=float)
        for i in range(mg + 1):
            p_i = _poisson_pmf(i, lam_h)
            for j in range(mg + 1):
                p_j = _poisson_pmf(j, lam_a)
                tau = _dixon_coles_tau(i, j, lam_h, lam_a, self.rho)
                matrix[i, j] = p_i * p_j * tau

        total = float(matrix.sum())
        if total > 0:
            matrix /= total

        p_h = float(np.tril(matrix, k=-1).sum())
        p_d = float(np.trace(matrix))
        p_a = float(np.triu(matrix, k=1).sum())

        p_u25 = 0.0
        p_u15 = 0.0
        p_u35 = 0.0
        p_btts = 0.0
        scores = []
        for i in range(mg + 1):
            for j in range(mg + 1):
                p = float(matrix[i, j])
                if i + j <= 1:
                    p_u15 += p
                if i + j <= 2:
                    p_u25 += p
                if i + j <= 3:
                    p_u35 += p
                if i >= 1 and j >= 1:
                    p_btts += p
                scores.append({"score": f"{i}-{j}", "home": i, "away": j, "prob": round(p, 4)})

        scores.sort(key=lambda x: x["prob"], reverse=True)
        heatmap = [[round(float(matrix[i, j]), 4) for j in range(6)] for i in range(6)]

        # Build 5 balanced Asian Handicap reference lines around expected goal margin
        raw_margin = -(lam_h - lam_a)
        center_q = round(raw_margin * 4.0) / 4.0
        center_q = _clamp(center_q, -2.0, 2.0)
        candidate_lines = [round(center_q + step * 0.25, 2) for step in (-2, -1, 0, 1, 2)]
        ah_table = []
        for ln in candidate_lines:
            eh = eval_asian_handicap(matrix, ln, side="H")
            ea = eval_asian_handicap(matrix, ln, side="A")
            ah_table.append(
                {
                    "home_line": ln,
                    "home_line_zh": format_ah_zh(ln),
                    "away_line_zh": format_ah_zh(-ln),
                    "home_prob": eh["eff_prob"],
                    "home_fair": eh["fair_odds"],
                    "away_prob": ea["eff_prob"],
                    "away_fair": ea["fair_odds"],
                    "push_prob": eh["p_push"],
                }
            )

        # Build HKJC Over/Under goal lines reference table (1.5 to 3.5)
        ou_table = []
        for gl in (1.5, 1.75, 2.0, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5):
            eo = eval_over_under_matrix(matrix, gl, side="O")
            eu = eval_over_under_matrix(matrix, gl, side="U")
            ou_table.append(
                {
                    "line": gl,
                    "line_zh": format_ou_zh(gl),
                    "over_prob": eo["eff_prob"],
                    "over_fair": eo["fair_odds"],
                    "under_prob": eu["eff_prob"],
                    "under_fair": eu["fair_odds"],
                    "push_prob": eo["p_push"],
                }
            )

        return {
            "probs": {"H": p_h, "D": p_d, "A": p_a},
            "xg_home": round(lam_h, 2),
            "xg_away": round(lam_a, 2),
            "over_15": round(1.0 - p_u15, 4),
            "over_25": round(1.0 - p_u25, 4),
            "under_25": round(p_u25, 4),
            "over_35": round(1.0 - p_u35, 4),
            "btts_yes": round(p_btts, 4),
            "btts_no": round(1.0 - p_btts, 4),
            "top_scores": scores[:6],
            "score_matrix": heatmap,
            "raw_matrix": matrix,
            "ah_recommended_line": round(center_q, 2),
            "ah_table": ah_table,
            "ou_table": ou_table,
        }


# ---------------------------------------------------------------------------
# 3. Causal Rolling Feature Tracker + Regularized Softmax ML Model
# ---------------------------------------------------------------------------
FEATURE_NAMES = [
    "elo_diff",
    "form5_ppg_diff",
    "venue_ppg_diff",
    "gd5_diff",
    "gf5_diff",
    "ga5_diff",
    "sot_ratio_diff",
    "rest_days_diff",
]

FEATURE_LABELS_ZH = {
    "elo_diff": "Elo 戰力差",
    "form5_ppg_diff": "近5場搶分差",
    "venue_ppg_diff": "主客場績效差",
    "gd5_diff": "近5場淨勝球差",
    "gf5_diff": "近5場火力差",
    "ga5_diff": "近5場失球差",
    "sot_ratio_diff": "射正壓制力差",
    "rest_days_diff": "體能休息天數差",
}


class TeamStateTracker:
    """Maintains strictly causal pre-match rolling match history per team."""

    def __init__(self):
        self.all_matches: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.home_matches: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.away_matches: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.h2h: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        self.last_date: dict[str, pd.Timestamp] = {}

    @staticmethod
    def _rolling_stats(records: list[dict[str, Any]], window: int = 5) -> dict[str, float]:
        recent = records[-window:]
        if not recent:
            return {
                "n": 0,
                "ppg": 1.35,
                "gf": 1.35,
                "ga": 1.35,
                "gd": 0.0,
                "sot_ratio": 0.50,
                "o25_rate": 0.50,
                "btts_rate": 0.50,
                "win_rate": 0.35,
                "cf": None,
                "ca": None,
                "co95_rate": None,
                "co105_rate": None,
                "ht_gf": None,
                "ht_ga": None,
                "ht_o05_rate": None,
                "ht_o15_rate": None,
                "ht_goal_share": None,
            }
        n = len(recent)
        pts = sum(r["pts"] for r in recent)
        gf = sum(r["gf"] for r in recent)
        ga = sum(r["ga"] for r in recent)
        sot_for = sum(r["sot_for"] for r in recent if r["sot_for"] is not None)
        sot_ag = sum(r["sot_ag"] for r in recent if r["sot_ag"] is not None)
        sot_tot = sot_for + sot_ag
        sot_ratio = (sot_for / sot_tot) if sot_tot > 0 else 0.50
        o25 = sum(1 for r in recent if (r["gf"] + r["ga"]) >= 3)
        btts = sum(1 for r in recent if r["gf"] >= 1 and r["ga"] >= 1)
        wins = sum(1 for r in recent if r["res"] == "W")

        c_recs = [r for r in recent if r.get("c_for") is not None and r.get("c_ag") is not None]
        if c_recs:
            cn = len(c_recs)
            cf_avg = sum(r["c_for"] for r in c_recs) / cn
            ca_avg = sum(r["c_ag"] for r in c_recs) / cn
            co95 = sum(1 for r in c_recs if (r["c_for"] + r["c_ag"]) >= 10) / cn
            co105 = sum(1 for r in c_recs if (r["c_for"] + r["c_ag"]) >= 11) / cn
        else:
            cf_avg = ca_avg = co95 = co105 = None

        ht_recs = [r for r in recent if r.get("ht_gf") is not None and r.get("ht_ga") is not None]
        if ht_recs:
            hn = len(ht_recs)
            ht_gf_sum = sum(r["ht_gf"] for r in ht_recs)
            ht_ga_sum = sum(r["ht_ga"] for r in ht_recs)
            ft_gf_sum_ht = sum(r["gf"] for r in ht_recs)
            ht_gf_avg = ht_gf_sum / hn
            ht_ga_avg = ht_ga_sum / hn
            ht_o05 = sum(1 for r in ht_recs if (r["ht_gf"] + r["ht_ga"]) >= 1) / hn
            ht_o15 = sum(1 for r in ht_recs if (r["ht_gf"] + r["ht_ga"]) >= 2) / hn
            ht_share = (ht_gf_sum / ft_gf_sum_ht) if ft_gf_sum_ht > 0 else 0.44
        else:
            ht_gf_avg = ht_ga_avg = ht_o05 = ht_o15 = ht_share = None

        return {
            "n": n,
            "ppg": pts / n,
            "gf": gf / n,
            "ga": ga / n,
            "gd": (gf - ga) / n,
            "sot_ratio": sot_ratio,
            "o25_rate": o25 / n,
            "btts_rate": btts / n,
            "win_rate": wins / n,
            "cf": cf_avg,
            "ca": ca_avg,
            "co95_rate": co95,
            "co105_rate": co105,
            "ht_gf": ht_gf_avg,
            "ht_ga": ht_ga_avg,
            "ht_o05_rate": ht_o05,
            "ht_o15_rate": ht_o15,
            "ht_goal_share": ht_share,
        }

    def extract_features(
        self,
        home: str,
        away: str,
        elo_home: float,
        elo_away: float,
        match_date: pd.Timestamp | None = None,
    ) -> np.ndarray:
        h5 = self._rolling_stats(self.all_matches[home], 5)
        a5 = self._rolling_stats(self.all_matches[away], 5)
        hv = self._rolling_stats(self.home_matches[home], 6)
        av = self._rolling_stats(self.away_matches[away], 6)

        rest_diff = 0.0
        if match_date is not None:
            h_last = self.last_date.get(home)
            a_last = self.last_date.get(away)
            h_rest = min(14.0, float((match_date - h_last).days)) if h_last is not None else 7.0
            a_rest = min(14.0, float((match_date - a_last).days)) if a_last is not None else 7.0
            rest_diff = (h_rest - a_rest) / 7.0

        return np.array(
            [
                (elo_home - elo_away) / 100.0,
                h5["ppg"] - a5["ppg"],
                hv["ppg"] - av["ppg"],
                h5["gd"] - a5["gd"],
                h5["gf"] - a5["gf"],
                a5["ga"] - h5["ga"],  # positive favors home (away concedes more)
                (h5["sot_ratio"] - a5["sot_ratio"]) * 4.0,
                rest_diff,
            ],
            dtype=float,
        )

    def record_match(self, row: Any) -> None:
        home = row.HomeTeam
        away = row.AwayTeam
        hg = int(row.FTHG)
        ag = int(row.FTAG)
        dt = row.Date
        dt_str = dt.strftime("%Y-%m-%d") if pd.notna(dt) else ""

        hst = getattr(row, "HST", np.nan)
        ast = getattr(row, "AST", np.nan)
        hc = getattr(row, "HC", np.nan)
        ac = getattr(row, "AC", np.nan)
        hthg = getattr(row, "HTHG", np.nan)
        htag = getattr(row, "HTAG", np.nan)
        hst_v = float(hst) if pd.notna(hst) else None
        ast_v = float(ast) if pd.notna(ast) else None
        hc_v = float(hc) if pd.notna(hc) else None
        ac_v = float(ac) if pd.notna(ac) else None
        hthg_v = int(hthg) if pd.notna(hthg) else None
        htag_v = int(htag) if pd.notna(htag) else None

        if hg > ag:
            h_pts, a_pts, h_res, a_res = 3, 0, "W", "L"
        elif hg < ag:
            h_pts, a_pts, h_res, a_res = 0, 3, "L", "W"
        else:
            h_pts, a_pts, h_res, a_res = 1, 1, "D", "D"

        h_rec = {
            "date": dt_str,
            "opponent": away,
            "venue": "H",
            "gf": hg,
            "ga": ag,
            "ht_gf": hthg_v,
            "ht_ga": htag_v,
            "pts": h_pts,
            "res": h_res,
            "sot_for": hst_v,
            "sot_ag": ast_v,
            "c_for": hc_v,
            "c_ag": ac_v,
        }
        a_rec = {
            "date": dt_str,
            "opponent": home,
            "venue": "A",
            "gf": ag,
            "ga": hg,
            "ht_gf": htag_v,
            "ht_ga": hthg_v,
            "pts": a_pts,
            "res": a_res,
            "sot_for": ast_v,
            "sot_ag": hst_v,
            "c_for": ac_v,
            "c_ag": hc_v,
        }
        self.all_matches[home].append(h_rec)
        self.all_matches[away].append(a_rec)
        self.home_matches[home].append(h_rec)
        self.away_matches[away].append(a_rec)

        pair = tuple(sorted([home, away]))
        self.h2h[pair].append(
            {
                "date": dt_str,
                "home": home,
                "away": away,
                "hg": hg,
                "ag": ag,
                "ftr": "H" if hg > ag else ("A" if hg < ag else "D"),
            }
        )
        if pd.notna(dt):
            self.last_date[home] = dt
            self.last_date[away] = dt

    def get_team_summary(self, team: str) -> dict[str, Any]:
        s5 = self._rolling_stats(self.all_matches[team], 5)
        s10 = self._rolling_stats(self.all_matches[team], 10)
        sh = self._rolling_stats(self.home_matches[team], 8)
        sa = self._rolling_stats(self.away_matches[team], 8)
        recent5 = self.all_matches[team][-5:]
        return {
            "matches_played": len(self.all_matches[team]),
            "form5": [r["res"] for r in recent5],
            "recent5_matches": list(reversed(recent5)),
            "ppg5": round(s5["ppg"], 2),
            "gf5": round(s5["gf"], 2),
            "ga5": round(s5["ga"], 2),
            "gd5": round(s5["gd"], 2),
            "sot_ratio5": round(s5["sot_ratio"], 3),
            "home_ppg": round(sh["ppg"], 2),
            "away_ppg": round(sa["ppg"], 2),
            "o25_rate10": round(s10["o25_rate"], 3),
            "btts_rate10": round(s10["btts_rate"], 3),
            "cf5": round(s5["cf"], 2) if s5["cf"] is not None else None,
            "ca5": round(s5["ca"], 2) if s5["ca"] is not None else None,
            "co95_rate10": round(s10["co95_rate"], 3) if s10["co95_rate"] is not None else None,
            "co105_rate10": round(s10["co105_rate"], 3) if s10["co105_rate"] is not None else None,
            "ht_gf5": round(s5["ht_gf"], 2) if s5["ht_gf"] is not None else None,
            "ht_ga5": round(s5["ht_ga"], 2) if s5["ht_ga"] is not None else None,
            "ht_o05_rate10": round(s10["ht_o05_rate"], 3) if s10["ht_o05_rate"] is not None else None,
            "ht_o15_rate10": round(s10["ht_o15_rate"], 3) if s10["ht_o15_rate"] is not None else None,
            "ht_goal_share": round(s10["ht_goal_share"], 3) if s10["ht_goal_share"] is not None else None,
        }

    def get_h2h_records(self, home: str, away: str, limit: int = 6) -> list[dict[str, Any]]:
        pair = tuple(sorted([home, away]))
        return list(reversed(self.h2h[pair][-limit:]))


class MultinomialLogReg:
    """L2-regularized 3-class softmax regression (classes: 0=H, 1=D, 2=A) in pure numpy."""

    def __init__(self, l2_reg: float = 0.25, lr: float = 0.08, epochs: int = 350):
        self.l2_reg = l2_reg
        self.lr = lr
        self.epochs = epochs
        self.mean: np.ndarray | None = None
        self.std: np.ndarray | None = None
        self.W: np.ndarray | None = None
        self.b: np.ndarray | None = None
        self.is_fitted: bool = False

    @staticmethod
    def _softmax(logits: np.ndarray) -> np.ndarray:
        shifted = logits - np.max(logits, axis=-1, keepdims=True)
        exps = np.exp(shifted)
        return exps / np.sum(exps, axis=-1, keepdims=True)

    def fit(self, X: np.ndarray, y: np.ndarray) -> "MultinomialLogReg":
        if len(X) < 40:
            self.is_fitted = False
            return self

        self.mean = np.mean(X, axis=0)
        self.std = np.std(X, axis=0)
        self.std[self.std < 1e-6] = 1.0
        Xn = (X - self.mean) / self.std

        n_samples, n_features = Xn.shape
        n_classes = 3
        self.W = np.zeros((n_features, n_classes), dtype=float)
        self.b = np.zeros(n_classes, dtype=float)

        # Time-decay sample weights so recent matches matter slightly more
        sample_w = np.linspace(0.65, 1.35, n_samples)
        sample_w /= np.sum(sample_w)

        Y_oh = np.zeros((n_samples, n_classes), dtype=float)
        Y_oh[np.arange(n_samples), y] = 1.0

        # Adam optimizer for fast, smooth convergence
        mW = np.zeros_like(self.W)
        vW = np.zeros_like(self.W)
        mb = np.zeros_like(self.b)
        vb = np.zeros_like(self.b)
        beta1, beta2, eps = 0.9, 0.999, 1e-8

        for t in range(1, self.epochs + 1):
            probs = self._softmax(Xn @ self.W + self.b)
            diff = (probs - Y_oh) * sample_w[:, None]
            grad_W = Xn.T @ diff + (self.l2_reg / n_samples) * self.W
            grad_b = np.sum(diff, axis=0)

            mW = beta1 * mW + (1 - beta1) * grad_W
            vW = beta2 * vW + (1 - beta2) * (grad_W ** 2)
            mb = beta1 * mb + (1 - beta1) * grad_b
            vb = beta2 * vb + (1 - beta2) * (grad_b ** 2)

            mW_hat = mW / (1 - beta1 ** t)
            vW_hat = vW / (1 - beta2 ** t)
            mb_hat = mb / (1 - beta1 ** t)
            vb_hat = vb / (1 - beta2 ** t)

            self.W -= self.lr * mW_hat / (np.sqrt(vW_hat) + eps)
            self.b -= self.lr * mb_hat / (np.sqrt(vb_hat) + eps)

        self.is_fitted = True
        return self

    def predict_1x2(self, x: np.ndarray) -> dict[str, float]:
        if not self.is_fitted or self.W is None or self.b is None:
            return {"H": 0.44, "D": 0.27, "A": 0.29}
        xn = (x - self.mean) / self.std
        probs = self._softmax(xn @ self.W + self.b)
        return {"H": float(probs[0]), "D": float(probs[1]), "A": float(probs[2])}

    def explain_features(self, x: np.ndarray) -> list[dict[str, Any]]:
        """Explain each feature's net contribution toward Home Win vs Away Win."""
        if not self.is_fitted or self.W is None:
            return []
        xn = (x - self.mean) / self.std
        # Contribution to Home-vs-Away logit margin
        margin_w = self.W[:, 0] - self.W[:, 2]
        contribs = xn * margin_w
        items = []
        for idx, name in enumerate(FEATURE_NAMES):
            items.append(
                {
                    "feature": name,
                    "label": FEATURE_LABELS_ZH.get(name, name),
                    "impact": round(float(contribs[idx]), 3),
                }
            )
        items.sort(key=lambda d: abs(d["impact"]), reverse=True)
        return items


# ---------------------------------------------------------------------------
# 4. Explainable Rule-Based Scoring Engine
# ---------------------------------------------------------------------------
def blend_market_eval(
    ev_obj: dict[str, Any],
    book_odds: float | None,
    fair_market_prob: float | None,
    model_weight: float = 0.50,
) -> dict[str, Any]:
    """Blend pure statistical model probability with de-vigged market implied probability (50/50)."""
    out = dict(ev_obj)
    raw_p = float(ev_obj["eff_prob"])
    out["raw_model_prob"] = round(raw_p, 4)

    if fair_market_prob is None or book_odds is None or book_odds <= 1.0:
        out["blended"] = False
        return out

    blended_p = _clamp(model_weight * raw_p + (1.0 - model_weight) * float(fair_market_prob), 0.01, 0.99)
    p_push = float(ev_obj.get("p_push", 0.0))
    active_mass = max(0.05, 1.0 - p_push)
    blended_ev = active_mass * (blended_p * float(book_odds) - 1.0)
    blended_fair = 1.0 / blended_p

    kelly_pct = 0.0
    if blended_ev > 0:
        stake_f, _, _ = calc_risk_adjusted_kelly_from_ev(ev=blended_ev, odds=book_odds)
        kelly_pct = stake_f * 100.0

    out["eff_prob"] = round(blended_p, 4)
    out["fair_odds"] = round(blended_fair, 2)
    out["ev"] = round(blended_ev, 4)
    out["kelly_pct"] = round(kelly_pct, 2)
    out["blended"] = True
    return out


def check_contrarian_filter(
    best_bet: dict[str, Any] | None,
    submodels: dict[str, dict[str, float]],
    xg_total: float,
    odds_o: float | None = None,
    odds_u: float | None = None,
    odds_h: float | None = None,
    odds_a: float | None = None,
) -> dict[str, Any]:
    """Check if the recommended pick goes against a strong bookmaker favorite (Contrarian Filter).

    When going against a low-odds bookmaker direction, check if all 3 submodels (Dixon-Coles, Elo, ML)
    agree AND expected total goals <= 2.4. If there is disagreement OR xg_total > 2.4, flag as
    '⚠️ 逆向高波動（僅宜單場）' and exclude from Parlay Safe list.
    """
    # Check 3-submodel 1X2 consensus
    top_p = max(("H", "D", "A"), key=lambda k: submodels["poisson"][k])
    top_e = max(("H", "D", "A"), key=lambda k: submodels["elo"][k])
    top_m = max(("H", "D", "A"), key=lambda k: submodels["ml"][k])
    submodels_unanimous = (top_p == top_e == top_m)

    if not best_bet:
        return {
            "is_contrarian": False,
            "is_volatile": False,
            "parlay_safe": submodels_unanimous,
            "submodels_unanimous": submodels_unanimous,
            "reason": "",
        }

    mtype = best_bet.get("market", "")
    sel = best_bet.get("selection", "")
    imp_p = best_bet.get("implied_prob")
    is_contrarian = False
    reasons: list[str] = []

    if mtype == "OU":
        # Contrarian if backing Under while bookmaker favors Over (low odds < 1.85 / implied < 0.48), or vice versa
        if sel == "U_GL" and ((odds_o is not None and odds_o < 1.85) or (imp_p is not None and imp_p < 0.46)):
            is_contrarian = True
            reasons.append("逆莊家低水大球")
        elif sel == "O_GL" and ((odds_u is not None and odds_u < 1.85) or (imp_p is not None and imp_p < 0.46)):
            is_contrarian = True
            reasons.append("逆莊家低水小球")
    elif mtype == "1X2":
        if sel == "H" and odds_a is not None and odds_a < 1.85:
            is_contrarian = True
            reasons.append("逆莊家客勝低水")
        elif sel == "A" and odds_h is not None and odds_h < 1.85:
            is_contrarian = True
            reasons.append("逆莊家主勝低水")
        elif sel == "D" and ((odds_h is not None and odds_h < 1.75) or (odds_a is not None and odds_a < 1.75)):
            is_contrarian = True
            reasons.append("逆莊家低水強隊買和")
    elif mtype == "AH":
        if imp_p is not None and imp_p < 0.46:
            is_contrarian = True
            reasons.append("逆讓球盤低水方向")

    is_volatile = False
    if is_contrarian:
        if not submodels_unanimous:
            is_volatile = True
            reasons.append("三子模型存在分歧")
        if xg_total > 2.4:
            is_volatile = True
            reasons.append(f"預期總入球 {xg_total:.2f} > 2.4")

    parlay_safe = not is_volatile
    return {
        "is_contrarian": is_contrarian,
        "is_volatile": is_volatile,
        "parlay_safe": parlay_safe,
        "submodels_unanimous": submodels_unanimous,
        "reason": "；".join(reasons),
    }


def evaluate_rules(
    home: str,
    away: str,
    tracker: TeamStateTracker,
    elo: EloRatingSystem,
    poisson_res: dict[str, Any],
    best_ev: float | None = None,
    corner_res: dict[str, Any] | None = None,
    contrarian_info: dict[str, Any] | None = None,
    best_bet: dict[str, Any] | None = None,
    match_risk: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute interpretable 0-100 rule scores and Chinese insight tags."""
    hs = tracker.get_team_summary(home)
    as_ = tracker.get_team_summary(away)
    elo_h = elo.get(home)
    elo_a = elo.get(away)
    h2h_list = tracker.get_h2h_records(home, away, limit=6)

    # Dimension scores centered at 50 (0 = strongly favors Away, 100 = strongly favors Home)
    form_score = _clamp(50.0 + (hs["ppg5"] - as_["ppg5"]) * 18.0, 5, 95)
    venue_score = _clamp(50.0 + (hs["home_ppg"] - as_["away_ppg"]) * 16.0, 5, 95)
    shot_score = _clamp(50.0 + (hs["sot_ratio5"] - as_["sot_ratio5"]) * 110.0, 5, 95)
    elo_score = _clamp(50.0 + ((elo_h + 45.0) - elo_a) * 0.14, 5, 95)

    h2h_wins_h = sum(
        1
        for r in h2h_list
        if (r["home"] == home and r["ftr"] == "H") or (r["away"] == home and r["ftr"] == "A")
    )
    h2h_wins_a = sum(
        1
        for r in h2h_list
        if (r["home"] == away and r["ftr"] == "H") or (r["away"] == away and r["ftr"] == "A")
    )
    h2h_n = len(h2h_list)
    h2h_score = _clamp(50.0 + ((h2h_wins_h - h2h_wins_a) / max(1, h2h_n)) * 35.0, 15, 85) if h2h_n > 0 else 50.0

    # Weighted Home Advantage Rule Score (0..100)
    home_composite = (
        0.26 * form_score
        + 0.24 * venue_score
        + 0.20 * shot_score
        + 0.22 * elo_score
        + 0.08 * h2h_score
    )
    away_composite = 100.0 - home_composite

    # Signal Clarity Score (0..100): how strong/clear the edge + market value is
    edge_clarity = abs(home_composite - 50.0) * 1.4  # 0..63
    ev_bonus = _clamp((best_ev or 0.0) * 260.0, 0.0, 35.0) if (best_ev and best_ev > 0) else 0.0
    signal_score = int(round(_clamp(25.0 + edge_clarity + ev_bonus, 10, 99)))

    tags: list[dict[str, str]] = []
    if hs["home_ppg"] >= 2.0:
        tags.append({"text": "主場強勢", "tone": "emerald"})
    if as_["away_ppg"] >= 1.8:
        tags.append({"text": "客戰硬淨", "tone": "sky"})
    if hs["ppg5"] >= 2.2:
        tags.append({"text": "主隊近況火熱", "tone": "emerald"})
    elif hs["ppg5"] <= 0.8:
        tags.append({"text": "主隊近況低迷", "tone": "rose"})
    if as_["ppg5"] >= 2.2:
        tags.append({"text": "客隊近況火熱", "tone": "sky"})
    elif as_["ppg5"] <= 0.8:
        tags.append({"text": "客隊近況低迷", "tone": "amber"})

    if hs["sot_ratio5"] - as_["sot_ratio5"] >= 0.12:
        tags.append({"text": "主隊射正壓制", "tone": "emerald"})
    elif as_["sot_ratio5"] - hs["sot_ratio5"] >= 0.12:
        tags.append({"text": "客隊射正壓制", "tone": "sky"})

    if poisson_res["over_25"] >= 0.60:
        tags.append({"text": "大球格局 (O2.5)", "tone": "amber"})
    elif poisson_res["under_25"] >= 0.58:
        tags.append({"text": "小球傾向 (U2.5)", "tone": "slate"})

    if poisson_res["btts_yes"] >= 0.60:
        tags.append({"text": "雙方易入球", "tone": "amber"})

    if h2h_n >= 3 and h2h_wins_h >= h2h_wins_a + 2:
        tags.append({"text": "主隊對賽剋星", "tone": "emerald"})
    elif h2h_n >= 3 and h2h_wins_a >= h2h_wins_h + 2:
        tags.append({"text": "客隊對賽佔優", "tone": "sky"})

    has_longshot_warn = bool(best_bet and best_bet.get("high_odds_draw_or_longshot_warning"))
    has_hi_vol_warn = bool(best_bet and best_bet.get("high_volatility_warning"))
    is_parlay_anchor = bool(contrarian_info and contrarian_info.get("is_parlay_anchor"))

    if has_longshot_warn:
        tags.insert(0, {"text": "⚠️ 高賠和局／冷門EV覆核", "tone": "rose"})
    elif contrarian_info and contrarian_info.get("is_volatile"):
        tags.insert(0, {"text": "⚠️ 逆向高波動（僅宜單場）", "tone": "rose"})
    elif has_hi_vol_warn:
        tags.insert(0, {"text": "⚠️ 高波幅冷門訊號", "tone": "amber"})
    elif best_ev is not None and best_ev >= 0.05:
        tags.append({"text": f"高價值 EV +{best_ev * 100:.1f}%", "tone": "gold"})
    elif best_ev is not None and best_ev >= 0.02:
        tags.append({"text": f"正期望值 +{best_ev * 100:.1f}%", "tone": "emerald"})

    if is_parlay_anchor:
        tags.append({"text": "🛡️ 過關穩膽", "tone": "emerald"})

    if match_risk and match_risk.get("cup_or_mismatch_warning"):
        if match_risk.get("is_cup") and match_risk.get("is_mismatch"):
            tags.insert(0, {"text": "🏆 盃賽輪換＋強弱懸殊", "tone": "amber"})
        elif match_risk.get("is_cup"):
            tags.insert(0, {"text": "🏆 盃賽留意輪換／陣容深度", "tone": "amber"})
        else:
            tags.insert(0, {"text": "⚠️ 強弱懸殊防高估守和", "tone": "amber"})

    if corner_res and corner_res.get("available"):
        if corner_res["exp_total"] >= 10.7:
            tags.append({"text": f"角球大傾向 ({corner_res['exp_total']})", "tone": "amber"})
        elif corner_res["exp_total"] <= 8.8:
            tags.append({"text": f"角球細傾向 ({corner_res['exp_total']})", "tone": "slate"})

    return {
        "home_rule_score": round(home_composite, 1),
        "away_rule_score": round(away_composite, 1),
        "signal_score": signal_score,
        "dimensions": [
            {"name": "近5場狀態", "score": round(form_score, 1)},
            {"name": "主客場績效", "score": round(venue_score, 1)},
            {"name": "射正壓制力", "score": round(shot_score, 1)},
            {"name": "Elo 戰力差", "score": round(elo_score, 1)},
            {"name": "對賽往績", "score": round(h2h_score, 1)},
        ],
        "tags": tags[:6],
    }


# ---------------------------------------------------------------------------
# 5. Full League Analyzer (Ensemble + Value Bet Calculator + Rankings)
# ---------------------------------------------------------------------------
class LeagueAnalyzer:
    def __init__(self, league: str, df: pd.DataFrame, weights: dict[str, float] | None = None):
        self.league = league
        self.df = df.sort_values(["Date", "HomeTeam"]).reset_index(drop=True)
        self.weights = weights or dict(DEFAULT_MODEL_WEIGHTS)
        self.elo = EloRatingSystem()
        self.poisson = DixonColesPoisson()
        self.corners = CornerNegBinModel()
        self.halftime = HalfTimePoissonModel()
        self.tracker = TeamStateTracker()
        self.ml = MultinomialLogReg()
        self.teams: list[str] = []
        self._fit_all()

    def _fit_all(self) -> None:
        if self.df.empty:
            return
        self.teams = sorted(
            set(self.df["HomeTeam"].unique()) | set(self.df["AwayTeam"].unique())
        )

        # Chronological pass to build Elo, Tracker, and causal ML training set
        X_rows: list[np.ndarray] = []
        y_rows: list[int] = []
        label_map = {"H": 0, "D": 1, "A": 2}

        for idx, row in enumerate(self.df.itertuples(index=False)):
            elo_h = self.elo.get(row.HomeTeam)
            elo_a = self.elo.get(row.AwayTeam)

            # Skip earliest warmup matches per league so rolling features stabilize
            if idx >= 30 and row.FTR in label_map:
                feat = self.tracker.extract_features(
                    row.HomeTeam, row.AwayTeam, elo_h, elo_a, row.Date
                )
                X_rows.append(feat)
                y_rows.append(label_map[row.FTR])

            dt_str = row.Date.strftime("%Y-%m-%d") if pd.notna(row.Date) else ""
            self.elo.update(
                row.HomeTeam,
                row.AwayTeam,
                int(row.FTHG),
                int(row.FTAG),
                date_str=dt_str,
                season=str(getattr(row, "Season", "")),
            )
            self.tracker.record_match(row)

        if X_rows:
            self.ml.fit(np.vstack(X_rows), np.array(y_rows, dtype=int))

        # Fit time-decayed Dixon-Coles Poisson, Corner, and Half-Time models on full historical dataset
        self.poisson.fit(self.df)
        self.corners.fit(self.df)
        self.halftime.fit(self.df)

    def analyze_match(
        self,
        home: str,
        away: str,
        odds_h: float | None = None,
        odds_d: float | None = None,
        odds_a: float | None = None,
        odds_o25: float | None = None,
        odds_u25: float | None = None,
        ou_line: float | None = None,
        ah_line: float | None = None,
        odds_ahh: float | None = None,
        odds_aha: float | None = None,
        corner_line: float | None = None,
        odds_co: float | None = None,
        odds_cu: float | None = None,
        odds_ht_h: float | None = None,
        odds_ht_d: float | None = None,
        odds_ht_a: float | None = None,
        ht_ou_line: float | None = None,
        odds_ht_o: float | None = None,
        odds_ht_u: float | None = None,
        match_date: str | None = None,
    ) -> dict[str, Any]:
        dt_ts = pd.to_datetime(match_date, errors="coerce") if match_date else pd.Timestamp.now()
        if pd.isna(dt_ts):
            dt_ts = pd.Timestamp.now()

        elo_h = self.elo.get(home)
        elo_a = self.elo.get(away)
        home_summary = self.tracker.get_team_summary(home)
        away_summary = self.tracker.get_team_summary(away)

        p_elo = self.elo.predict_1x2(home, away)
        poisson_res = self.poisson.predict(home, away, home_recent=home_summary, away_recent=away_summary)
        p_poi = poisson_res["probs"]

        feat = self.tracker.extract_features(home, away, elo_h, elo_a, dt_ts)
        p_ml = self.ml.predict_1x2(feat)
        ml_explain = self.ml.explain_features(feat)

        w_p = self.weights.get("poisson", 0.45)
        w_e = self.weights.get("elo", 0.25)
        w_m = self.weights.get("ml", 0.30) if self.ml.is_fitted else 0.0
        w_tot = max(1e-6, w_p + w_e + w_m)

        ens = {
            k: (w_p * p_poi[k] + w_e * p_elo[k] + w_m * p_ml[k]) / w_tot
            for k in ("H", "D", "A")
        }

        # Market / Value Bet evaluation
        fair_1x2 = devig_odds([odds_h, odds_d, odds_a])
        fair_ou = devig_odds([odds_o25, odds_u25])

        home_zh = to_zh(home)
        away_zh = to_zh(away)
        raw_mat = poisson_res["raw_matrix"]
        active_ou_line = float(ou_line) if ou_line is not None else 2.5
        # Flexible Over/Under Goals with 50% Model + 50% De-Vigged Market Blending
        raw_ou_o = eval_over_under_matrix(raw_mat, active_ou_line, side="O", odds=odds_o25)
        raw_ou_u = eval_over_under_matrix(raw_mat, active_ou_line, side="U", odds=odds_u25)
        ou_o_eval = blend_market_eval(raw_ou_o, odds_o25, fair_ou[0], model_weight=0.50)
        ou_u_eval = blend_market_eval(raw_ou_u, odds_u25, fair_ou[1], model_weight=0.50)
        ou_lbl = format_ou_zh(active_ou_line)

        markets: list[dict[str, Any]] = []
        market_defs = [
            ("1X2", "H", f"主勝 ({home_zh})", ens["H"], odds_h, fair_1x2[0]),
            ("1X2", "D", "和局 (Draw)", ens["D"], odds_d, fair_1x2[1]),
            ("1X2", "A", f"客勝 ({away_zh})", ens["A"], odds_a, fair_1x2[2]),
        ]
        for mtype, code, label, prob, odd, fair_p in market_defs:
            ev = (prob * odd - 1.0) if (odd is not None and odd > 1.0) else None
            edge = (prob - fair_p) if (fair_p is not None) else None
            kelly = (
                calc_kelly(
                    prob,
                    odd,
                    fraction=DEFAULT_SETTINGS["kelly_fraction"],
                    max_pct=DEFAULT_SETTINGS["max_stake_pct"],
                )
                if (odd is not None and odd > 1.0)
                else 0.0
            )
            markets.append(
                {
                    "market": mtype,
                    "selection": code,
                    "label": label,
                    "model_prob": round(prob, 4),
                    "fair_odds": round(1.0 / max(prob, 0.01), 2),
                    "book_odds": round(odd, 2) if odd else None,
                    "implied_prob": round(fair_p, 4) if fair_p else None,
                    "ev": round(ev, 4) if ev is not None else None,
                    "edge": round(edge, 4) if edge is not None else None,
                    "kelly_pct": round(kelly * 100.0, 2),
                }
            )

        # Flexible Over/Under Goals (50% Model + 50% Market Blended when odds provided)
        for code, lbl, ev_obj, book_o, fair_p in [
            ("O_GL", f"大球 > {ou_lbl}", ou_o_eval, odds_o25, fair_ou[0]),
            ("U_GL", f"小球 < {ou_lbl}", ou_u_eval, odds_u25, fair_ou[1]),
        ]:
            markets.append(
                {
                    "market": "OU",
                    "selection": code,
                    "label": lbl,
                    "model_prob": ev_obj["eff_prob"],
                    "raw_model_prob": ev_obj.get("raw_model_prob", ev_obj["eff_prob"]),
                    "market_blended": bool(ev_obj.get("blended", False)),
                    "fair_odds": ev_obj["fair_odds"],
                    "book_odds": round(book_o, 2) if book_o else None,
                    "implied_prob": round(fair_p, 4) if fair_p else None,
                    "ev": ev_obj["ev"],
                    "edge": round(ev_obj["eff_prob"] - fair_p, 4) if fair_p is not None else None,
                    "kelly_pct": ev_obj["kelly_pct"],
                }
            )

        # Evaluate Asian Handicap (use provided bookmaker line, else recommended balanced line)
        active_ah_line = ah_line if ah_line is not None else poisson_res["ah_recommended_line"]
        ah_h_eval = eval_asian_handicap(raw_mat, active_ah_line, side="H", odds=odds_ahh)
        ah_a_eval = eval_asian_handicap(raw_mat, active_ah_line, side="A", odds=odds_aha)
        fair_ah = devig_odds([odds_ahh, odds_aha])

        for side_code, team_zh_lbl, ev_obj, book_o, fair_p in [
            ("AH_H", f"讓球主 ({home_zh} {ah_h_eval['line_zh']})", ah_h_eval, odds_ahh, fair_ah[0]),
            ("AH_A", f"讓球客 ({away_zh} {ah_a_eval['line_zh']})", ah_a_eval, odds_aha, fair_ah[1]),
        ]:
            markets.append(
                {
                    "market": "AH",
                    "selection": side_code,
                    "label": team_zh_lbl,
                    "model_prob": ev_obj["eff_prob"],
                    "fair_odds": ev_obj["fair_odds"],
                    "book_odds": round(book_o, 2) if book_o else None,
                    "implied_prob": round(fair_p, 4) if fair_p else None,
                    "ev": ev_obj["ev"],
                    "edge": round(ev_obj["eff_prob"] - fair_p, 4) if fair_p is not None else None,
                    "kelly_pct": ev_obj["kelly_pct"],
                    "ah_detail": ev_obj,
                }
            )

        # Corner analysis (Big 4 European leagues with HC/AC)
        corner_res = self.corners.predict(
            home, away, corner_line=corner_line, odds_co=odds_co, odds_cu=odds_cu
        )
        if corner_res and (odds_co or odds_cu):
            fair_c = devig_odds([odds_co, odds_cu])
            for code, lbl, ev_obj, book_o, fair_p in [
                ("C_O", f"角球大 > {corner_res['line_zh']}", corner_res["over_eval"], odds_co, fair_c[0]),
                ("C_U", f"角球細 < {corner_res['line_zh']}", corner_res["under_eval"], odds_cu, fair_c[1]),
            ]:
                markets.append(
                    {
                        "market": "CORNER",
                        "selection": code,
                        "label": lbl,
                        "model_prob": ev_obj["eff_prob"],
                        "fair_odds": ev_obj["fair_odds"],
                        "book_odds": round(book_o, 2) if book_o else None,
                        "implied_prob": round(fair_p, 4) if fair_p else None,
                        "ev": ev_obj["ev"],
                        "edge": round(ev_obj["eff_prob"] - fair_p, 4) if fair_p is not None else None,
                        "kelly_pct": ev_obj["kelly_pct"],
                    }
                )

        # Assess match-level cup rotation & Elo/xG mismatch risk
        match_risk = assess_match_risk(
            league=self.league,
            elo_h=elo_h,
            elo_a=elo_a,
            xg_home=poisson_res["xg_home"],
            xg_away=poisson_res["xg_away"],
        )

        # Enrich every market with EV inflation guardrails, draw odds range check, and discounted Kelly
        markets = [enrich_market_risk(m, match_risk=match_risk) for m in markets]

        best_bet, flagged_longshot_bet = select_best_value_bet(markets)
        best_ev = best_bet["ev"] if best_bet else None

        # Determine confidence grade (protect against extreme-EV longshot/draw inflation)
        if best_bet and best_bet.get("high_odds_draw_or_longshot_warning"):
            grade = "C"
        elif best_ev is not None and best_ev >= 0.08:
            grade = "S"
        elif best_ev is not None and best_ev >= 0.04:
            grade = "A"
        elif best_ev is not None and best_ev >= 0.015:
            grade = "B"
        else:
            grade = "C"

        submodels_dict = {
            "poisson": {k: round(v, 4) for k, v in p_poi.items()},
            "elo": {k: round(v, 4) for k, v in p_elo.items()},
            "ml": {k: round(v, 4) for k, v in p_ml.items()},
        }
        xg_total = round(poisson_res["xg_home"] + poisson_res["xg_away"], 2)
        contrarian = check_contrarian_filter(
            best_bet=best_bet,
            submodels=submodels_dict,
            xg_total=xg_total,
            odds_o=odds_o25,
            odds_u=odds_u25,
            odds_h=odds_h,
            odds_a=odds_a,
        )

        # Strictly evaluate Parlay Anchor eligibility (high win prob >=55%, non-volatile, non-draw/longshot, EV >= +6%)
        parlay_eval = evaluate_parlay_anchor(best_bet=best_bet, contrarian_info=contrarian)
        is_parlay_anchor = bool(parlay_eval["is_parlay_anchor"])
        contrarian["is_parlay_anchor"] = is_parlay_anchor
        contrarian["parlay_safe"] = is_parlay_anchor
        contrarian["parlay_anchor_reject_reasons"] = parlay_eval["reject_reasons"]
        if best_bet is not None:
            best_bet["is_parlay_anchor"] = is_parlay_anchor

        # Downgrade confidence grade if contrarian/volatile or high-volatility longshot
        if (contrarian["is_volatile"] or (best_bet and best_bet.get("high_volatility_warning"))) and grade in ("S", "A"):
            grade = "B"

        # Top statistical pick even when odds are absent
        top_1x2_key = max(("H", "D", "A"), key=lambda k: ens[k])
        top_1x2_label = {"H": f"主勝 {home_zh}", "D": "和局", "A": f"客勝 {away_zh}"}[top_1x2_key]

        rules = evaluate_rules(
            home,
            away,
            self.tracker,
            self.elo,
            poisson_res,
            best_ev=best_ev,
            corner_res=corner_res,
            contrarian_info=contrarian,
            best_bet=best_bet,
            match_risk=match_risk,
        )

        # Half-Time Dixon-Coles model (standalone HT 1X2 FHA + HT O/U FHL, does NOT displace full-time Parlay Anchor)
        halftime_res = self.halftime.predict(
            home=home,
            away=away,
            ft_xg_home=poisson_res["xg_home"],
            ft_xg_away=poisson_res["xg_away"],
            home_recent=home_summary,
            away_recent=away_summary,
            ht_ou_line=ht_ou_line,
            odds_ht_h=odds_ht_h,
            odds_ht_d=odds_ht_d,
            odds_ht_a=odds_ht_a,
            odds_ht_o=odds_ht_o,
            odds_ht_u=odds_ht_u,
            match_risk=match_risk,
        )

        # Effective Over/Under 2.5 headline probabilities (market-blended if 2.5 odds provided)
        blended_o25 = ou_o_eval["eff_prob"] if (abs(active_ou_line - 2.5) < 0.01 and ou_o_eval.get("blended")) else poisson_res["over_25"]
        blended_u25 = ou_u_eval["eff_prob"] if (abs(active_ou_line - 2.5) < 0.01 and ou_u_eval.get("blended")) else poisson_res["under_25"]

        return {
            "league": self.league,
            "home_team": home,
            "away_team": away,
            "elo": {
                "home": round(elo_h, 1),
                "away": round(elo_a, 1),
                "diff": round(elo_h - elo_a, 1),
            },
            "ensemble": {k: round(v, 4) for k, v in ens.items()},
            "submodels": submodels_dict,
            "goals": {
                "xg_home": poisson_res["xg_home"],
                "xg_away": poisson_res["xg_away"],
                "xg_total": xg_total,
                "over_15": poisson_res["over_15"],
                "over_25": blended_o25,
                "under_25": blended_u25,
                "raw_over_25": poisson_res["over_25"],
                "raw_under_25": poisson_res["under_25"],
                "ou_blended": bool(ou_o_eval.get("blended", False)),
                "over_35": poisson_res["over_35"],
                "btts_yes": poisson_res["btts_yes"],
                "btts_no": poisson_res["btts_no"],
                "top_scores": poisson_res["top_scores"],
                "score_matrix": poisson_res["score_matrix"],
                "ou_line": active_ou_line,
                "ou_table": poisson_res["ou_table"],
            },
            "contrarian": contrarian,
            "match_risk": match_risk,
            "is_parlay_anchor": is_parlay_anchor,
            "high_odds_draw_or_longshot_warning": bool(
                best_bet and best_bet.get("high_odds_draw_or_longshot_warning")
            ),
            "flagged_longshot_bet": flagged_longshot_bet,
            "corners": corner_res,
            "halftime": halftime_res,
            "markets": markets,
            "asian_handicap": {
                "line": active_ah_line,
                "line_zh": format_ah_zh(active_ah_line),
                "has_book_line": ah_line is not None,
                "recommended_line": poisson_res["ah_recommended_line"],
                "home_eval": ah_h_eval,
                "away_eval": ah_a_eval,
                "lines_table": poisson_res["ah_table"],
            },
            "best_value_bet": best_bet,
            "top_pick": {
                "selection": top_1x2_key,
                "label": top_1x2_label,
                "prob": round(ens[top_1x2_key], 4),
            },
            "grade": grade,
            "rules": rules,
            "ml_explain": ml_explain,
            "home_stats": home_summary,
            "away_stats": away_summary,
            "h2h": self.tracker.get_h2h_records(home, away, limit=6),
        }

    def get_team_rankings(self) -> list[dict[str, Any]]:
        """Return sortable league power rankings combining Elo, Poisson, and recent form."""
        rows = []
        # Prefer teams active in latest season (for cups with parent leagues, cap to top 56 active teams to keep mobile snapshot slim)
        if not self.df.empty and "Season" in self.df.columns:
            latest_season = self.df["Season"].iloc[-1]
            recent_df = self.df[self.df["Season"] == latest_season]
            active_teams = sorted(
                set(recent_df["HomeTeam"].unique()) | set(recent_df["AwayTeam"].unique())
            )
        else:
            active_teams = self.teams

        for team in active_teams:
            ts = self.tracker.get_team_summary(team)
            rows.append(
                {
                    "team": team,
                    "elo": round(self.elo.get(team), 1),
                    "attack": round(self.poisson.attack.get(team, 1.0), 3),
                    "defense": round(self.poisson.defense.get(team, 1.0), 3),
                    "form5": ts["form5"],
                    "ppg5": ts["ppg5"],
                    "gf5": ts["gf5"],
                    "ga5": ts["ga5"],
                    "sot_ratio5": ts["sot_ratio5"],
                    "home_ppg": ts["home_ppg"],
                    "away_ppg": ts["away_ppg"],
                    "o25_rate10": ts["o25_rate10"],
                    "btts_rate10": ts["btts_rate10"],
                    "cf5": ts["cf5"],
                    "ca5": ts["ca5"],
                    "co95_rate10": ts["co95_rate10"],
                    "matches_played": ts["matches_played"],
                }
            )
        rows.sort(key=lambda r: r["elo"], reverse=True)
        for i, r in enumerate(rows, start=1):
            r["rank"] = i
        return rows
