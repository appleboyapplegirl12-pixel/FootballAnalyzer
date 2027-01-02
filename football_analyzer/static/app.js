/* Football Quant Analyzer — Dual-Mode (Local Server + Serverless GitHub Pages Mobile PWA) */

let APP_STATUS = null;
let STATIC_SNAPSHOT = null; // Non-null when running in Cloud Static Mode (GitHub Pages)
let TEAM_ZH_MAP = {};
let INIT_PROMISE = null;
let CURRENT_FIXTURES = [];
let RANKINGS_DATA = [];
let RANKINGS_SORT = { key: "elo", asc: false };
let SEARCH_TIMER = null;

function zhTeam(name) {
  if (!name) return "";
  return TEAM_ZH_MAP[name] || name;
}

function zhTeamOption(name) {
  const z = zhTeam(name);
  return z !== name ? `${z} (${name})` : name;
}

function pct(v, digits = 1) {
  if (v === null || v === undefined || Number.isNaN(v)) return "-";
  return `${(v * 100).toFixed(digits)}%`;
}

function signedPct(v, digits = 1) {
  if (v === null || v === undefined || Number.isNaN(v)) return "-";
  const num = v * 100;
  return `${num >= 0 ? "+" : ""}${num.toFixed(digits)}%`;
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

async function ensureReady() {
  if (!INIT_PROMISE) {
    INIT_PROMISE = loadStatus();
  }
  await INIT_PROMISE;
}

function showToast(msg, duration = 3400) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.remove("show"), duration);
}

function switchTab(tab) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tab}`);
  });
  if (tab === "rankings" && RANKINGS_DATA.length === 0) {
    loadRankings();
  }
  if (tab === "analyzer" && document.getElementById("an-home").options.length === 0) {
    loadAnalyzerTeams();
  }
  if (tab === "backtest" && STATIC_SNAPSHOT) {
    runBacktest();
  }
}

async function apiGet(url) {
  const r = await fetch(url);
  return await r.json();
}

async function apiPost(url, body = {}) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return await r.json();
}

/* ---------------- Mode Detection (Live Server vs Static Cloud) ---------------- */
async function detectAndInitMode(bustCache = false) {
  const isLocalHost =
    location.hostname === "127.0.0.1" || location.hostname === "localhost";

  if (isLocalHost) {
    try {
      const r = await fetch("/api/status");
      const ct = r.headers.get("content-type") || "";
      if (r.ok && ct.includes("application/json")) {
        STATIC_SNAPSHOT = null;
        return await r.json();
      }
    } catch (_) {
      // Fallback to static snapshot (e.g. testing dist/ via local http.server)
    }
  }

  // Multi-layer cache bypass (unique query string + reload mode + no-cache headers)
  // ensures mobile Safari/PWA & GitHub Pages CDN always serve fresh post-lineup snapshots
  const cacheBust = `t=${Date.now()}&r=${Math.random().toString(36).slice(2, 8)}`;
  const resp = await fetch(`data/snapshot.json?${cacheBust}`, {
    cache: bustCache ? "reload" : "no-store",
    headers: {
      "Cache-Control": "no-cache, no-store, max-age=0",
      Pragma: "no-cache",
    },
  });
  if (!resp.ok) {
    throw new Error("無法載入雲端數據快照 (data/snapshot.json)");
  }
  STATIC_SNAPSHOT = await resp.json();
  // Strict gender hard-isolation on cloud snapshot sync: drop any fixture whose detected gender
  // conflicts with its league's expected gender (e.g. female match leaking into men's AUS league).
  if (Array.isArray(STATIC_SNAPSHOT?.fixtures)) {
    const beforeCnt = STATIC_SNAPSHOT.fixtures.length;
    STATIC_SNAPSHOT.fixtures = STATIC_SNAPSHOT.fixtures.filter((fx) => {
      const expG = getLeagueExpectedGenderJS(fx?.league);
      const actG = detectFixtureGenderJS(fx);
      return isGenderCompatibleJS(expG, actG);
    });
    const blockedCnt = beforeCnt - STATIC_SNAPSHOT.fixtures.length;
    if (blockedCnt > 0) {
      showToast(`🚫 雲端快照已攔截 ${blockedCnt} 場性別不符賽事（防女足／男足錯配）`, 4200);
    }
  }
  applyStaticModeUI();
  return STATIC_SNAPSHOT.status;
}

function applyStaticModeUI() {
  const btn = document.getElementById("btn-refresh");
  if (btn) {
    btn.innerHTML = `<span>☁️ 重新整理雲端快照</span>`;
  }
  // In static mode, show clear badge in Backtest tab
  const btBtn = document.getElementById("btn-run-bt");
  if (btBtn) {
    btBtn.innerHTML = `<span>📊 檢視預跑 Walk-Forward 回測</span>`;
  }
}

/* ---------------- Client-Side Math Helpers (Static Mobile Odds Simulator) ---------------- */
function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function factorial(n) {
  let r = 1;
  for (let i = 2; i <= n; i++) r *= i;
  return r;
}

function poissonPmf(k, lam) {
  const l = Math.max(0.05, lam);
  return Math.exp(-l) * Math.pow(l, k) / factorial(k);
}

function dcTau(x, y, lam, mu, rho) {
  if (x === 0 && y === 0) return Math.max(0.01, 1 - lam * mu * rho);
  if (x === 0 && y === 1) return Math.max(0.01, 1 + lam * rho);
  if (x === 1 && y === 0) return Math.max(0.01, 1 + mu * rho);
  if (x === 1 && y === 1) return Math.max(0.01, 1 - rho);
  return 1.0;
}

function devigOdds(arr) {
  if (arr.some((o) => !o || o <= 1.0)) return arr.map(() => null);
  const inv = arr.map((o) => 1.0 / o);
  const sum = inv.reduce((a, b) => a + b, 0);
  return sum > 0 ? inv.map((p) => p / sum) : arr.map(() => null);
}

const RISK_DEFAULTS_JS = {
  kelly_fraction: 0.25,
  max_stake_pct: 0.05,
  draw_odds_min: 2.60,
  draw_odds_max: 4.50,
  longshot_odds_threshold: 6.00,
  prob_gap_warning_threshold: 0.08,
  extreme_ev_warning_threshold: 0.50,
  parlay_anchor_min_prob: 0.55,
  parlay_anchor_min_ev: 0.06,
  parlay_anchor_max_odds: 3.20,
  high_odds_kelly_threshold: 5.00,
  high_odds_kelly_discount: 0.50,
  high_odds_max_stake_pct: 0.015,
  extreme_warn_max_stake_pct: 0.010,
  mismatch_elo_gap: 180.0,
  mismatch_xg_gap: 1.10,
};

const DOMESTIC_CUP_CODES_JS = new Set(["FA", "EFL", "COPPA", "CDR", "DFB"]);
const EUROPEAN_CUP_CODES_JS = new Set(["UCL", "UEL"]);

function getRiskSettingsJS() {
  const base = { ...RISK_DEFAULTS_JS, ...(STATIC_SNAPSHOT?.risk_settings || {}) };
  const dMinEl = document.getElementById("filter-draw-min");
  const dMaxEl = document.getElementById("filter-draw-max");
  if (dMinEl && Number.isFinite(Number(dMinEl.value)) && Number(dMinEl.value) > 1.0) {
    base.draw_odds_min = Number(dMinEl.value);
  }
  if (dMaxEl && Number.isFinite(Number(dMaxEl.value)) && Number(dMaxEl.value) >= base.draw_odds_min) {
    base.draw_odds_max = Number(dMaxEl.value);
  }
  return base;
}

function calcRiskAdjustedKellyFromEvJS(ev, odds, fraction = null, maxPct = null, highOddsWarning = false) {
  const cfg = getRiskSettingsJS();
  if (ev === null || ev === undefined || !odds || odds <= 1.0 || ev <= 0) {
    return { stakePct: 0, discounted: false, note: "" };
  }
  const baseFrac = fraction !== null ? fraction : cfg.kelly_fraction;
  const baseCap = maxPct !== null ? maxPct : cfg.max_stake_pct;
  const fullK = ev / (odds - 1.0);
  if (fullK <= 0) return { stakePct: 0, discounted: false, note: "" };

  let discounted = false;
  let effFrac = baseFrac;
  let effCap = baseCap;
  let note = "";

  if (odds >= cfg.high_odds_kelly_threshold) {
    discounted = true;
    effFrac = baseFrac * cfg.high_odds_kelly_discount;
    effCap = Math.min(baseCap, cfg.high_odds_max_stake_pct);
    note = `高賠(@${odds.toFixed(2)}≥${cfg.high_odds_kelly_threshold.toFixed(1)}) ${cfg.high_odds_kelly_discount}x 折減·上限 ${(effCap * 100).toFixed(1)}%`;
  }
  if (highOddsWarning) {
    discounted = true;
    effFrac = Math.min(effFrac, baseFrac * cfg.high_odds_kelly_discount);
    effCap = Math.min(effCap, cfg.extreme_warn_max_stake_pct);
    note = `高波幅警示 ${cfg.high_odds_kelly_discount}x 折減·上限 ${(effCap * 100).toFixed(1)}%`;
  }
  const stake = Math.min(effCap, Math.max(0, fullK * effFrac));
  return { stakePct: stake * 100.0, discounted, note };
}

function calcKellyPct(prob, odds, fraction = 0.25, maxPct = 0.05, highOddsWarning = false) {
  if (!odds || odds <= 1.0 || prob <= 0) return 0;
  const ev = prob * odds - 1.0;
  return calcRiskAdjustedKellyFromEvJS(ev, odds, fraction, maxPct, highOddsWarning).stakePct;
}

function parseOptOdd(val) {
  const n = Number(val);
  return Number.isFinite(n) && n > 1.0 ? n : null;
}

function parseOptLine(val) {
  if (val === null || val === undefined || val === "" || val === "AUTO") return null;
  const n = Number(val);
  return Number.isFinite(n) && n >= -5.0 && n <= 5.0 ? Math.round(n * 4) / 4 : null;
}

const AH_ZH_MAP = {
  "0": "平手 (0)",
  "-0.25": "讓平/半 (-0.25)",
  "0.25": "受讓平/半 (+0.25)",
  "-0.5": "讓半球 (-0.5)",
  "0.5": "受讓半球 (+0.5)",
  "-0.75": "讓半/一 (-0.75)",
  "0.75": "受讓半/一 (+0.75)",
  "-1": "讓一球 (-1)",
  "1": "受讓一球 (+1)",
  "-1.25": "讓一/球半 (-1.25)",
  "1.25": "受讓一/球半 (+1.25)",
  "-1.5": "讓球半 (-1.5)",
  "1.5": "受讓球半 (+1.5)",
  "-1.75": "讓球半/二 (-1.75)",
  "1.75": "受讓球半/二 (+1.75)",
  "-2": "讓兩球 (-2)",
  "2": "受讓兩球 (+2)",
  "-2.25": "讓兩/兩球半 (-2.25)",
  "2.25": "受讓兩/兩球半 (+2.25)",
  "-2.5": "讓兩球半 (-2.5)",
  "2.5": "受讓兩球半 (+2.5)",
};

function formatAhZh(line) {
  let k = Math.round(Number(line) * 4) / 4;
  if (Math.abs(k) < 1e-6) k = 0;
  const s = String(k);
  if (AH_ZH_MAP[s]) return AH_ZH_MAP[s];
  return k < 0 ? `讓 ${Math.abs(k)} (${k})` : `受讓 ${Math.abs(k)} (+${k})`;
}

function ahSettleProfitJS(gd, line, odds) {
  const q = Math.round(Number(line) * 4);
  const h1 = q % 2 !== 0 ? (q - 1) / 4 : q / 4;
  const h2 = q % 2 !== 0 ? (q + 1) / 4 : q / 4;
  const halfRes = (h) => {
    const diff = gd + h;
    if (diff > 1e-6) return odds - 1.0;
    if (diff < -1e-6) return -1.0;
    return 0.0;
  };
  const r1 = halfRes(h1);
  const r2 = halfRes(h2);
  const prof = 0.5 * (r1 + r2);
  let code = "L";
  if (r1 > 0 && r2 > 0) code = "W";
  else if ((r1 > 0 && r2 === 0) || (r2 > 0 && r1 === 0)) code = "HW";
  else if (r1 === 0 && r2 === 0) code = "P";
  else if ((r1 < 0 && r2 === 0) || (r2 < 0 && r1 === 0)) code = "HL";
  return { prof, code };
}

function evalAsianHandicapJS(scoreMatrix, homeLine, side = "H", odds = null) {
  const effLine = side === "H" ? Number(homeLine) : -Number(homeLine);
  let pW = 0, pHW = 0, pP = 0, pHL = 0, pL = 0, ev = 0, totP = 0;
  const useOdds = odds && odds > 1.0 ? Number(odds) : 2.0;

  for (let i = 0; i < scoreMatrix.length; i++) {
    for (let j = 0; j < scoreMatrix[i].length; j++) {
      const p = Number(scoreMatrix[i][j]) || 0;
      if (p <= 0) continue;
      totP += p;
      const gd = side === "H" ? (i - j) : (j - i);
      const { prof, code } = ahSettleProfitJS(gd, effLine, useOdds);
      if (code === "W") pW += p;
      else if (code === "HW") pHW += p;
      else if (code === "P") pP += p;
      else if (code === "HL") pHL += p;
      else pL += p;
      if (odds && odds > 1.0) ev += p * prof;
    }
  }
  const scale = totP > 0 ? 1.0 / totP : 1.0;
  pW *= scale; pHW *= scale; pP *= scale; pHL *= scale; pL *= scale; ev *= scale;

  const winEq = pW + 0.5 * pHW;
  const lossEq = pL + 0.5 * pHL;
  const active = winEq + lossEq;
  const effProb = active > 1e-6 ? winEq / active : 0.5;
  const fairOdds = winEq > 1e-6 ? 1.0 + lossEq / winEq : 99.0;
  const kellyPct = odds && odds > 1.0 && ev > 0
    ? calcRiskAdjustedKellyFromEvJS(ev, odds).stakePct
    : 0;

  return {
    line: Math.round(effLine * 4) / 4,
    line_zh: formatAhZh(effLine),
    eff_prob: Number(effProb.toFixed(4)),
    fair_odds: Number(fairOdds.toFixed(2)),
    p_win: Number(pW.toFixed(4)),
    p_half_win: Number(pHW.toFixed(4)),
    p_push: Number(pP.toFixed(4)),
    p_half_loss: Number(pHL.toFixed(4)),
    p_loss: Number(pL.toFixed(4)),
    ev: odds && odds > 1.0 ? Number(ev.toFixed(4)) : null,
    kelly_pct: Number(kellyPct.toFixed(2)),
  };
}

function buildAhLinesTableJS(scoreMatrix, xgHome, xgAway) {
  const centerQ = clamp(Math.round(-(xgHome - xgAway) * 4) / 4, -2.0, 2.0);
  const table = [];
  for (const step of [-2, -1, 0, 1, 2]) {
    const ln = Math.round((centerQ + step * 0.25) * 4) / 4;
    const eh = evalAsianHandicapJS(scoreMatrix, ln, "H");
    const ea = evalAsianHandicapJS(scoreMatrix, ln, "A");
    table.push({
      home_line: ln,
      home_line_zh: formatAhZh(ln),
      away_line_zh: formatAhZh(-ln),
      home_prob: eh.eff_prob,
      home_fair: eh.fair_odds,
      away_prob: ea.eff_prob,
      away_fair: ea.fair_odds,
      push_prob: eh.p_push,
    });
  }
  return { centerQ, table };
}

function formatOuZh(line) {
  const q = Math.round(Number(line) * 4);
  if (q % 2 !== 0) {
    return `${(q - 1) / 4}/${(q + 1) / 4}`;
  }
  return String(q / 4);
}

function ouSettleProfitJS(total, line, side, odds) {
  const q = Math.round(Number(line) * 4);
  const l1 = q % 2 !== 0 ? (q - 1) / 4 : q / 4;
  const l2 = q % 2 !== 0 ? (q + 1) / 4 : q / 4;
  const halfRes = (ln) => {
    const diff = side === "O" ? (total - ln) : (ln - total);
    if (diff > 1e-6) return odds - 1.0;
    if (diff < -1e-6) return -1.0;
    return 0.0;
  };
  const r1 = halfRes(l1);
  const r2 = halfRes(l2);
  const prof = 0.5 * (r1 + r2);
  let code = "L";
  if (r1 > 0 && r2 > 0) code = "W";
  else if ((r1 > 0 && r2 === 0) || (r2 > 0 && r1 === 0)) code = "HW";
  else if (r1 === 0 && r2 === 0) code = "P";
  else if ((r1 < 0 && r2 === 0) || (r2 < 0 && r1 === 0)) code = "HL";
  return { prof, code };
}

function evalOverUnderJS(scoreMatrix, line, side = "O", odds = null) {
  let pW = 0, pHW = 0, pP = 0, pHL = 0, pL = 0, ev = 0, totP = 0;
  const useOdds = odds && odds > 1.0 ? Number(odds) : 2.0;

  for (let i = 0; i < scoreMatrix.length; i++) {
    for (let j = 0; j < scoreMatrix[i].length; j++) {
      const p = Number(scoreMatrix[i][j]) || 0;
      if (p <= 0) continue;
      totP += p;
      const { prof, code } = ouSettleProfitJS(i + j, line, side, useOdds);
      if (code === "W") pW += p;
      else if (code === "HW") pHW += p;
      else if (code === "P") pP += p;
      else if (code === "HL") pHL += p;
      else pL += p;
      if (odds && odds > 1.0) ev += p * prof;
    }
  }
  const scale = totP > 0 ? 1.0 / totP : 1.0;
  pW *= scale; pHW *= scale; pP *= scale; pHL *= scale; pL *= scale; ev *= scale;

  const winEq = pW + 0.5 * pHW;
  const lossEq = pL + 0.5 * pHL;
  const active = winEq + lossEq;
  const effProb = active > 1e-6 ? winEq / active : 0.5;
  const fairOdds = winEq > 1e-6 ? 1.0 + lossEq / winEq : 99.0;
  const kellyPct = odds && odds > 1.0 && ev > 0
    ? calcRiskAdjustedKellyFromEvJS(ev, odds).stakePct
    : 0;

  return {
    line: Math.round(Number(line) * 4) / 4,
    line_zh: formatOuZh(line),
    eff_prob: Number(effProb.toFixed(4)),
    fair_odds: Number(fairOdds.toFixed(2)),
    p_win: Number(pW.toFixed(4)),
    p_half_win: Number(pHW.toFixed(4)),
    p_push: Number(pP.toFixed(4)),
    p_half_loss: Number(pHL.toFixed(4)),
    p_loss: Number(pL.toFixed(4)),
    ev: odds && odds > 1.0 ? Number(ev.toFixed(4)) : null,
    kelly_pct: Number(kellyPct.toFixed(2)),
  };
}

function buildOuTableJS(scoreMatrix) {
  return [1.5, 1.75, 2.0, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5].map((gl) => {
    const eo = evalOverUnderJS(scoreMatrix, gl, "O");
    const eu = evalOverUnderJS(scoreMatrix, gl, "U");
    return {
      line: gl,
      line_zh: formatOuZh(gl),
      over_prob: eo.eff_prob,
      over_fair: eo.fair_odds,
      under_prob: eu.eff_prob,
      under_fair: eu.fair_odds,
      push_prob: eo.p_push,
    };
  });
}

function logGamma(z) {
  // Lanczos approximation for Negative Binomial PMF
  const g = 7;
  const p = [
    0.99999999999980993, 676.5203681218851, -1259.1392167224028,
    771.32342877765313, -176.61502916214059, 12.507343278686905,
    -0.13857109526572012, 9.9843695780195716e-6, 1.5056327351493116e-7,
  ];
  if (z < 0.5) return Math.log(Math.PI / Math.sin(Math.PI * z)) - logGamma(1 - z);
  z -= 1;
  let x = p[0];
  for (let i = 1; i < g + 2; i++) x += p[i] / (z + i);
  const t = z + g + 0.5;
  return 0.5 * Math.log(2 * Math.PI) + (z + 0.5) * Math.log(t) - t + Math.log(x);
}

function negbinPmfJS(k, mean, r = 12.0) {
  const mu = Math.max(0.2, mean);
  const p = r / (r + mu);
  const lc = logGamma(k + r) - logGamma(r) - logGamma(k + 1);
  return Math.exp(lc + r * Math.log(p) + k * Math.log(1 - p));
}

function predictCornersJS(league, home, away, cornerLine = null, oddsCO = null, oddsCU = null) {
  const model = STATIC_SNAPSHOT?.sim_models?.[league];
  if (!model || !model.corners_available || !model.teams?.[home] || !model.teams?.[away]) {
    return null;
  }
  const ht = model.teams[home];
  const at = model.teams[away];
  const r = model.corner_r || 12.0;
  const muH = clamp(model.avg_home_corners * (ht.cf || 1.0) * (at.ca || 1.0), 2.0, 11.0);
  const muA = clamp(model.avg_away_corners * (at.cf || 1.0) * (ht.ca || 1.0), 1.5, 10.0);
  const muTot = muH + muA;

  const maxC = 18;
  const ph = [];
  const pa = [];
  let sh = 0, sa = 0;
  for (let k = 0; k <= maxC; k++) {
    const vh = negbinPmfJS(k, muH, r);
    const va = negbinPmfJS(k, muA, r);
    ph.push(vh); pa.push(va);
    sh += vh; sa += va;
  }
  const mat = Array.from({ length: maxC + 1 }, () => Array(maxC + 1).fill(0));
  let pHomeMore = 0, pTie = 0, pAwayMore = 0;
  for (let i = 0; i <= maxC; i++) {
    for (let j = 0; j <= maxC; j++) {
      const p = (ph[i] / sh) * (pa[j] / sa);
      mat[i][j] = p;
      if (i > j) pHomeMore += p;
      else if (i === j) pTie += p;
      else pAwayMore += p;
    }
  }

  const linesTable = [7.5, 8.5, 9.5, 10.5, 11.5, 12.5].map((ln) => {
    const eo = evalOverUnderJS(mat, ln, "O");
    const eu = evalOverUnderJS(mat, ln, "U");
    return {
      line: ln,
      line_zh: formatOuZh(ln),
      over_prob: eo.eff_prob,
      over_fair: eo.fair_odds,
      under_prob: eu.eff_prob,
      under_fair: eu.fair_odds,
    };
  });

  const recLine = clamp(Math.round(muTot - 0.5) + 0.5, 7.5, 13.5);
  const activeLine = cornerLine !== null ? Number(cornerLine) : recLine;
  const overEval = evalOverUnderJS(mat, activeLine, "O", oddsCO);
  const underEval = evalOverUnderJS(mat, activeLine, "U", oddsCU);

  return {
    available: true,
    exp_home: Number(muH.toFixed(2)),
    exp_away: Number(muA.toFixed(2)),
    exp_total: Number(muTot.toFixed(2)),
    home_more: Number(pHomeMore.toFixed(4)),
    tie: Number(pTie.toFixed(4)),
    away_more: Number(pAwayMore.toFixed(4)),
    line: activeLine,
    line_zh: formatOuZh(activeLine),
    recommended_line: recLine,
    over_eval: overEval,
    under_eval: underEval,
    lines_table: linesTable,
  };
}

function blendMarketEvalJS(evObj, bookOdds, fairMarketProb, modelWeight = 0.50) {
  const out = { ...evObj, raw_model_prob: evObj.eff_prob, blended: false };
  if (fairMarketProb === null || fairMarketProb === undefined || !bookOdds || bookOdds <= 1.0) {
    return out;
  }
  const blendedP = clamp(modelWeight * evObj.eff_prob + (1.0 - modelWeight) * fairMarketProb, 0.01, 0.99);
  const pPush = Number(evObj.p_push || 0);
  const activeMass = Math.max(0.05, 1.0 - pPush);
  const blendedEv = activeMass * (blendedP * bookOdds - 1.0);
  const blendedFair = 1.0 / blendedP;
  const kellyPct = blendedEv > 0
    ? calcRiskAdjustedKellyFromEvJS(blendedEv, bookOdds).stakePct
    : 0;
  return {
    ...out,
    eff_prob: Number(blendedP.toFixed(4)),
    fair_odds: Number(blendedFair.toFixed(2)),
    ev: Number(blendedEv.toFixed(4)),
    kelly_pct: Number(kellyPct.toFixed(2)),
    blended: true,
  };
}

function checkContrarianFilterJS(bestBet, submodels, xgTotal, oddsO, oddsU, oddsH, oddsA) {
  const topOf = (obj) => ["H", "D", "A"].reduce((a, b) => ((obj?.[b] || 0) > (obj?.[a] || 0) ? b : a), "H");
  const topP = topOf(submodels?.poisson);
  const topE = topOf(submodels?.elo);
  const topM = topOf(submodels?.ml);
  const unanimous = topP === topE && topE === topM;

  if (!bestBet) {
    return { is_contrarian: false, is_volatile: false, parlay_safe: unanimous, submodels_unanimous: unanimous, reason: "" };
  }

  const mtype = bestBet.market || "";
  const sel = bestBet.selection || "";
  const impP = bestBet.implied_prob;
  let isContrarian = false;
  const reasons = [];

  if (mtype === "OU") {
    if (sel === "U_GL" && ((oddsO && oddsO < 1.85) || (impP !== null && impP < 0.46))) {
      isContrarian = true;
      reasons.push("逆莊家低水大球");
    } else if (sel === "O_GL" && ((oddsU && oddsU < 1.85) || (impP !== null && impP < 0.46))) {
      isContrarian = true;
      reasons.push("逆莊家低水小球");
    }
  } else if (mtype === "1X2") {
    if (sel === "H" && oddsA && oddsA < 1.85) {
      isContrarian = true;
      reasons.push("逆莊家客勝低水");
    } else if (sel === "A" && oddsH && oddsH < 1.85) {
      isContrarian = true;
      reasons.push("逆莊家主勝低水");
    } else if (sel === "D" && ((oddsH && oddsH < 1.75) || (oddsA && oddsA < 1.75))) {
      isContrarian = true;
      reasons.push("逆莊家低水強隊買和");
    }
  } else if (mtype === "AH" && impP !== null && impP < 0.46) {
    isContrarian = true;
    reasons.push("逆讓球盤低水方向");
  }

  let isVolatile = false;
  if (isContrarian) {
    if (!unanimous) {
      isVolatile = true;
      reasons.push("三子模型存在分歧");
    }
    if (xgTotal > 2.4) {
      isVolatile = true;
      reasons.push(`預期總入球 ${xgTotal.toFixed(2)} > 2.4`);
    }
  }
  return {
    is_contrarian: isContrarian,
    is_volatile: isVolatile,
    parlay_safe: !isVolatile,
    submodels_unanimous: unanimous,
    reason: reasons.join("；"),
  };
}

function assessMatchRiskJS(league, eloH, eloA, xgHome, xgAway) {
  const cfg = getRiskSettingsJS();
  const isDomesticCup = DOMESTIC_CUP_CODES_JS.has(league);
  const isEuropeanCup = EUROPEAN_CUP_CODES_JS.has(league);
  const isCup = isDomesticCup || isEuropeanCup;
  const eloGap = Math.abs(Number(eloH || 1500) - Number(eloA || 1500));
  const xgGap = Math.abs(Number(xgHome || 0) - Number(xgAway || 0));
  const isMismatch = eloGap >= cfg.mismatch_elo_gap || xgGap >= cfg.mismatch_xg_gap;

  const reasons = [];
  if (isDomesticCup) {
    reasons.push("國內盃賽存在大幅輪換與陣容深度不確定性，慎防聯賽常規模型高估弱隊守和");
  } else if (isEuropeanCup) {
    reasons.push("歐洲盃賽受雙線輪換與賽制節奏影響，建議結合臨場正選陣容覆核");
  }
  if (isMismatch) {
    const parts = [];
    if (eloGap >= cfg.mismatch_elo_gap) parts.push(`Elo 差 ${eloGap.toFixed(0)}`);
    if (xgGap >= cfg.mismatch_xg_gap) parts.push(`xG 差 ${xgGap.toFixed(2)}`);
    reasons.push(`強弱懸殊場次（${parts.join("／")}），單靠聯賽常規節奏易高估弱隊守和與冷門機率`);
  }
  return {
    is_cup: isCup,
    is_domestic_cup: isDomesticCup,
    is_mismatch: isMismatch,
    elo_gap: Number(eloGap.toFixed(1)),
    xg_gap: Number(xgGap.toFixed(2)),
    cup_or_mismatch_warning: isCup || isMismatch,
    reasons,
    note: reasons.join("；"),
  };
}

function enrichMarketRiskJS(marketItem, matchRisk) {
  const cfg = getRiskSettingsJS();
  const m = { ...marketItem };
  const isDraw = m.market === "1X2" && m.selection === "D";
  const odd = m.book_odds;
  const ev = m.ev;
  const prob = m.model_prob;
  const imp = m.implied_prob;

  const probGap = prob !== null && prob !== undefined && imp !== null && imp !== undefined
    ? Math.abs(prob - imp)
    : 0;
  const isDrawOutOfRange = Boolean(isDraw && odd && (odd < cfg.draw_odds_min || odd > cfg.draw_odds_max));
  const isHighOddsLongshot = Boolean(odd && odd >= cfg.longshot_odds_threshold);
  const isProbGapLarge = probGap >= cfg.prob_gap_warning_threshold;
  const isExtremeEv = ev !== null && ev !== undefined && ev > cfg.extreme_ev_warning_threshold;

  const isTarget = isDraw || isHighOddsLongshot || isProbGapLarge;
  const cupMismatchDraw = Boolean(isDraw && odd && odd > cfg.draw_odds_max && matchRisk?.cup_or_mismatch_warning);
  const highOddsDrawOrLongshotWarning = Boolean(
    (isTarget && isExtremeEv) || (isDrawOutOfRange && ev !== null && ev > 0) || cupMismatchDraw
  );
  const highVolatilityWarning = Boolean(highOddsDrawOrLongshotWarning || isDrawOutOfRange || isHighOddsLongshot);

  const warnings = [];
  if (isTarget && isExtremeEv) {
    warnings.push(`極端高 EV (+${(ev * 100).toFixed(1)}%) 警示：請人工覆核賠率來源及模型對和局／冷門之非線性高估，切勿當作高勝率訊號`);
  }
  if (isDrawOutOfRange) {
    warnings.push(`和局賠率 @${odd.toFixed(2)} 超出合理區間 (${cfg.draw_odds_min.toFixed(2)}–${cfg.draw_odds_max.toFixed(2)})，屬高波幅冷門訊號`);
  }
  if (isHighOddsLongshot) {
    warnings.push(`高賠冷門 (@${odd.toFixed(2)} ≥ ${cfg.longshot_odds_threshold.toFixed(2)}) 命中率偏低，波幅極高`);
  }
  if (isProbGapLarge && imp !== null && imp !== undefined && prob !== null && prob !== undefined) {
    warnings.push(`模型與市場去水機率差距達 ${(probGap * 100).toFixed(1)}% (≥ ${(cfg.prob_gap_warning_threshold * 100).toFixed(0)}%)，留意傷停或臨場異動`);
  }
  if (cupMismatchDraw) {
    warnings.push("盃賽／強弱懸殊場次之高賠和局，模型易高估弱隊守和機率");
  }

  const kObj = calcRiskAdjustedKellyFromEvJS(ev, odd, null, null, highOddsDrawOrLongshotWarning);
  m.prob_gap = prob !== null && imp !== null && imp !== undefined ? Number(probGap.toFixed(4)) : null;
  m.is_draw_out_of_range = isDrawOutOfRange;
  m.is_high_odds_longshot = isHighOddsLongshot;
  m.high_odds_draw_or_longshot_warning = highOddsDrawOrLongshotWarning;
  m.high_volatility_warning = highVolatilityWarning;
  m.risk_warnings = warnings;
  m.kelly_pct = Number(kObj.stakePct.toFixed(2));
  m.kelly_discounted = kObj.discounted;
  m.kelly_note = kObj.note;
  return m;
}

function selectBestValueBetJS(markets) {
  const positive = (markets || []).filter((m) => m.ev !== null && m.ev > 0).sort((a, b) => b.ev - a.ev);
  if (!positive.length) return { bestBet: null, flaggedLongshotBet: null };
  const flagged = positive.filter((m) => m.high_odds_draw_or_longshot_warning);
  const clean = positive.filter((m) => !m.high_odds_draw_or_longshot_warning && !m.is_draw_out_of_range);
  const flaggedLongshotBet = flagged[0] || null;
  if (clean.length && clean[0].ev >= 0.02) {
    return { bestBet: clean[0], flaggedLongshotBet };
  }
  return { bestBet: positive[0], flaggedLongshotBet };
}

function evaluateParlayAnchorJS(bestBet, contrarianInfo) {
  const cfg = getRiskSettingsJS();
  if (!bestBet) return { is_parlay_anchor: false, reject_reasons: ["暫無正期望值盤口"] };
  const reasons = [];
  const isDraw = bestBet.market === "1X2" && bestBet.selection === "D";
  const odd = bestBet.book_odds;
  const ev = bestBet.ev;
  const prob = bestBet.model_prob;

  if (bestBet.market === "HT_1X2" || bestBet.market === "HT_OU") {
    reasons.push("半場盤口（45分鐘方差較高）僅宜單場，不作過關穩膽");
  }
  if (isDraw) reasons.push("和局不作過關穩膽");
  if (bestBet.high_odds_draw_or_longshot_warning || bestBet.high_volatility_warning) {
    reasons.push("觸發高賠和局／高波幅冷門警示");
  }
  if (!odd || odd > cfg.parlay_anchor_max_odds) {
    reasons.push(`賠率 ${odd ? "@" + odd.toFixed(2) : "無"} 高於穩膽上限 (${cfg.parlay_anchor_max_odds.toFixed(2)})`);
  }

  let lowRiskLineOk = false;
  if ((bestBet.market === "AH" || bestBet.market === "OU") && odd && odd <= 2.30 && prob !== null && prob !== undefined) {
    if (bestBet.ah_detail) {
      const nonLoss = (bestBet.ah_detail.p_win || 0) + (bestBet.ah_detail.p_half_win || 0) + (bestBet.ah_detail.p_push || 0);
      if (nonLoss >= 0.65 && prob >= 0.54) lowRiskLineOk = true;
    } else if (prob >= cfg.parlay_anchor_min_prob) {
      lowRiskLineOk = true;
    }
  }
  if (prob === null || prob === undefined || (prob < cfg.parlay_anchor_min_prob && !lowRiskLineOk)) {
    reasons.push(`命中率 ${prob !== null && prob !== undefined ? (prob * 100).toFixed(1) + "%" : "-"} 低於穩膽門檻 (${(cfg.parlay_anchor_min_prob * 100).toFixed(0)}%)`);
  }
  if (contrarianInfo?.is_volatile) {
    reasons.push("觸發逆向高波動過濾");
  }
  if (ev === null || ev === undefined || ev < cfg.parlay_anchor_min_ev) {
    reasons.push(`EV ${ev !== null && ev !== undefined ? signedPct(ev, 1) : "-"} 低於穩膽門檻 (+${(cfg.parlay_anchor_min_ev * 100).toFixed(0)}%)`);
  }
  return { is_parlay_anchor: reasons.length === 0, reject_reasons: reasons };
}

function classifyTempoJS(stats) {
  if (!stats || stats.ht_gf5 === null || stats.ht_gf5 === undefined) {
    return { label: "常規節奏", tone: "slate", ht_gf5: null, ht_ga5: null, ht_o05_rate10: null, ht_o15_rate10: null, ht_goal_share: null };
  }
  const gf5 = Number(stats.ht_gf5);
  const ga5 = Number(stats.ht_ga5 || 0);
  const share = stats.ht_goal_share ?? null;
  const tot5 = gf5 + ga5;
  let label = "節奏平衡";
  let tone = "slate";
  if (gf5 >= 0.85 || (share !== null && share >= 0.52 && gf5 >= 0.65)) {
    label = "快熱搶攻";
    tone = "amber";
  } else if (tot5 >= 1.55) {
    label = "上半場開放";
    tone = "amber";
  } else if (tot5 <= 0.85 || (share !== null && share <= 0.35 && gf5 <= 0.45)) {
    label = "慢熱偏穩";
    tone = "sky";
  }
  return {
    label,
    tone,
    ht_gf5: Number(gf5.toFixed(2)),
    ht_ga5: Number(ga5.toFixed(2)),
    ht_o05_rate10: stats.ht_o05_rate10 ?? null,
    ht_o15_rate10: stats.ht_o15_rate10 ?? null,
    ht_goal_share: share,
  };
}

function buildHalfTimeFromBaseJS(an, htOdds = null, matchRisk = null) {
  const g = an.goals || {};
  const model = STATIC_SNAPSHOT?.sim_models?.[an.league];
  const htTeam = model?.teams?.[an.home_team];
  const atTeam = model?.teams?.[an.away_team];

  let ht = an.halftime ? JSON.parse(JSON.stringify(an.halftime)) : null;
  if (!ht || !ht.score_matrix?.length) {
    const lamHFb = clamp((g.xg_home || 1.35) * 0.445, 0.12, 2.2);
    const lamAFb = clamp((g.xg_away || 1.15) * 0.435, 0.10, 2.0);
    let lamH = lamHFb;
    let lamA = lamAFb;
    let modelSource = "全場 xG 半場比例推算";
    if (model?.ht_fitted && htTeam?.ht_att && atTeam?.ht_att) {
      const lamHStruct = clamp(model.avg_ht_home_goals * htTeam.ht_att * atTeam.ht_def, 0.12, 2.2);
      const lamAStruct = clamp(model.avg_ht_away_goals * atTeam.ht_att * htTeam.ht_def, 0.10, 2.0);
      const lamHBase = 0.75 * lamHStruct + 0.25 * lamHFb;
      const lamABase = 0.75 * lamAStruct + 0.25 * lamAFb;
      if (htTeam.ht_gf5 != null && atTeam.ht_gf5 != null) {
        const avgG = Math.max(0.25, 0.5 * (model.avg_ht_home_goals + model.avg_ht_away_goals));
        const hBoost = model.avg_ht_home_goals / avgG;
        const aBoost = model.avg_ht_away_goals / avgG;
        const lamHRec = clamp(0.5 * (htTeam.ht_gf5 + (atTeam.ht_ga5 || 0.5)) * hBoost, 0.12, 2.4);
        const lamARec = clamp(0.5 * (atTeam.ht_gf5 + (htTeam.ht_ga5 || 0.5)) * aBoost, 0.10, 2.2);
        lamH = clamp(0.45 * lamHRec + 0.55 * lamHBase, 0.12, 2.3);
        lamA = clamp(0.45 * lamARec + 0.55 * lamABase, 0.10, 2.1);
      } else {
        lamH = lamHBase;
        lamA = lamABase;
      }
      modelSource = "獨立半場 Dixon-Coles 模型";
    }

    const mg = 4;
    const rho = model?.ht_rho ?? -0.10;
    const mat = Array.from({ length: mg + 1 }, () => Array(mg + 1).fill(0));
    let tot = 0;
    for (let i = 0; i <= mg; i++) {
      const pi = poissonPmf(i, lamH);
      for (let j = 0; j <= mg; j++) {
        const v = pi * poissonPmf(j, lamA) * dcTau(i, j, lamH, lamA, rho);
        mat[i][j] = v;
        tot += v;
      }
    }
    let pH = 0, pD = 0, pA = 0;
    const scores = [];
    for (let i = 0; i <= mg; i++) {
      for (let j = 0; j <= mg; j++) {
        mat[i][j] /= tot || 1;
        const p = mat[i][j];
        if (i > j) pH += p;
        else if (i === j) pD += p;
        else pA += p;
        scores.push({ score: `${i}-${j}`, home: i, away: j, prob: Number(p.toFixed(4)) });
      }
    }
    scores.sort((a, b) => b.prob - a.prob);
    const pU05 = mat[0][0];
    const pU15 = mat[0][0] + mat[1][0] + mat[0][1];
    const ouLines = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0];
    const ouTable = ouLines.map((gl) => {
      const eo = evalOverUnderJS(mat, gl, "O");
      const eu = evalOverUnderJS(mat, gl, "U");
      return {
        line: gl,
        line_zh: formatOuZh(gl),
        over_prob: eo.eff_prob,
        over_fair: eo.fair_odds,
        under_prob: eu.eff_prob,
        under_fair: eu.fair_odds,
        push_prob: eo.p_push,
      };
    });
    const xgTot = Number((lamH + lamA).toFixed(2));
    const recOu = clamp(Math.round(xgTot * 4) / 4, 0.75, 1.75);
    const homeTempo = classifyTempoJS(an.home_stats || htTeam);
    const awayTempo = classifyTempoJS(an.away_stats || atTeam);
    const tempoTags = [];
    if (homeTempo.label === "快熱搶攻") tempoTags.push({ text: `⚡ ${zhTeam(an.home_team)}快熱`, tone: "amber" });
    else if (homeTempo.label === "慢熱偏穩") tempoTags.push({ text: `🧊 ${zhTeam(an.home_team)}慢熱`, tone: "sky" });
    if (awayTempo.label === "快熱搶攻") tempoTags.push({ text: `⚡ ${zhTeam(an.away_team)}快熱`, tone: "amber" });
    else if (awayTempo.label === "慢熱偏穩") tempoTags.push({ text: `🧊 ${zhTeam(an.away_team)}慢熱`, tone: "sky" });
    if (xgTot >= 1.38) tempoTags.push({ text: "🔥 上半場搶攻格局", tone: "amber" });
    else if (xgTot <= 0.96) tempoTags.push({ text: "🧊 上半場偏悶格局", tone: "sky" });

    ht = {
      available: true,
      is_fitted: Boolean(model?.ht_fitted),
      model_source: modelSource,
      xg_home: Number(lamH.toFixed(2)),
      xg_away: Number(lamA.toFixed(2)),
      xg_total: xgTot,
      probs: { H: Number(pH.toFixed(4)), D: Number(pD.toFixed(4)), A: Number(pA.toFixed(4)) },
      over_05: Number((1 - pU05).toFixed(4)),
      under_05: Number(pU05.toFixed(4)),
      over_15: Number((1 - pU15).toFixed(4)),
      under_15: Number(pU15.toFixed(4)),
      top_scores: scores.slice(0, 4),
      score_matrix: mat.map((row) => row.map((v) => Number(v.toFixed(4)))),
      ou_line: recOu,
      ou_line_zh: formatOuZh(recOu),
      recommended_ou_line: recOu,
      ou_table: ouTable,
      home_tempo: homeTempo,
      away_tempo: awayTempo,
      tempo_tags: tempoTags.slice(0, 4),
      markets: [],
      best_ht_bet: null,
    };
  }

  // Re-evaluate Half-Time markets if any HT odds or line were provided
  const ho = htOdds || {};
  const htH = ho.htH ?? null;
  const htD = ho.htD ?? null;
  const htA = ho.htA ?? null;
  const htOuLine = ho.htOuLine !== null && ho.htOuLine !== undefined ? Number(ho.htOuLine) : (ht.ou_line ?? ht.recommended_ou_line ?? 1.0);
  const htO = ho.htO ?? null;
  const htU = ho.htU ?? null;

  const hasAnyHtInput = htH || htD || htA || htO || htU || (ho.htOuLine !== null && ho.htOuLine !== undefined);
  if (hasAnyHtInput || !ht.markets?.length) {
    const fairFha = devigOdds([htH, htD, htA]);
    const fairFhl = devigOdds([htO, htU]);
    const htMarkets = [];
    for (const [code, label, rawP, odd, fairP] of [
      ["HT_H", `半場主勝 (${zhTeam(an.home_team)})`, ht.probs.H, htH, fairFha[0]],
      ["HT_D", "半場和局 (HT Draw)", ht.probs.D, htD, fairFha[1]],
      ["HT_A", `半場客勝 (${zhTeam(an.away_team)})`, ht.probs.A, htA, fairFha[2]],
    ]) {
      const blended = fairP !== null && odd && odd > 1 ? clamp(0.5 * rawP + 0.5 * fairP, 0.01, 0.99) : rawP;
      const ev = odd && odd > 1 ? blended * odd - 1.0 : null;
      htMarkets.push(
        enrichMarketRiskJS(
          {
            market: "HT_1X2",
            selection: code,
            label,
            model_prob: Number(blended.toFixed(4)),
            raw_model_prob: Number(rawP.toFixed(4)),
            market_blended: Boolean(fairP !== null && odd && odd > 1),
            fair_odds: Number((1.0 / Math.max(blended, 0.01)).toFixed(2)),
            book_odds: odd && odd > 1 ? Number(odd.toFixed(2)) : null,
            implied_prob: fairP !== null ? Number(fairP.toFixed(4)) : null,
            ev: ev !== null ? Number(ev.toFixed(4)) : null,
            edge: fairP !== null ? Number((blended - fairP).toFixed(4)) : null,
            kelly_pct: 0,
          },
          matchRisk
        )
      );
    }

    const rawHtO = evalOverUnderJS(ht.score_matrix, htOuLine, "O", htO);
    const rawHtU = evalOverUnderJS(ht.score_matrix, htOuLine, "U", htU);
    const blHtO = blendMarketEvalJS(rawHtO, htO, fairFhl[0], 0.50);
    const blHtU = blendMarketEvalJS(rawHtU, htU, fairFhl[1], 0.50);
    const htOuLbl = formatOuZh(htOuLine);
    for (const [code, label, evObj, bookO, fairP] of [
      ["HT_O", `半場大 > ${htOuLbl}`, blHtO, htO, fairFhl[0]],
      ["HT_U", `半場細 < ${htOuLbl}`, blHtU, htU, fairFhl[1]],
    ]) {
      htMarkets.push(
        enrichMarketRiskJS(
          {
            market: "HT_OU",
            selection: code,
            label,
            line: Number(htOuLine.toFixed(2)),
            model_prob: evObj.eff_prob,
            raw_model_prob: evObj.raw_model_prob ?? evObj.eff_prob,
            market_blended: Boolean(evObj.blended),
            fair_odds: evObj.fair_odds,
            book_odds: bookO && bookO > 1 ? Number(bookO.toFixed(2)) : null,
            implied_prob: fairP !== null ? Number(fairP.toFixed(4)) : null,
            ev: evObj.ev,
            edge: fairP !== null ? Number((evObj.eff_prob - fairP).toFixed(4)) : null,
            kelly_pct: evObj.kelly_pct,
          },
          matchRisk
        )
      );
    }
    const { bestBet: bestHt } = selectBestValueBetJS(htMarkets);
    ht.ou_line = Number(htOuLine.toFixed(2));
    ht.ou_line_zh = htOuLbl;
    ht.markets = htMarkets;
    ht.best_ht_bet = bestHt;
  }
  return ht;
}

function rebuildMarketsAndEV(
  baseAnalysis, oddsH, oddsD, oddsA, oddsO, oddsU,
  ouLine = 2.5, ahLine = null, oddsAHH = null, oddsAHA = null,
  cornerLine = null, oddsCO = null, oddsCU = null, htOdds = null
) {
  const an = JSON.parse(JSON.stringify(baseAnalysis));
  const ens = an.ensemble;
  const g = an.goals;
  const mat = g.score_matrix || [];
  const fair1x2 = devigOdds([oddsH, oddsD, oddsA]);
  const fairOU = devigOdds([oddsO, oddsU]);

  const defs = [
    ["1X2", "H", `主勝 (${zhTeam(an.home_team)})`, ens.H, oddsH, fair1x2[0]],
    ["1X2", "D", "和局 (Draw)", ens.D, oddsD, fair1x2[1]],
    ["1X2", "A", `客勝 (${zhTeam(an.away_team)})`, ens.A, oddsA, fair1x2[2]],
  ];

  an.markets = defs.map(([mtype, code, label, prob, odd, fairP]) => {
    const ev = odd ? prob * odd - 1.0 : null;
    const edge = fairP !== null ? prob - fairP : null;
    const kellyPct = odd ? calcKellyPct(prob, odd) : 0;
    return {
      market: mtype,
      selection: code,
      label,
      model_prob: Number(prob.toFixed(4)),
      fair_odds: Number((1.0 / Math.max(prob, 0.01)).toFixed(2)),
      book_odds: odd ? Number(odd.toFixed(2)) : null,
      implied_prob: fairP !== null ? Number(fairP.toFixed(4)) : null,
      ev: ev !== null ? Number(ev.toFixed(4)) : null,
      edge: edge !== null ? Number(edge.toFixed(4)) : null,
      kelly_pct: Number(kellyPct.toFixed(2)),
    };
  });

  // Flexible Over/Under Goals with 50% Model + 50% De-Vigged Market Blending
  const activeOuLine = ouLine !== null ? Number(ouLine) : 2.5;
  const rawOuO = evalOverUnderJS(mat, activeOuLine, "O", oddsO);
  const rawOuU = evalOverUnderJS(mat, activeOuLine, "U", oddsU);
  const ouO = blendMarketEvalJS(rawOuO, oddsO, fairOU[0], 0.50);
  const ouU = blendMarketEvalJS(rawOuU, oddsU, fairOU[1], 0.50);
  const ouLbl = formatOuZh(activeOuLine);
  for (const [code, label, evObj, bookO, fairP] of [
    ["O_GL", `大球 > ${ouLbl}`, ouO, oddsO, fairOU[0]],
    ["U_GL", `小球 < ${ouLbl}`, ouU, oddsU, fairOU[1]],
  ]) {
    an.markets.push({
      market: "OU",
      selection: code,
      label,
      model_prob: evObj.eff_prob,
      raw_model_prob: evObj.raw_model_prob ?? evObj.eff_prob,
      market_blended: Boolean(evObj.blended),
      fair_odds: evObj.fair_odds,
      book_odds: bookO ? Number(bookO.toFixed(2)) : null,
      implied_prob: fairP !== null ? Number(fairP.toFixed(4)) : null,
      ev: evObj.ev,
      edge: fairP !== null ? Number((evObj.eff_prob - fairP).toFixed(4)) : null,
      kelly_pct: evObj.kelly_pct,
    });
  }
  an.goals.ou_line = activeOuLine;
  an.goals.ou_table = buildOuTableJS(mat);
  an.goals.xg_total = Number((g.xg_home + g.xg_away).toFixed(2));
  an.goals.ou_blended = Boolean(ouO.blended);
  if (Math.abs(activeOuLine - 2.5) < 0.01 && ouO.blended) {
    an.goals.raw_over_25 = rawOuO.eff_prob;
    an.goals.raw_under_25 = rawOuU.eff_prob;
    an.goals.over_25 = ouO.eff_prob;
    an.goals.under_25 = ouU.eff_prob;
  }

  // Asian Handicap markets from 6x6 score matrix
  const { centerQ, table } = buildAhLinesTableJS(mat, g.xg_home, g.xg_away);
  const activeLine = ahLine !== null ? ahLine : (an.asian_handicap?.line ?? centerQ);
  const ahH = evalAsianHandicapJS(mat, activeLine, "H", oddsAHH);
  const ahA = evalAsianHandicapJS(mat, activeLine, "A", oddsAHA);
  const fairAH = devigOdds([oddsAHH, oddsAHA]);

  for (const [code, label, evObj, bookO, fairP] of [
    ["AH_H", `讓球主 (${zhTeam(an.home_team)} ${ahH.line_zh})`, ahH, oddsAHH, fairAH[0]],
    ["AH_A", `讓球客 (${zhTeam(an.away_team)} ${ahA.line_zh})`, ahA, oddsAHA, fairAH[1]],
  ]) {
    an.markets.push({
      market: "AH",
      selection: code,
      label,
      model_prob: evObj.eff_prob,
      fair_odds: evObj.fair_odds,
      book_odds: bookO ? Number(bookO.toFixed(2)) : null,
      implied_prob: fairP !== null ? Number(fairP.toFixed(4)) : null,
      ev: evObj.ev,
      edge: fairP !== null ? Number((evObj.eff_prob - fairP).toFixed(4)) : null,
      kelly_pct: evObj.kelly_pct,
      ah_detail: evObj,
    });
  }

  an.asian_handicap = {
    line: activeLine,
    line_zh: formatAhZh(activeLine),
    has_book_line: ahLine !== null,
    recommended_line: centerQ,
    home_eval: ahH,
    away_eval: ahA,
    lines_table: table,
  };

  // Corners simulation (Big 4 European leagues)
  const cornerRes = predictCornersJS(an.league, an.home_team, an.away_team, cornerLine, oddsCO, oddsCU);
  an.corners = cornerRes || an.corners || null;
  if (an.corners && an.corners.available && (oddsCO || oddsCU)) {
    const fairC = devigOdds([oddsCO, oddsCU]);
    for (const [code, label, evObj, bookO, fairP] of [
      ["C_O", `角球大 > ${an.corners.line_zh}`, an.corners.over_eval, oddsCO, fairC[0]],
      ["C_U", `角球細 < ${an.corners.line_zh}`, an.corners.under_eval, oddsCU, fairC[1]],
    ]) {
      an.markets.push({
        market: "CORNER",
        selection: code,
        label,
        model_prob: evObj.eff_prob,
        fair_odds: evObj.fair_odds,
        book_odds: bookO ? Number(bookO.toFixed(2)) : null,
        implied_prob: fairP !== null ? Number(fairP.toFixed(4)) : null,
        ev: evObj.ev,
        edge: fairP !== null ? Number((evObj.eff_prob - fairP).toFixed(4)) : null,
        kelly_pct: evObj.kelly_pct,
      });
    }
  }

  const matchRisk = assessMatchRiskJS(an.league, an.elo?.home, an.elo?.away, g.xg_home, g.xg_away);
  an.match_risk = matchRisk;
  an.markets = an.markets.map((m) => enrichMarketRiskJS(m, matchRisk));
  an.halftime = buildHalfTimeFromBaseJS(an, htOdds, matchRisk);

  const { bestBet, flaggedLongshotBet } = selectBestValueBetJS(an.markets);
  an.best_value_bet = bestBet;
  an.flagged_longshot_bet = flaggedLongshotBet;
  an.contrarian = checkContrarianFilterJS(
    an.best_value_bet,
    an.submodels,
    Number((g.xg_home + g.xg_away).toFixed(2)),
    oddsO,
    oddsU,
    oddsH,
    oddsA
  );
  const parlayEval = evaluateParlayAnchorJS(an.best_value_bet, an.contrarian);
  const isParlayAnchor = Boolean(parlayEval.is_parlay_anchor);
  an.is_parlay_anchor = isParlayAnchor;
  an.high_odds_draw_or_longshot_warning = Boolean(an.best_value_bet?.high_odds_draw_or_longshot_warning);
  an.contrarian.is_parlay_anchor = isParlayAnchor;
  an.contrarian.parlay_safe = isParlayAnchor;
  an.contrarian.parlay_anchor_reject_reasons = parlayEval.reject_reasons;
  if (an.best_value_bet) an.best_value_bet.is_parlay_anchor = isParlayAnchor;

  // Grade protection against inflated longshots/draws
  const bEv = an.best_value_bet?.ev ?? null;
  let grade = bEv !== null && bEv >= 0.08 ? "S" : bEv !== null && bEv >= 0.04 ? "A" : bEv !== null && bEv >= 0.015 ? "B" : "C";
  if (an.high_odds_draw_or_longshot_warning) grade = "C";
  else if ((an.contrarian.is_volatile || an.best_value_bet?.high_volatility_warning) && (grade === "S" || grade === "A")) grade = "B";
  an.grade = grade;

  // Sync risk & Parlay Anchor tags dynamically when user enters custom odds
  const cleanTags = (an.rules?.tags || []).filter(
    (t) =>
      !t.text.includes("逆向高波動") &&
      !t.text.includes("過關穩膽") &&
      !t.text.includes("高賠和局") &&
      !t.text.includes("高波幅冷門") &&
      !t.text.includes("盃賽") &&
      !t.text.includes("強弱懸殊")
  );
  if (an.high_odds_draw_or_longshot_warning) {
    cleanTags.unshift({ text: "⚠️ 高賠和局／冷門EV覆核", tone: "rose" });
  } else if (an.contrarian.is_volatile) {
    cleanTags.unshift({ text: "⚠️ 逆向高波動（僅宜單場）", tone: "rose" });
  } else if (an.best_value_bet?.high_volatility_warning) {
    cleanTags.unshift({ text: "⚠️ 高波幅冷門訊號", tone: "amber" });
  }
  if (isParlayAnchor) {
    cleanTags.push({ text: "🛡️ 過關穩膽", tone: "emerald" });
  }
  if (matchRisk.cup_or_mismatch_warning) {
    if (matchRisk.is_cup && matchRisk.is_mismatch) {
      cleanTags.unshift({ text: "🏆 盃賽輪換＋強弱懸殊", tone: "amber" });
    } else if (matchRisk.is_cup) {
      cleanTags.unshift({ text: "🏆 盃賽留意輪換／陣容深度", tone: "amber" });
    } else {
      cleanTags.unshift({ text: "⚠️ 強弱懸殊防高估守和", tone: "amber" });
    }
  }
  if (an.rules) an.rules.tags = cleanTags.slice(0, 6);
  return an;
}

function simulateStaticMatch(
  league, home, away, oddsH, oddsD, oddsA, oddsO, oddsU,
  ouLine = 2.5, ahLine = null, oddsAHH = null, oddsAHA = null,
  cornerLine = null, oddsCO = null, oddsCU = null, htOdds = null
) {
  const existing = (STATIC_SNAPSHOT.fixtures || []).find(
    (f) => f.league === league && f.analysis.home_team === home && f.analysis.away_team === away
  );
  if (existing) {
    return rebuildMarketsAndEV(
      existing.analysis, oddsH, oddsD, oddsA, oddsO, oddsU,
      ouLine, ahLine, oddsAHH, oddsAHA, cornerLine, oddsCO, oddsCU, htOdds
    );
  }

  // 2. Otherwise compute Dixon-Coles Poisson + Elo + Rules locally in JS using exported league params
  const model = STATIC_SNAPSHOT.sim_models?.[league];
  if (!model || !model.teams[home] || !model.teams[away]) {
    return null;
  }
  const ht = model.teams[home];
  const at = model.teams[away];
  const lamHStruct = clamp(model.avg_home_goals * ht.att * at.def, 0.25, 4.2);
  const lamAStruct = clamp(model.avg_away_goals * at.att * ht.def, 0.20, 3.8);

  // 60% Recent-5-match scoring/conceding tempo + 40% structural Dixon-Coles xG
  const avgG = Math.max(0.5, 0.5 * (model.avg_home_goals + model.avg_away_goals));
  const homeBoost = model.avg_home_goals / avgG;
  const awayBoost = model.avg_away_goals / avgG;
  const hasRec = ht.gf5 !== undefined && at.gf5 !== undefined;
  const lamHRec = hasRec ? clamp(0.5 * (ht.gf5 + at.ga5) * homeBoost, 0.25, 4.5) : lamHStruct;
  const lamARec = hasRec ? clamp(0.5 * (at.gf5 + ht.ga5) * awayBoost, 0.20, 4.2) : lamAStruct;
  const lamH = hasRec ? clamp(0.60 * lamHRec + 0.40 * lamHStruct, 0.25, 4.3) : lamHStruct;
  const lamA = hasRec ? clamp(0.60 * lamARec + 0.40 * lamAStruct, 0.20, 4.0) : lamAStruct;

  const mg = 6;
  const matrix = Array.from({ length: mg + 1 }, () => Array(mg + 1).fill(0));
  let total = 0;
  for (let i = 0; i <= mg; i++) {
    const pi = poissonPmf(i, lamH);
    for (let j = 0; j <= mg; j++) {
      const pj = poissonPmf(j, lamA);
      const v = pi * pj * dcTau(i, j, lamH, lamA, model.rho);
      matrix[i][j] = v;
      total += v;
    }
  }
  let pH = 0, pD = 0, pA = 0, pU15 = 0, pU25 = 0, pU35 = 0, pBtts = 0;
  const scores = [];
  for (let i = 0; i <= mg; i++) {
    for (let j = 0; j <= mg; j++) {
      matrix[i][j] /= total;
      const p = matrix[i][j];
      if (i > j) pH += p;
      else if (i === j) pD += p;
      else pA += p;
      if (i + j <= 1) pU15 += p;
      if (i + j <= 2) pU25 += p;
      if (i + j <= 3) pU35 += p;
      if (i >= 1 && j >= 1) pBtts += p;
      scores.push({ score: `${i}-${j}`, home: i, away: j, prob: Number(p.toFixed(4)) });
    }
  }
  scores.sort((a, b) => b.prob - a.prob);
  const heatmap = matrix.slice(0, 6).map((row) => row.slice(0, 6).map((v) => Number(v.toFixed(4))));

  // Elo 1X2
  const diff = ht.elo + model.elo_home_adv - at.elo;
  const eH = 1.0 / (1.0 + Math.pow(10, -diff / 400.0));
  const eD = clamp(0.285 * Math.exp(-Math.pow(diff / 280.0, 2)), 0.08, 0.34);
  const rem = 1.0 - eD;
  const eloProbs = { H: rem * eH, D: eD, A: rem * (1.0 - eH) };
  const poiProbs = { H: pH, D: pD, A: pA };

  // Blend Poisson (65%) + Elo (35%) in client-side custom matchup simulator
  const ens = {
    H: Number((0.65 * poiProbs.H + 0.35 * eloProbs.H).toFixed(4)),
    D: Number((0.65 * poiProbs.D + 0.35 * eloProbs.D).toFixed(4)),
    A: Number((0.65 * poiProbs.A + 0.35 * eloProbs.A).toFixed(4)),
  };

  const pairKey = [home, away].sort().join("|||");
  const h2h = model.h2h?.[pairKey] || [];
  const formScore = clamp(50 + (ht.ppg5 - at.ppg5) * 18, 5, 95);
  const venueScore = clamp(50 + (ht.home_ppg - at.away_ppg) * 16, 5, 95);
  const shotScore = clamp(50 + (ht.sot_ratio5 - at.sot_ratio5) * 110, 5, 95);
  const eloScore = clamp(50 + (ht.elo + 45 - at.elo) * 0.14, 5, 95);
  const homeRule = Number((0.28 * formScore + 0.26 * venueScore + 0.22 * shotScore + 0.24 * eloScore).toFixed(1));

  const tags = [];
  if (ht.home_ppg >= 2.0) tags.push({ text: "主場強勢", tone: "emerald" });
  if (at.away_ppg >= 1.8) tags.push({ text: "客戰硬淨", tone: "sky" });
  if (1 - pU25 >= 0.60) tags.push({ text: "大球格局 (O2.5)", tone: "amber" });
  if (pBtts >= 0.60) tags.push({ text: "雙方易入球", tone: "amber" });
  tags.push({ text: "手機即時模擬 (Poisson+Elo)", tone: "slate" });

  const base = {
    league,
    home_team: home,
    away_team: away,
    elo: { home: ht.elo, away: at.elo, diff: Number((ht.elo - at.elo).toFixed(1)) },
    ensemble: ens,
    submodels: {
      poisson: { H: Number(pH.toFixed(4)), D: Number(pD.toFixed(4)), A: Number(pA.toFixed(4)) },
      elo: { H: Number(eloProbs.H.toFixed(4)), D: Number(eloProbs.D.toFixed(4)), A: Number(eloProbs.A.toFixed(4)) },
      ml: { H: ens.H, D: ens.D, A: ens.A },
    },
    goals: {
      xg_home: Number(lamH.toFixed(2)),
      xg_away: Number(lamA.toFixed(2)),
      over_15: Number((1 - pU15).toFixed(4)),
      over_25: Number((1 - pU25).toFixed(4)),
      under_25: Number(pU25.toFixed(4)),
      over_35: Number((1 - pU35).toFixed(4)),
      btts_yes: Number(pBtts.toFixed(4)),
      btts_no: Number((1 - pBtts).toFixed(4)),
      top_scores: scores.slice(0, 6),
      score_matrix: heatmap,
    },
    markets: [],
    best_value_bet: null,
    rules: {
      home_rule_score: homeRule,
      away_rule_score: Number((100 - homeRule).toFixed(1)),
      signal_score: Math.round(clamp(25 + Math.abs(homeRule - 50) * 1.4, 15, 95)),
      dimensions: [
        { name: "近5場狀態", score: Number(formScore.toFixed(1)) },
        { name: "主客場績效", score: Number(venueScore.toFixed(1)) },
        { name: "射正壓制力", score: Number(shotScore.toFixed(1)) },
        { name: "Elo 戰力差", score: Number(eloScore.toFixed(1)) },
      ],
      tags,
    },
    ml_explain: [],
    home_stats: ht,
    away_stats: at,
    h2h,
  };
  return rebuildMarketsAndEV(
    base, oddsH, oddsD, oddsA, oddsO, oddsU,
    ouLine, ahLine, oddsAHH, oddsAHA, cornerLine, oddsCO, oddsCU, htOdds
  );
}

/* ---------------- Status & Data Refresh ---------------- */
async function loadStatus(bustCache = false) {
  try {
    const data = await detectAndInitMode(bustCache);
    APP_STATUS = data;
    TEAM_ZH_MAP = STATIC_SNAPSHOT?.team_zh || data?.team_zh || {};
    const totalMatches = (data.leagues || []).reduce((acc, l) => acc + (l.matches || 0), 0);
    const readyLeagues = (data.leagues || []).filter((l) => l.ready).length;

    document.getElementById("kpi-total-matches").textContent = totalMatches.toLocaleString();
    document.getElementById("kpi-leagues-ready").textContent =
      `已就緒 ${readyLeagues}/${(data.leagues || []).length} 個聯賽`;
    document.getElementById("kpi-fixtures").textContent = String(data.fixtures_count || 0);

    const pill = document.getElementById("status-pill");
    if (STATIC_SNAPSHOT) {
      const luCnt = Number(STATIC_SNAPSHOT.lineup_confirmed_count || 0);
      const luTs = STATIC_SNAPSHOT.lineup_updated_at_hkt;
      const luNote = luCnt > 0 ? ` · 正選 ${luCnt} 場 (${(luTs || "").slice(11, 16) || "已更"})` : "";
      pill.textContent = `☁️ 雲端：${data.updated_at || "-"}${luNote}`;
    } else if (data.updated_at) {
      pill.textContent = `最後更新：${data.updated_at}`;
    } else {
      pill.textContent = "尚未下載數據 — 請點擊右側「一鍵更新」";
    }
    if (STATIC_SNAPSHOT) {
      populateDateFilter(STATIC_SNAPSHOT.fixtures || []);
    }
    updateBacktestSeasons();
  } catch (e) {
    document.getElementById("status-pill").textContent = `載入狀態失敗：${e.message}`;
  }
}

async function refreshData() {
  const btn = document.getElementById("btn-refresh");
  if (STATIC_SNAPSHOT) {
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner"></span><span>重新載入雲端快照...</span>`;
    try {
      await loadStatus(true);
      await loadFixtures();
      RANKINGS_DATA = [];
      const ts = STATIC_SNAPSHOT?.generated_at_hkt || APP_STATUS?.updated_at || "-";
      const luCnt = Number(STATIC_SNAPSHOT?.lineup_confirmed_count || 0);
      showToast(`✅ 已繞過快取讀取最新快照（${ts}${luCnt > 0 ? `｜已出正選 ${luCnt} 場` : ""}）`, 4000);
    } finally {
      btn.disabled = false;
      btn.innerHTML = `<span>☁️ 重新整理雲端快照</span>`;
    }
    return;
  }

  btn.disabled = true;
  btn.innerHTML = `<span class="spinner"></span><span>正在抓取五大聯賽＋賽程...</span>`;
  try {
    const res = await apiPost("/api/refresh");
    if (res.ok) {
      const s = res.summary || {};
      const errNote = s.errors && s.errors.length ? `（部分聯賽提示：${s.errors.length} 項）` : "";
      showToast(`數據更新完成！已載入 ${s.fixtures_count || 0} 場即將開賽賽程 ${errNote}`, 4500);
      await loadStatus();
      await loadFixtures();
      RANKINGS_DATA = [];
      await loadAnalyzerTeams();
    } else {
      showToast("更新失敗，請檢查網路連線");
    }
  } catch (e) {
    showToast(`更新發生錯誤：${e.message}`);
  } finally {
    btn.disabled = false;
    btn.innerHTML = `<span>🔄 一鍵更新數據與賽程</span>`;
  }
}

/* ---------------- Tab 1: Match Screener ---------------- */
function getHktDateStr(offsetDays = 0) {
  const d = new Date(Date.now() + 8 * 3600 * 1000 + offsetDays * 86400 * 1000);
  return d.toISOString().slice(0, 10);
}

function getHktWeekdayZh(dateStr) {
  const ms = Date.parse(`${dateStr}T12:00:00+08:00`);
  if (!Number.isFinite(ms)) return "";
  const wd = new Date(ms + 8 * 3600 * 1000).getUTCDay();
  return ["日", "一", "二", "三", "四", "五", "六"][wd] || "";
}

function parseFixtureHktMs(item) {
  const d = (item.date || "").slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return null;
  const t = /^\d{2}:\d{2}/.test(item.time || "") ? item.time.slice(0, 5) : "12:00";
  const ms = Date.parse(`${d}T${t}:00+08:00`);
  return Number.isFinite(ms) ? ms : null;
}

function populateDateFilter(fixtures) {
  const sel = document.getElementById("filter-date");
  if (!sel) return;
  const prev = sel.value || "ALL";
  const todayStr = getHktDateStr(0);
  const tmrStr = getHktDateStr(1);
  const yestStr = getHktDateStr(-1);

  const counts = {};
  for (const fx of fixtures || []) {
    const d = (fx.date || "").slice(0, 10);
    if (/^\d{4}-\d{2}-\d{2}$/.test(d) && d >= yestStr) {
      counts[d] = (counts[d] || 0) + 1;
    }
  }
  const dates = Object.keys(counts).sort();

  const quickOpts = [
    `<option value="ALL">全部賽程 (${(fixtures || []).length} 場)</option>`,
    `<option value="24H">未來 24 小時（今晚／聽朝波）</option>`,
    `<option value="TODAY">今日 ${todayStr.slice(5)} (${getHktWeekdayZh(todayStr)})</option>`,
    `<option value="TOMORROW">明日 ${tmrStr.slice(5)} (${getHktWeekdayZh(tmrStr)})</option>`,
    `<option value="3D">未來 3 日</option>`,
    `<option value="7D">未來 7 日</option>`,
  ].join("");

  const dateOpts = dates.length
    ? `<optgroup label="指定香港開波日期">${dates
        .map(
          (d) =>
            `<option value="${d}">${d.slice(5)} (週${getHktWeekdayZh(d)}) · ${counts[d]} 場</option>`
        )
        .join("")}</optgroup>`
    : "";

  sel.innerHTML = quickOpts + dateOpts;
  if ([...sel.options].some((o) => o.value === prev)) {
    sel.value = prev;
  }
}

function matchesDateFilter(item, dateFilter) {
  if (!dateFilter || dateFilter === "ALL") return true;
  const d = (item.date || "").slice(0, 10);
  if (!d) return false;
  const todayStr = getHktDateStr(0);
  const tmrStr = getHktDateStr(1);

  if (dateFilter === "TODAY") return d === todayStr;
  if (dateFilter === "TOMORROW") return d === tmrStr;
  if (dateFilter === "24H") {
    const ms = parseFixtureHktMs(item);
    if (ms !== null) {
      const now = Date.now();
      return ms >= now - 2 * 3600 * 1000 && ms <= now + 26 * 3600 * 1000;
    }
    return d === todayStr || d === tmrStr;
  }
  if (dateFilter === "3D") {
    return d >= todayStr && d <= getHktDateStr(3);
  }
  if (dateFilter === "7D") {
    return d >= todayStr && d <= getHktDateStr(7);
  }
  // Exact YYYY-MM-DD match
  return d === dateFilter;
}

function debouncedFixtures() {
  clearTimeout(SEARCH_TIMER);
  SEARCH_TIMER = setTimeout(loadFixtures, 180);
}

function renderFormDots(formArr) {
  if (!formArr || !formArr.length) return `<span class="text-muted">-</span>`;
  return `<span class="form-strip">${formArr
    .map((c) => `<span class="form-dot form-${c}">${c}</span>`)
    .join("")}</span>`;
}

async function loadFixtures() {
  await ensureReady();
  const league = document.getElementById("filter-league").value;
  const dateFilter = document.getElementById("filter-date")?.value || "ALL";
  const minEv = Number(document.getElementById("filter-min-ev").value);
  const q = document.getElementById("filter-search").value.trim().toLowerCase();
  const onlyOdds = document.getElementById("filter-only-odds").checked;
  const parlayOnly = document.getElementById("filter-parlay-only")?.checked || false;
  const excludeHighVol = document.getElementById("filter-exclude-high-vol")?.checked || false;
  const lineupConfirmedOnly = document.getElementById("filter-lineup-confirmed")?.checked || false;
  const htValueOnly = document.getElementById("filter-ht-value")?.checked || false;
  const riskCfg = getRiskSettingsJS();
  const drawMin = riskCfg.draw_odds_min;
  const drawMax = riskCfg.draw_odds_max;

  const container = document.getElementById("fixtures-container");
  if (!STATIC_SNAPSHOT) {
    container.innerHTML = `<div class="empty-state">正在計算混合模型預測...</div>`;
  }

  try {
    let list = [];
    if (STATIC_SNAPSHOT) {
      list = (STATIC_SNAPSHOT.fixtures || []).filter((item) => {
        if (league !== "ALL" && item.league !== league) return false;
        if (!matchesDateFilter(item, dateFilter)) return false;
        const an = item.analysis;
        if (
          q &&
          !an.home_team.toLowerCase().includes(q) &&
          !an.away_team.toLowerCase().includes(q) &&
          !zhTeam(an.home_team).toLowerCase().includes(q) &&
          !zhTeam(an.away_team).toLowerCase().includes(q)
        ) {
          return false;
        }
        if (onlyOdds && !(item.odds?.H && item.odds?.D && item.odds?.A)) return false;
        if (lineupConfirmedOnly && item.lineup_meta?.status !== "LINEUP_CONFIRMED") return false;
        if (htValueOnly) {
          const hbv = an.halftime?.best_ht_bet;
          if (!hbv || hbv.ev === null || hbv.ev < 0.04 || hbv.high_odds_draw_or_longshot_warning) return false;
        }
        const bv = an.best_value_bet;
        const isParlayAnchor = an.is_parlay_anchor !== undefined
          ? Boolean(an.is_parlay_anchor)
          : Boolean(an.contrarian?.is_parlay_anchor);
        if (parlayOnly && !isParlayAnchor) return false;
        if (excludeHighVol && bv) {
          const isDrawBet = bv.market === "1X2" && bv.selection === "D";
          const bOdd = bv.book_odds;
          if (bv.high_odds_draw_or_longshot_warning) return false;
          if (isDrawBet && bOdd && (bOdd < drawMin || bOdd > drawMax)) return false;
        }
        const evPct = bv && bv.ev !== null ? bv.ev * 100.0 : -999;
        if (minEv > -50 && evPct < minEv) return false;
        return true;
      });
    } else {
      const url = `/api/fixtures?league=${encodeURIComponent(league)}&min_ev=${encodeURIComponent(minEv)}&q=${encodeURIComponent(q)}&only_odds=${onlyOdds ? "1" : "0"}&parlay_only=${parlayOnly ? "1" : "0"}&exclude_high_vol=${excludeHighVol ? "1" : "0"}&draw_min=${encodeURIComponent(drawMin)}&draw_max=${encodeURIComponent(drawMax)}`;
      const data = await apiGet(url);
      const rawList = data.fixtures || [];
      if (dateFilter === "ALL" && league === "ALL" && !q) {
        populateDateFilter(rawList);
      }
      list = rawList.filter((item) => matchesDateFilter(item, dateFilter));
    }

    const totalAll = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.fixtures || []).length : (APP_STATUS?.fixtures_count || list.length);
    const kpiFx = document.getElementById("kpi-fixtures");
    if (kpiFx) {
      kpiFx.textContent = list.length !== totalAll ? `${list.length} / ${totalAll}` : String(list.length);
    }

    const valueList = list.filter((x) => x.analysis.best_value_bet && x.analysis.best_value_bet.ev > 0);
    document.getElementById("kpi-value-bets").textContent = String(valueList.length);
    if (valueList.length > 0) {
      const top = valueList[0];
      const bv = top.analysis.best_value_bet;
      document.getElementById("kpi-best-ev").textContent = signedPct(bv.ev, 1);
      document.getElementById("kpi-best-match").textContent =
        `${zhTeam(top.analysis.home_team)} vs ${zhTeam(top.analysis.away_team)} (${bv.label})`;
    } else {
      document.getElementById("kpi-best-ev").textContent = "-";
      document.getElementById("kpi-best-match").textContent = "可於對戰模擬手動輸入馬會賠率";
    }

    if (list.length === 0) {
      container.innerHTML = `
        <div class="card empty-state" style="grid-column: 1 / -1;">
          目前篩選條件下未有即將開賽賽程。<br/>
          你可以調低最低 EV% 篩選，或者切換到 <b>「🔬 自訂對戰與賠率模擬」</b> 手動選擇任何兩支球隊與馬會賠率進行即時分析。
        </div>`;
      return;
    }

    CURRENT_FIXTURES = list;
    container.innerHTML = list.map((item, idx) => renderFixtureCard(item, idx)).join("");
  } catch (e) {
    container.innerHTML = `<div class="empty-state">載入賽程失敗：${esc(e.message)}</div>`;
  }
}

function renderLineupSection(item) {
  const lm = item.lineup_meta;
  if (!lm || !lm.status) return "";

  const st = lm.status;
  const updTime = lm.updated_at_hkt ? String(lm.updated_at_hkt) : "";
  const shortTime = updTime.length >= 16 ? updTime.slice(11) : updTime;

  let badgeHtml = `<span class="tag tag-slate">📋 賽前初版</span>`;
  if (st === "LINEUP_CONFIRMED") {
    const formStr = lm.home_formation || lm.away_formation
      ? ` ${esc(lm.home_formation || "11人")} vs ${esc(lm.away_formation || "11人")}`
      : "";
    badgeHtml = `<span class="tag tag-emerald">✅ 已確認正選${formStr}</span>`;
  } else if (st === "LINEUP_UNCONFIRMED") {
    badgeHtml = `<span class="tag tag-amber">⏳ 正選未確認 (LINEUP_UNCONFIRMED · 沿用初版)</span>`;
  }

  let diffHtml = "";
  if (st === "LINEUP_CONFIRMED" && lm.pre_lineup && lm.post_lineup && lm.diff) {
    const preP = lm.pre_lineup.probs || {};
    const postP = lm.post_lineup.probs || {};
    const d = lm.diff;
    const fmtDelta = (v) => {
      if (v === null || v === undefined || Math.abs(v) < 0.0005) return "0.0%";
      return `${v > 0 ? "+" : ""}${(v * 100).toFixed(1)}%`;
    };
    const hPre = Math.round((preP.H || 0) * 100);
    const hPost = Math.round((postP.H || 0) * 100);
    const dPre = Math.round((preP.D || 0) * 100);
    const dPost = Math.round((postP.D || 0) * 100);
    const aPre = Math.round((preP.A || 0) * 100);
    const aPost = Math.round((postP.A || 0) * 100);

    const evLine =
      d.post_ev !== null && d.post_ev !== undefined
        ? `EV ${d.pre_ev !== null && d.pre_ev !== undefined ? signedPct(d.pre_ev, 1) : "無"} → <b class="text-gold">${signedPct(d.post_ev, 1)}</b>${d.best_ev_delta !== null && d.best_ev_delta !== undefined ? ` (${fmtDelta(d.best_ev_delta)})` : ""}`
        : `EV：正選後暫無正期望值`;

    let anchorShift = "";
    if (d.anchor_changed) {
      anchorShift = d.post_anchor
        ? ` <span class="tag tag-emerald">🛡️ 升級過關穩膽</span>`
        : ` <span class="tag tag-rose">⚠️ 移出過關穩膽</span>`;
    }

    const startersHtml =
      (lm.home_starters?.length || lm.away_starters?.length)
        ? `<details class="lineup-details">
             <summary>檢視雙隊正選 11 人名單</summary>
             <div class="lineup-xi-grid">
               <div><b>主隊 (${esc(lm.home_formation || "11人")})：</b>${esc((lm.home_starters || []).join("、"))}</div>
               <div><b>客隊 (${esc(lm.away_formation || "11人")})：</b>${esc((lm.away_starters || []).join("、"))}</div>
             </div>
           </details>`
        : "";

    diffHtml = `
      <div class="lineup-diff-box">
        <div class="lineup-diff-row">
          <span>機率對比：主 <b>${hPre}%→${hPost}%</b> (${fmtDelta(d.prob_h_delta)}) · 和 ${dPre}%→${dPost}% · 客 <b>${aPre}%→${aPost}%</b> (${fmtDelta(d.prob_a_delta)})</span>
        </div>
        <div class="lineup-diff-row">
          <span>${evLine}${anchorShift}</span>
        </div>
        ${startersHtml}
      </div>
    `;
  }

  return `
    <div class="lineup-strip">
      <div class="lineup-head">
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          ${badgeHtml}
          ${lm.summary_zh && st === "LINEUP_CONFIRMED" ? `<span class="text-muted" style="font-size:11px;">${esc(lm.summary_zh)}</span>` : ""}
        </div>
        ${shortTime ? `<span class="text-muted" style="font-size:10.5px;">更新 ${esc(shortTime)}</span>` : ""}
      </div>
      ${diffHtml}
    </div>
  `;
}

function renderHalfTimeStrip(item) {
  const ht = item?.analysis?.halftime;
  if (!ht || !ht.available) return "";
  const hp = Math.round((ht.probs?.H || 0) * 100);
  const dp = Math.round((ht.probs?.D || 0) * 100);
  const ap = Math.max(0, 100 - hp - dp);
  const topHtSc = ht.top_scores?.[0]?.score || "-";
  const tempoHtml = (ht.tempo_tags || [])
    .slice(0, 2)
    .map((t) => `<span class="tag tag-${esc(t.tone)}">${esc(t.text)}</span>`)
    .join(" ");
  const hbv = ht.best_ht_bet;
  const hasHtVal = hbv && hbv.ev !== null && hbv.ev >= 0.04 && hbv.book_odds && !hbv.high_odds_draw_or_longshot_warning;
  const pickHtml = hasHtVal
    ? `<div class="ht-pick-pill">
         <span><b class="text-pos">💎 半場值博：${esc(hbv.label)}</b> <span class="text-muted">@${hbv.book_odds.toFixed(2)}（勝率 ${pct(hbv.model_prob)}）</span></span>
         <span><b class="text-gold">EV ${signedPct(hbv.ev, 1)}</b> <span class="text-muted">| 凱利 ${hbv.kelly_pct.toFixed(1)}%</span></span>
       </div>`
    : "";
  return `
    <div class="ht-strip">
      <div class="ht-head">
        <span><b>⏱️ 半場</b> xG <b>${ht.xg_home}-${ht.xg_away}</b> · 主 ${hp}% / 和 ${dp}% / 客 ${ap}% · 半大0.5 <b>${pct(ht.over_05, 0)}</b> · 半大1.5 <b>${pct(ht.over_15, 0)}</b> · 波膽 ${esc(topHtSc)}</span>
        <div style="display:flex; gap:4px; flex-wrap:wrap;">${tempoHtml}</div>
      </div>
      ${pickHtml}
    </div>
  `;
}

function renderFixtureCard(item, idx) {
  const an = item.analysis;
  const ens = an.ensemble;
  const goals = an.goals;
  const bv = an.best_value_bet;
  const hasVal = bv && bv.ev > 0;

  const hPct = Math.round(ens.H * 100);
  const dPct = Math.round(ens.D * 100);
  const aPct = Math.max(0, 100 - hPct - dPct);

  const oddsH = item.odds.H ? `@${item.odds.H.toFixed(2)}` : "";
  const oddsD = item.odds.D ? `@${item.odds.D.toFixed(2)}` : "";
  const oddsA = item.odds.A ? `@${item.odds.A.toFixed(2)}` : "";

  const isVol = Boolean(an.contrarian?.is_volatile);
  const riskCfg = getRiskSettingsJS();
  const isDrawOut = Boolean(
    bv &&
    bv.market === "1X2" &&
    bv.selection === "D" &&
    bv.book_odds &&
    (bv.book_odds < riskCfg.draw_odds_min || bv.book_odds > riskCfg.draw_odds_max)
  );
  const hasLongshotWarn = Boolean(bv?.high_odds_draw_or_longshot_warning || isDrawOut);
  const hasHiVolWarn = Boolean(bv?.high_volatility_warning || isDrawOut);
  const kellySuffix = bv?.kelly_discounted ? " (高賠0.5x折減)" : "";

  const bannerHtml = hasVal
    ? hasLongshotWarn
      ? `<div class="value-banner" style="background:var(--rose-bg); border-color:rgba(244,63,94,0.5);">
           <div>
             <b class="text-neg">⚠️ 高賠和局／冷門極端EV警示（需人工覆核）：${esc(bv.label)}</b>
             <span class="text-muted"> @${bv.book_odds.toFixed(2)}（${esc(bv.risk_warnings?.[0] || `和局區間 ${riskCfg.draw_odds_min.toFixed(2)}–${riskCfg.draw_odds_max.toFixed(2)}，慎防非線性高估`)}）</span>
           </div>
           <div>
             <span class="text-gold">EV ${signedPct(bv.ev, 1)}</span>
             <span class="text-muted"> | 凱利 ${bv.kelly_pct.toFixed(1)}%${kellySuffix}</span>
           </div>
         </div>`
      : isVol
        ? `<div class="value-banner" style="background:var(--rose-bg); border-color:rgba(244,63,94,0.45);">
             <div>
               <b class="text-neg">⚠️ 逆向高波動（僅宜單場）：${esc(bv.label)}</b>
               <span class="text-muted"> @${bv.book_odds.toFixed(2)}（${esc(an.contrarian.reason || "逆市場分歧")}）</span>
             </div>
             <div>
               <span class="text-gold">EV ${signedPct(bv.ev, 1)}</span>
               <span class="text-muted"> | 凱利 ${bv.kelly_pct.toFixed(1)}%${kellySuffix}</span>
             </div>
           </div>`
        : hasHiVolWarn
          ? `<div class="value-banner" style="background:var(--amber-bg); border-color:rgba(245,158,11,0.45);">
               <div>
                 <b class="text-gold">⚠️ 高波幅冷門訊號（嚴控注碼）：${esc(bv.label)}</b>
                 <span class="text-muted"> @${bv.book_odds.toFixed(2)}（勝率 ${pct(bv.model_prob)} · 公平 ${bv.fair_odds.toFixed(2)}）</span>
               </div>
               <div>
                 <span class="text-gold">EV ${signedPct(bv.ev, 1)}</span>
                 <span class="text-muted"> | 凱利 ${bv.kelly_pct.toFixed(1)}%${kellySuffix}</span>
               </div>
             </div>`
          : `<div class="value-banner">
               <div>
                 <b class="text-pos">${an.is_parlay_anchor ? "🛡️ 過關穩膽" : "💎 價值訊號"}：${esc(bv.label)}</b>
                 <span class="text-muted"> @${bv.book_odds.toFixed(2)}（勝率 ${pct(bv.model_prob)} · 公平 ${bv.fair_odds.toFixed(2)}）</span>
               </div>
               <div>
                 <span class="text-gold">EV ${signedPct(bv.ev, 1)}</span>
                 <span class="text-muted"> | 凱利 ${bv.kelly_pct.toFixed(1)}%${kellySuffix}</span>
               </div>
             </div>`
    : `<div class="value-banner neutral">
         <span>模型傾向：<b>${esc(an.top_pick.label)}</b> (${pct(an.top_pick.prob)})</span>
         <span>${item.odds.H ? "莊家賠率暫無明顯溢價" : "未附賠率 — 點擊下方手動輸入"}</span>
       </div>`;

  const tagsHtml = (an.rules.tags || [])
    .map((t) => `<span class="tag tag-${esc(t.tone)}">${esc(t.text)}</span>`)
    .join("");

  return `
    <div class="fixture-card ${hasVal ? "has-value" : ""}">
      <div class="fx-head">
        <div>
          <span class="league-badge">${esc(item.league_zh)}</span>
          <span style="margin-left:6px;">${esc(item.date)} ${item.time ? esc(item.time) + " HKT" : ""}</span>
        </div>
        <div style="display:flex; align-items:center; gap:6px;">
          <span class="text-muted">規則訊號 ${an.rules.signal_score}</span>
          <span class="grade-badge grade-${esc(an.grade)}">${esc(an.grade)} 級</span>
        </div>
      </div>

      <div class="fx-teams">
        <div class="team-box">
          <div class="team-name">${esc(zhTeam(an.home_team))}</div>
          <div class="team-meta">Elo ${an.elo.home} · ${renderFormDots(an.home_stats.form5)}</div>
        </div>
        <div class="vs-pill">VS</div>
        <div class="team-box away">
          <div class="team-name">${esc(zhTeam(an.away_team))}</div>
          <div class="team-meta">${renderFormDots(an.away_stats.form5)} · Elo ${an.elo.away}</div>
        </div>
      </div>

      <div class="prob-bar-wrap">
        <div class="prob-labels">
          <span style="color:#34d399;">主勝 ${hPct}% ${oddsH}</span>
          <span class="text-muted">和 ${dPct}% ${oddsD}</span>
          <span style="color:#38bdf8;">客勝 ${aPct}% ${oddsA}</span>
        </div>
        <div class="prob-bar">
          <div class="prob-h" style="width:${hPct}%"></div>
          <div class="prob-d" style="width:${dPct}%"></div>
          <div class="prob-a" style="width:${aPct}%"></div>
        </div>
      </div>

      <div class="fx-metrics">
        <div>
          <div class="fx-metric-lbl">預期入球 xG</div>
          <div class="fx-metric-val">${goals.xg_home} - ${goals.xg_away}</div>
        </div>
        <div>
          <div class="fx-metric-lbl">亞洲讓球線</div>
          <div class="fx-metric-val">${an.asian_handicap ? esc(an.asian_handicap.line_zh) : "-"}</div>
        </div>
        <div>
          <div class="fx-metric-lbl">大2.5 / 雙進</div>
          <div class="fx-metric-val">${pct(goals.over_25, 0)} / ${pct(goals.btts_yes, 0)}</div>
        </div>
        <div>
          <div class="fx-metric-lbl">${an.corners?.available ? "預期角球" : "最可能波膽"}</div>
          <div class="fx-metric-val">${an.corners?.available ? `${an.corners.exp_total} (${an.corners.exp_home}-${an.corners.exp_away})` : `${goals.top_scores[0]?.score || "-"} (${pct(goals.top_scores[0]?.prob, 0)})`}</div>
        </div>
      </div>

      ${bannerHtml}

      ${renderHalfTimeStrip(item)}

      ${renderLineupSection(item)}

      <div class="tags-row">${tagsHtml}</div>

      <div style="display:flex; justify-content:space-between; align-items:center; margin-top:2px;">
        <span class="text-muted" style="font-size:11px;">來源：${esc(item.source)}</span>
        <button type="button" class="btn btn-sm" onclick="openFixtureByIdx(${idx})">🔬 深入分析 / 自訂賠率</button>
      </div>
    </div>
  `;
}

async function openFixtureByIdx(idx) {
  const item = CURRENT_FIXTURES[idx];
  if (!item) return;
  const an = item.analysis;

  // Strict gender hard-isolation BEFORE touching or overwriting ANY form field
  const expectedGender = getLeagueExpectedGenderJS(item.league);
  const itemGender = detectFixtureGenderJS(item);
  if (!isGenderCompatibleJS(expectedGender, itemGender)) {
    const matchDesc = `${zhTeam(an?.home_team) || an?.home_team || "?"} vs ${zhTeam(an?.away_team) || an?.away_team || "?"}`;
    const msg = `🚫 性別不符已阻擋載入：偵測到「${matchDesc}」為女子賽事，與男足聯賽（${item.league || "?"}）不符，已保留既有表單數值且不覆蓋！`;
    const bar = document.getElementById("scan-status-bar");
    if (bar) {
      bar.style.display = "block";
      bar.dataset.source = "gender-block";
      bar.style.background = "var(--rose-bg)";
      bar.style.color = "var(--rose)";
      bar.textContent = msg;
    }
    showToast(msg, 5000);
    return;
  }

  switchTab("analyzer");
  clearAnalyzerOddsFields();
  document.getElementById("an-league").value = item.league;
  await loadAnalyzerTeams(an.home_team, an.away_team);
  document.getElementById("an-odd-h").value = item.odds?.H || "";
  document.getElementById("an-odd-d").value = item.odds?.D || "";
  document.getElementById("an-odd-a").value = item.odds?.A || "";
  const ouSel = document.getElementById("an-ou-line");
  if (ouSel) {
    const oln = item.odds?.OU_LINE;
    if (oln !== null && oln !== undefined) {
      const matchOpt = Array.from(ouSel.options).find((o) => Math.abs(Number(o.value) - Number(oln)) < 0.01);
      ouSel.value = matchOpt ? matchOpt.value : "2.5";
    } else {
      ouSel.value = "2.5";
    }
  }
  document.getElementById("an-odd-o25").value = item.odds?.O25 || "";
  document.getElementById("an-odd-u25").value = item.odds?.U25 || "";
  const ahSel = document.getElementById("an-ah-line");
  if (ahSel) {
    const ln = item.odds?.AH_LINE;
    if (ln !== null && ln !== undefined) {
      const optExists = Array.from(ahSel.options).some((o) => Number(o.value) === Number(ln));
      ahSel.value = optExists ? Array.from(ahSel.options).find((o) => Number(o.value) === Number(ln)).value : "AUTO";
    } else {
      ahSel.value = "AUTO";
    }
  }
  document.getElementById("an-odd-ahh").value = item.odds?.AHH || "";
  document.getElementById("an-odd-aha").value = item.odds?.AHA || "";
  const cSel = document.getElementById("an-corner-line");
  if (cSel) {
    const cln = item.odds?.CORNER_LINE;
    if (cln !== null && cln !== undefined) {
      const matchOpt = Array.from(cSel.options).find((o) => Math.abs(Number(o.value) - Number(cln)) < 0.01);
      cSel.value = matchOpt ? matchOpt.value : "AUTO";
    } else {
      cSel.value = "AUTO";
    }
  }
  const cO = document.getElementById("an-odd-co");
  const cU = document.getElementById("an-odd-cu");
  if (cO) cO.value = item.odds?.CO || "";
  if (cU) cU.value = item.odds?.CU || "";
  const htHEl = document.getElementById("an-odd-ht-h");
  const htDEl = document.getElementById("an-odd-ht-d");
  const htAEl = document.getElementById("an-odd-ht-a");
  const htOuSel = document.getElementById("an-ht-ou-line");
  const htOEl = document.getElementById("an-odd-ht-o");
  const htUEl = document.getElementById("an-odd-ht-u");
  if (htHEl) htHEl.value = item.odds?.HT_H || "";
  if (htDEl) htDEl.value = item.odds?.HT_D || "";
  if (htAEl) htAEl.value = item.odds?.HT_A || "";
  if (htOuSel) {
    const hln = item.odds?.HT_OU_LINE;
    if (hln !== null && hln !== undefined) {
      const mOpt = Array.from(htOuSel.options).find((o) => Math.abs(Number(o.value) - Number(hln)) < 0.01);
      htOuSel.value = mOpt ? mOpt.value : "AUTO";
    } else {
      htOuSel.value = "AUTO";
    }
  }
  if (htOEl) htOEl.value = item.odds?.HT_O || "";
  if (htUEl) htUEl.value = item.odds?.HT_U || "";
  await runMatchAnalysis();
}

async function onAnalyzerLeagueChange() {
  clearAnalyzerOddsFields();
  await loadAnalyzerTeams();
}

/* ---------------- Tab 2: Custom Matchup Analyzer ---------------- */
async function loadAnalyzerTeams(preHome = null, preAway = null) {
  await ensureReady();
  const league = document.getElementById("an-league").value;
  let allTeams = [];
  if (STATIC_SNAPSHOT) {
    allTeams = (STATIC_SNAPSHOT.rankings?.[league] || []).map((t) => t.team);
  } else {
    const data = await apiGet(`/api/teams?league=${encodeURIComponent(league)}`);
    const teams = (data.teams || []).map((t) => t.team);
    allTeams = teams.length ? teams : (data.all_teams || []);
  }
  if (preHome && !allTeams.includes(preHome)) allTeams.unshift(preHome);
  if (preAway && !allTeams.includes(preAway)) allTeams.push(preAway);

  const homeSel = document.getElementById("an-home");
  const awaySel = document.getElementById("an-away");

  homeSel.innerHTML = allTeams.map((t) => `<option value="${esc(t)}">${esc(zhTeamOption(t))}</option>`).join("");
  awaySel.innerHTML = allTeams.map((t) => `<option value="${esc(t)}">${esc(zhTeamOption(t))}</option>`).join("");

  if (preHome && allTeams.includes(preHome)) {
    homeSel.value = preHome;
  }
  if (preAway && allTeams.includes(preAway)) {
    awaySel.value = preAway;
  } else if (allTeams.length > 1) {
    awaySel.selectedIndex = 1;
  }
}

function swapTeams() {
  const h = document.getElementById("an-home");
  const a = document.getElementById("an-away");
  const tmp = h.value;
  h.value = a.value;
  a.value = tmp;
}

async function runMatchAnalysis() {
  const out = document.getElementById("analyzer-output");
  try {
    await ensureReady();
    const homeSel = document.getElementById("an-home");
    const awaySel = document.getElementById("an-away");
    if (homeSel.options.length === 0) {
      await loadAnalyzerTeams();
    }

    const league = document.getElementById("an-league").value;
    const home = homeSel.value;
    const away = awaySel.value;
    if (!home || !away || home === away) {
      showToast("請選擇兩支唔同嘅球隊");
      return;
    }

    const ouLineVal = Number(document.getElementById("an-ou-line")?.value || "2.5");
    const cLineRaw = document.getElementById("an-corner-line")?.value || "AUTO";
    const cLineVal = cLineRaw === "AUTO" ? null : Number(cLineRaw);
    const htLineRaw = document.getElementById("an-ht-ou-line")?.value || "AUTO";
    const htLineVal = htLineRaw === "AUTO" ? null : Number(htLineRaw);
    const htOddsObj = {
      htH: parseOptOdd(document.getElementById("an-odd-ht-h")?.value),
      htD: parseOptOdd(document.getElementById("an-odd-ht-d")?.value),
      htA: parseOptOdd(document.getElementById("an-odd-ht-a")?.value),
      htOuLine: htLineVal,
      htO: parseOptOdd(document.getElementById("an-odd-ht-o")?.value),
      htU: parseOptOdd(document.getElementById("an-odd-ht-u")?.value),
    };

    // Run non-blocking numeric sanity check on current form odds so abnormal/in-play values are always surfaced
    const formCheck = validateOddsSanity(readCurrentFormOdds());
    applyFieldValidationHighlights(formCheck);
    const bar = document.getElementById("scan-status-bar");
    if (bar && (formCheck.errors.length || formCheck.warnings.length) && bar.dataset.source !== "ocr") {
      bar.style.display = "block";
      bar.dataset.source = "form-check";
      if (formCheck.errors.length) {
        bar.style.background = "var(--rose-bg)";
        bar.style.color = "var(--rose)";
        bar.textContent = `⚠️ 賠率合理性異常警示（請手動核對標紅欄位）：\n• ${[...formCheck.errors, ...formCheck.warnings].join("\n• ")}`;
      } else {
        bar.style.background = "var(--amber-bg)";
        bar.style.color = "var(--gold)";
        bar.textContent = `⚠️ 賠率核對提示：\n• ${formCheck.warnings.join("\n• ")}`;
      }
    } else if (bar && bar.dataset.source === "form-check") {
      bar.style.display = "none";
      bar.dataset.source = "";
    }

    if (STATIC_SNAPSHOT) {
      const an = simulateStaticMatch(
        league,
        home,
        away,
        parseOptOdd(document.getElementById("an-odd-h").value),
        parseOptOdd(document.getElementById("an-odd-d").value),
        parseOptOdd(document.getElementById("an-odd-a").value),
        parseOptOdd(document.getElementById("an-odd-o25").value),
        parseOptOdd(document.getElementById("an-odd-u25").value),
        ouLineVal,
        parseOptLine(document.getElementById("an-ah-line")?.value),
        parseOptOdd(document.getElementById("an-odd-ahh")?.value),
        parseOptOdd(document.getElementById("an-odd-aha")?.value),
        cLineVal,
        parseOptOdd(document.getElementById("an-odd-co")?.value),
        parseOptOdd(document.getElementById("an-odd-cu")?.value),
        htOddsObj
      );
      if (!an) {
        out.innerHTML = `<div class="card empty-state">找不到 ${esc(home)} vs ${esc(away)} 嘅模型參數（可能係非現役球隊）。</div>`;
        out.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
      renderDetailedAnalysis(an);
      showToast(`✅ 已更新分析：${zhTeam(home)} vs ${zhTeam(away)}`);
      out.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }

    const params = new URLSearchParams({
      league,
      home,
      away,
      odds_h: document.getElementById("an-odd-h").value,
      odds_d: document.getElementById("an-odd-d").value,
      odds_a: document.getElementById("an-odd-a").value,
      ou_line: String(ouLineVal),
      odds_o25: document.getElementById("an-odd-o25").value,
      odds_u25: document.getElementById("an-odd-u25").value,
      ah_line: document.getElementById("an-ah-line")?.value || "AUTO",
      odds_ahh: document.getElementById("an-odd-ahh")?.value || "",
      odds_aha: document.getElementById("an-odd-aha")?.value || "",
      corner_line: cLineRaw,
      odds_co: document.getElementById("an-odd-co")?.value || "",
      odds_cu: document.getElementById("an-odd-cu")?.value || "",
      odds_ht_h: document.getElementById("an-odd-ht-h")?.value || "",
      odds_ht_d: document.getElementById("an-odd-ht-d")?.value || "",
      odds_ht_a: document.getElementById("an-odd-ht-a")?.value || "",
      ht_ou_line: htLineRaw,
      odds_ht_o: document.getElementById("an-odd-ht-o")?.value || "",
      odds_ht_u: document.getElementById("an-odd-ht-u")?.value || "",
    });

    out.innerHTML = `<div class="card empty-state">正在執行混合模型運算...</div>`;
    const res = await apiGet(`/api/match_analyze?${params.toString()}`);
    if (!res.ok) {
      out.innerHTML = `<div class="card empty-state">${esc(res.error)}</div>`;
      return;
    }
    renderDetailedAnalysis(res.analysis);
    showToast(`✅ 已更新分析：${zhTeam(home)} vs ${zhTeam(away)}`);
    out.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (e) {
    out.innerHTML = `<div class="card empty-state">分析發生錯誤：${esc(e.message)}</div>`;
    showToast(`分析出錯：${e.message}`);
  }
}

function renderHalfTimeDetailCard(an) {
  const ht = an?.halftime;
  if (!ht || !ht.available) return "";
  const htMktRows = (ht.markets || [])
    .map((m) => {
      const evCls = m.ev === null ? "text-muted" : (m.ev > 0 ? "text-pos" : "text-neg");
      const blendNote = m.market_blended
        ? `<div class="text-muted" style="font-size:10px;">50/50融合（純模型 ${pct(m.raw_model_prob)}）</div>`
        : "";
      return `
        <tr>
          <td><b>${esc(m.label)}</b>${blendNote}</td>
          <td><b>${pct(m.model_prob)}</b></td>
          <td>${m.fair_odds.toFixed(2)}</td>
          <td>${m.book_odds ? m.book_odds.toFixed(2) : "-"}</td>
          <td>${m.implied_prob ? pct(m.implied_prob) : "-"}</td>
          <td class="${evCls}">${m.ev !== null ? signedPct(m.ev) : "-"}</td>
          <td>${m.kelly_pct > 0 ? `<span class="text-gold">${m.kelly_pct.toFixed(2)}%</span>` : "-"}</td>
        </tr>`;
    })
    .join("");

  const htOuRows = (ht.ou_table || [])
    .map(
      (r) => `<tr ${Math.abs(r.line - (ht.ou_line || 1.0)) < 0.01 ? 'style="background:rgba(56,189,248,0.1);"' : ""}>
        <td><b>${esc(r.line_zh)} 球</b></td>
        <td class="text-pos">${pct(r.over_prob)}</td>
        <td><b>${r.over_fair.toFixed(2)}</b></td>
        <td class="text-muted">${pct(r.push_prob)}</td>
        <td style="color:#38bdf8; font-weight:700;">${pct(r.under_prob)}</td>
        <td><b>${r.under_fair.toFixed(2)}</b></td>
      </tr>`
    )
    .join("");

  const topScHtml = (ht.top_scores || [])
    .map((s) => `<span class="tag tag-slate">${esc(s.score)} (${pct(s.prob, 1)})</span>`)
    .join(" ");
  const tempoBadges = (ht.tempo_tags || [])
    .map((t) => `<span class="tag tag-${esc(t.tone)}">${esc(t.text)}</span>`)
    .join(" ");
  const htH = ht.home_tempo || {};
  const htA = ht.away_tempo || {};
  const hbv = ht.best_ht_bet;
  const htBanner =
    hbv && hbv.ev !== null && hbv.ev >= 0.04 && hbv.book_odds
      ? `<div class="value-banner" style="margin-bottom:12px;">
           <div>
             <b class="text-pos">💎 半場值博訊號（僅宜單場）：${esc(hbv.label)}</b>
             <span class="text-muted"> @${hbv.book_odds.toFixed(2)}（融合勝率 ${pct(hbv.model_prob)} · 公平 ${hbv.fair_odds.toFixed(2)}）</span>
           </div>
           <div>
             <span class="text-gold">EV ${signedPct(hbv.ev, 1)}</span>
             <span class="text-muted"> | 凱利 ${hbv.kelly_pct.toFixed(1)}%</span>
           </div>
         </div>`
      : "";

  return `
    <div class="card">
      <div class="card-title" style="flex-wrap:wrap;">
        <span>⏱️ 半場深度分析（半場主客和 FHA ／ 半場大細 FHL ／ 快慢熱節奏）</span>
        <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
          <span class="tag tag-sky">${esc(ht.model_source || "半場模型")}</span>
          ${tempoBadges}
        </div>
      </div>

      ${htBanner}

      <div class="fx-metrics" style="margin-bottom:12px;">
        <div>
          <div class="fx-metric-lbl">半場預期入球 (HT xG)</div>
          <div class="fx-metric-val">${ht.xg_home} - ${ht.xg_away}（合 ${ht.xg_total}）</div>
        </div>
        <div>
          <div class="fx-metric-lbl">半場主／和／客</div>
          <div class="fx-metric-val">${pct(ht.probs?.H, 0)} / ${pct(ht.probs?.D, 0)} / ${pct(ht.probs?.A, 0)}</div>
        </div>
        <div>
          <div class="fx-metric-lbl">半大 0.5 / 半大 1.5</div>
          <div class="fx-metric-val">${pct(ht.over_05, 0)} / ${pct(ht.over_15, 0)}</div>
        </div>
        <div>
          <div class="fx-metric-lbl">雙隊近5半場入/失（近10有球%）</div>
          <div class="fx-metric-val">${htH.ht_gf5 != null ? `${htH.ht_gf5}/${htH.ht_ga5}` : "-"} vs ${htA.ht_gf5 != null ? `${htA.ht_gf5}/${htA.ht_ga5}` : "-"}${htH.ht_o05_rate10 != null ? ` (${pct(htH.ht_o05_rate10, 0)}/${pct(htA.ht_o05_rate10, 0)})` : ""}</div>
        </div>
      </div>

      <div style="margin-bottom:12px; font-size:12px;">
        <span class="text-muted">最常見半場波膽：</span> ${topScHtml}
      </div>

      <div class="two-col">
        <div>
          <div style="font-size:13px; font-weight:700; margin-bottom:8px;">💰 半場盤口價值表（FHA / FHL · 50/50 融合）</div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th>選項</th><th>勝率</th><th>公平</th><th>賠率</th><th>去水</th><th>EV</th><th>凱利</th></tr>
              </thead>
              <tbody>${htMktRows}</tbody>
            </table>
          </div>
        </div>
        <div>
          <div style="font-size:13px; font-weight:700; margin-bottom:8px;">⚽ 半場大細公平賠率表（0.5 ～ 2.0 球）</div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th>半場線</th><th>半大%</th><th>半大公平</th><th>走盤%</th><th>半細%</th><th>半細公平</th></tr>
              </thead>
              <tbody>${htOuRows}</tbody>
            </table>
          </div>
        </div>
      </div>
    </div>`;
}

function renderDetailedAnalysis(an) {
  const ens = an.ensemble;
  const sub = an.submodels;
  const g = an.goals;

  const mat = g.score_matrix || [];
  let maxP = 0.01;
  mat.forEach((row) => row.forEach((v) => { if (v > maxP) maxP = v; }));

  let heatRows = "";
  for (let i = 0; i < mat.length; i++) {
    let cells = `<th>主 ${i}</th>`;
    for (let j = 0; j < mat[i].length; j++) {
      const p = mat[i][j];
      const alpha = Math.min(0.85, (p / maxP) * 0.78 + 0.04);
      const bg = i > j
        ? `rgba(16, 185, 129, ${alpha.toFixed(2)})`
        : i < j
          ? `rgba(56, 189, 248, ${alpha.toFixed(2)})`
          : `rgba(148, 163, 184, ${alpha.toFixed(2)})`;
      cells += `<td class="heatmap-cell" style="background:${bg}; color:#f8fafc;">${(p * 100).toFixed(1)}%</td>`;
    }
    heatRows += `<tr>${cells}</tr>`;
  }

  const mktRows = (an.markets || [])
    .map((m) => {
      const evCls = m.ev === null ? "text-muted" : (m.ev > 0 ? "text-pos" : "text-neg");
      const blendNote = m.market_blended
        ? `<div class="text-muted" style="font-size:10px;">50/50市場融合（純模型 ${pct(m.raw_model_prob)}）</div>`
        : "";
      const warnNote = m.high_odds_draw_or_longshot_warning
        ? `<div class="text-neg" style="font-size:10px;">⚠️ ${esc(m.risk_warnings?.[0] || "高賠和局／冷門極端EV，請人工覆核")}</div>`
        : m.risk_warnings?.length
          ? `<div class="text-gold" style="font-size:10px;">⚠️ ${esc(m.risk_warnings[0])}</div>`
          : "";
      const kellyHtml = m.kelly_pct > 0
        ? `<span class="text-gold">${m.kelly_pct.toFixed(2)}%</span>${m.kelly_discounted ? `<div class="text-muted" style="font-size:10px;">${esc(m.kelly_note || "高賠 0.5x 折減")}</div>` : ""}`
        : "-";
      return `
        <tr ${m.high_odds_draw_or_longshot_warning ? 'style="background:rgba(244,63,94,0.07);"' : ""}>
          <td><b>${esc(m.label)}</b>${blendNote}${warnNote}</td>
          <td><b>${pct(m.model_prob)}</b></td>
          <td>${m.fair_odds.toFixed(2)}</td>
          <td>${m.book_odds ? m.book_odds.toFixed(2) : "-"}</td>
          <td>${m.implied_prob ? pct(m.implied_prob) : "-"}</td>
          <td class="${evCls}">${m.ev !== null ? signedPct(m.ev) : "-"}</td>
          <td>${kellyHtml}</td>
        </tr>`;
    })
    .join("");

  const dimHtml = (an.rules.dimensions || [])
    .map((d) => {
      const color = d.score >= 55 ? "#10b981" : d.score <= 45 ? "#38bdf8" : "#94a3b8";
      return `
        <div class="dim-row">
          <span>${esc(d.name)}</span>
          <div class="dim-track">
            <div class="dim-mid"></div>
            <div class="dim-fill" style="width:${d.score}%; background:${color};"></div>
          </div>
          <span style="text-align:right; font-weight:700;">${d.score.toFixed(0)}</span>
        </div>`;
    })
    .join("");

  const mlMax = Math.max(0.2, ...(an.ml_explain || []).map((x) => Math.abs(x.impact)));
  const mlHtml = (an.ml_explain || [])
    .map((x) => {
      const width = Math.min(100, (Math.abs(x.impact) / mlMax) * 100);
      const favorsHome = x.impact >= 0;
      const color = favorsHome ? "#10b981" : "#38bdf8";
      return `
        <div class="dim-row">
          <span>${esc(x.label)}</span>
          <div class="dim-track">
            <div class="dim-fill" style="width:${width.toFixed(0)}%; background:${color};"></div>
          </div>
          <span style="text-align:right; color:${color}; font-weight:700;">${favorsHome ? "+" : ""}${x.impact.toFixed(2)}</span>
        </div>`;
    })
    .join("");

  const renderRecentTable = (title, matches) => `
    <div class="card">
      <div class="card-title">${esc(zhTeam(title))}（近 5 場）</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>日期</th><th>對手</th><th>主/客</th><th>比數</th><th>賽果</th></tr></thead>
          <tbody>
            ${(matches || [])
              .map(
                (r) => `<tr>
                  <td class="text-muted">${esc(r.date)}</td>
                  <td>${esc(zhTeam(r.opponent))}</td>
                  <td>${r.venue === "H" ? "主" : "客"}</td>
                  <td><b>${r.gf}-${r.ga}</b></td>
                  <td><span class="form-dot form-${r.res}">${r.res}</span></td>
                </tr>`
              )
              .join("") || `<tr><td colspan="5" class="text-muted">暫無紀錄</td></tr>`}
          </tbody>
        </table>
      </div>
    </div>`;

  const h2hRows = (an.h2h || [])
    .map(
      (r) => `<tr>
        <td class="text-muted">${esc(r.date)}</td>
        <td>${esc(zhTeam(r.home))}</td>
        <td><b>${r.hg} - ${r.ag}</b></td>
        <td>${esc(zhTeam(r.away))}</td>
      </tr>`
    )
    .join("");

  document.getElementById("analyzer-output").innerHTML = `
    <div class="card">
      <div class="fx-teams" style="margin-bottom:14px;">
        <div class="team-box">
          <div class="team-name" style="font-size:19px;">${esc(zhTeam(an.home_team))} <span class="text-muted" style="font-size:12px;">(主)</span></div>
          <div class="team-meta">Elo ${an.elo.home} · 規則分 ${an.rules.home_rule_score} · ${renderFormDots(an.home_stats.form5)}</div>
        </div>
        <div style="text-align:center;">
          <div style="font-size:20px; font-weight:800;">${g.xg_home} <span class="text-muted">:</span> ${g.xg_away}</div>
          <div class="text-muted" style="font-size:11px;">Poisson 預期入球</div>
        </div>
        <div class="team-box away">
          <div class="team-name" style="font-size:19px;"><span class="text-muted" style="font-size:12px;">(客)</span> ${esc(zhTeam(an.away_team))}</div>
          <div class="team-meta">${renderFormDots(an.away_stats.form5)} · 規則分 ${an.rules.away_rule_score} · Elo ${an.elo.away}</div>
        </div>
      </div>

      <div class="tags-row" style="margin-bottom:14px;">
        ${(an.rules.tags || []).map((t) => `<span class="tag tag-${esc(t.tone)}">${esc(t.text)}</span>`).join("")}
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>模型 / 來源</th>
              <th>主勝 (${esc(zhTeam(an.home_team))})</th>
              <th>和局</th>
              <th>客勝 (${esc(zhTeam(an.away_team))})</th>
              <th>大球 2.5</th>
              <th>雙進 BTTS</th>
            </tr>
          </thead>
          <tbody>
            <tr style="background:rgba(16,185,129,0.08);">
              <td><b>⭐ 混合綜合模型</b></td>
              <td class="text-pos">${pct(ens.H)}</td>
              <td><b>${pct(ens.D)}</b></td>
              <td style="color:#38bdf8; font-weight:700;">${pct(ens.A)}</td>
              <td><b>${pct(g.over_25)}</b></td>
              <td><b>${pct(g.btts_yes)}</b></td>
            </tr>
            <tr>
              <td>Dixon-Coles Poisson</td>
              <td>${pct(sub.poisson.H)}</td>
              <td>${pct(sub.poisson.D)}</td>
              <td>${pct(sub.poisson.A)}</td>
              <td>${pct(g.over_25)}</td>
              <td>${pct(g.btts_yes)}</td>
            </tr>
            <tr>
              <td>動態 Elo 模型</td>
              <td>${pct(sub.elo.H)}</td>
              <td>${pct(sub.elo.D)}</td>
              <td>${pct(sub.elo.A)}</td>
              <td class="text-muted">-</td>
              <td class="text-muted">-</td>
            </tr>
            <tr>
              <td>邏輯回歸 ML 模型</td>
              <td>${pct(sub.ml.H)}</td>
              <td>${pct(sub.ml.D)}</td>
              <td>${pct(sub.ml.A)}</td>
              <td class="text-muted">-</td>
              <td class="text-muted">-</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-title">💰 全盤口價值分析 (1X2 / 50-50市場融合大小球 / 亞洲讓球盤 / 角球)</div>
      ${
        an.match_risk?.cup_or_mismatch_warning
          ? `<div class="value-banner" style="margin-bottom:10px; background:var(--amber-bg); border-color:rgba(245,158,11,0.45);">
               <span><b class="text-gold">🏆 盃賽／強弱懸殊修正提示</b></span>
               <span class="text-muted">${esc(an.match_risk.note)}</span>
             </div>`
          : ""
      }
      ${
        an.high_odds_draw_or_longshot_warning
          ? `<div class="value-banner" style="margin-bottom:12px; background:var(--rose-bg); border-color:rgba(244,63,94,0.5);">
               <span><b class="text-neg">⚠️ 高賠和局／高賠冷門 EV 虛高警示（已禁止標為過關穩膽，凱利已套用 0.5x 保守折減）</b></span>
               <span class="text-muted">${esc(an.best_value_bet?.risk_warnings?.join("；") || "請人工覆核賠率來源與模型對和局之非線性高估")}</span>
             </div>`
          : an.contrarian?.is_volatile
            ? `<div class="value-banner" style="margin-bottom:12px; background:var(--rose-bg); border-color:rgba(244,63,94,0.45);">
                 <span><b class="text-neg">⚠️ 逆向高波動（僅宜單場，已排除出過關穩膽清單）</b></span>
                 <span class="text-muted">原因：${esc(an.contrarian.reason)}</span>
               </div>`
            : an.is_parlay_anchor && an.best_value_bet
              ? `<div class="value-banner" style="margin-bottom:12px;">
                   <span><b class="text-pos">🛡️ 過關穩膽檢驗通過</b>（勝率 ${pct(an.best_value_bet.model_prob)} ≥ 55% · EV ${signedPct(an.best_value_bet.ev, 1)} ≥ +6% · 非逆向/非高賠和局）</span>
                   <span class="text-muted">預期總入球 ${(g.xg_home + g.xg_away).toFixed(2)} 球</span>
                 </div>`
              : an.best_value_bet && an.contrarian?.parlay_anchor_reject_reasons?.length
                ? `<div class="value-banner neutral" style="margin-bottom:12px;">
                     <span>未列為 🛡️ 過關穩膽（僅供單場參考）</span>
                     <span class="text-muted">原因：${esc(an.contrarian.parlay_anchor_reject_reasons.join("；"))}</span>
                   </div>`
                : ""
      }
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>選項</th>
              <th>模型勝率</th>
              <th>公平賠率</th>
              <th>輸入/莊家賠率</th>
              <th>去水隱含</th>
              <th>期望值 EV</th>
              <th>1/4 凱利</th>
            </tr>
          </thead>
          <tbody>${mktRows}</tbody>
        </table>
      </div>
    </div>

    ${renderHalfTimeDetailCard(an)}

    <div class="two-col">
      ${
        g.ou_table && g.ou_table.length
          ? `<div class="card">
              <div class="card-title">⚽ 馬會全線口大小球公平賠率表（1.5 ～ 3.5 球）</div>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr><th>球盤線</th><th>大球勝率</th><th>大球公平賠</th><th>走盤率</th><th>細球勝率</th><th>細球公平賠</th></tr>
                  </thead>
                  <tbody>
                    ${g.ou_table
                      .map(
                        (r) => `<tr ${Math.abs(r.line - (g.ou_line || 2.5)) < 0.01 ? 'style="background:rgba(56,189,248,0.1);"' : ""}>
                          <td><b>${esc(r.line_zh)} 球</b></td>
                          <td class="text-pos">${pct(r.over_prob)}</td>
                          <td><b>${r.over_fair.toFixed(2)}</b></td>
                          <td class="text-muted">${pct(r.push_prob)}</td>
                          <td style="color:#38bdf8; font-weight:700;">${pct(r.under_prob)}</td>
                          <td><b>${r.under_fair.toFixed(2)}</b></td>
                        </tr>`
                      )
                      .join("")}
                  </tbody>
                </table>
              </div>
            </div>`
          : ""
      }

      ${
        an.corners && an.corners.available
          ? `<div class="card">
              <div class="card-title">🚩 角球專項預測（預期總角球 ${an.corners.exp_total} 個）</div>
              <div class="fx-metrics" style="margin-bottom:12px;">
                <div>
                  <div class="fx-metric-lbl">${esc(zhTeam(an.home_team))} 預期角球</div>
                  <div class="fx-metric-val text-pos">${an.corners.exp_home} 個</div>
                </div>
                <div>
                  <div class="fx-metric-lbl">${esc(zhTeam(an.away_team))} 預期角球</div>
                  <div class="fx-metric-val" style="color:#38bdf8;">${an.corners.exp_away} 個</div>
                </div>
                <div>
                  <div class="fx-metric-lbl">主／和／客角球多</div>
                  <div class="fx-metric-val">${pct(an.corners.home_more, 0)} / ${pct(an.corners.tie, 0)} / ${pct(an.corners.away_more, 0)}</div>
                </div>
                <div>
                  <div class="fx-metric-lbl">雙隊近5場博角</div>
                  <div class="fx-metric-val">${an.home_stats.cf5 ?? "-"} vs ${an.away_stats.cf5 ?? "-"}</div>
                </div>
              </div>
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr><th>總角球線</th><th>大角勝率</th><th>大角公平賠</th><th>細角勝率</th><th>細角公平賠</th></tr>
                  </thead>
                  <tbody>
                    ${(an.corners.lines_table || [])
                      .map(
                        (r) => `<tr ${Math.abs(r.line - an.corners.line) < 0.01 ? 'style="background:rgba(245,158,11,0.12);"' : ""}>
                          <td><b>${esc(r.line_zh)} 角</b></td>
                          <td class="text-pos">${pct(r.over_prob)}</td>
                          <td><b>${r.over_fair.toFixed(2)}</b></td>
                          <td style="color:#38bdf8; font-weight:700;">${pct(r.under_prob)}</td>
                          <td><b>${r.under_fair.toFixed(2)}</b></td>
                        </tr>`
                      )
                      .join("")}
                  </tbody>
                </table>
              </div>
            </div>`
          : `<div class="card">
              <div class="card-title">🚩 角球專項預測</div>
              <div class="empty-state" style="padding:24px 10px;">本賽事（歐聯／歐霸／日職／澳職）免費歷史源暫無角球紀錄；英超、西甲、意甲、德甲、英冠、英甲、西乙及英西德意國內盃賽均提供完整負二項分佈角球模型。</div>
            </div>`
      }
    </div>

    ${
      an.asian_handicap
        ? `<div class="card">
            <div class="card-title">⚖️ 亞洲讓球盤詳細分佈（當前評估：${esc(zhTeam(an.home_team))} ${esc(an.asian_handicap.line_zh)}）</div>
            <div class="fx-metrics" style="margin-bottom:12px;">
              <div>
                <div class="fx-metric-lbl">主盤全贏 / 贏半</div>
                <div class="fx-metric-val text-pos">${pct(an.asian_handicap.home_eval.p_win)} / ${pct(an.asian_handicap.home_eval.p_half_win)}</div>
              </div>
              <div>
                <div class="fx-metric-lbl">走盤退本 (Push)</div>
                <div class="fx-metric-val">${pct(an.asian_handicap.home_eval.p_push)}</div>
              </div>
              <div>
                <div class="fx-metric-lbl">主盤輸半 / 全輸</div>
                <div class="fx-metric-val text-neg">${pct(an.asian_handicap.home_eval.p_half_loss)} / ${pct(an.asian_handicap.home_eval.p_loss)}</div>
              </div>
              <div>
                <div class="fx-metric-lbl">模型平衡盤口</div>
                <div class="fx-metric-val text-gold">${esc(formatAhZh(an.asian_handicap.recommended_line))}</div>
              </div>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>主隊盤口 (${esc(zhTeam(an.home_team))})</th>
                    <th>主贏盤率</th>
                    <th>主公平賠率</th>
                    <th>走盤率</th>
                    <th>客隊盤口 (${esc(zhTeam(an.away_team))})</th>
                    <th>客贏盤率</th>
                    <th>客公平賠率</th>
                  </tr>
                </thead>
                <tbody>
                  ${(an.asian_handicap.lines_table || [])
                    .map(
                      (r) => `<tr ${Math.abs(r.home_line - an.asian_handicap.line) < 0.01 ? 'style="background:rgba(56,189,248,0.1);"' : ""}>
                        <td><b>${esc(r.home_line_zh)}</b></td>
                        <td class="text-pos">${pct(r.home_prob)}</td>
                        <td><b>${r.home_fair.toFixed(2)}</b></td>
                        <td class="text-muted">${pct(r.push_prob)}</td>
                        <td><b>${esc(r.away_line_zh)}</b></td>
                        <td style="color:#38bdf8; font-weight:700;">${pct(r.away_prob)}</td>
                        <td><b>${r.away_fair.toFixed(2)}</b></td>
                      </tr>`
                    )
                    .join("")}
                </tbody>
              </table>
            </div>
          </div>`
        : ""
    }

    <div class="two-col">
      <div class="card">
        <div class="card-title">🎯 Poisson 波膽機率熱力圖 (綠=主勝 / 灰=和 / 藍=客勝)</div>
        <div class="table-wrap">
          <table class="heatmap-table">
            <thead>
              <tr><th>主＼客</th><th>客0</th><th>客1</th><th>客2</th><th>客3</th><th>客4</th><th>客5</th></tr>
            </thead>
            <tbody>${heatRows}</tbody>
          </table>
        </div>
        <div style="margin-top:12px; font-size:12px; color:var(--text-muted);">
          最可能波膽 Top 5：
          ${(g.top_scores || [])
            .slice(0, 5)
            .map((s) => `<span class="tag tag-slate" style="margin-right:4px;">${s.score} (${pct(s.prob, 1)})</span>`)
            .join("")}
        </div>
      </div>

      <div class="card">
        <div class="card-title">🧠 可解釋規則評分（&gt;50 利主隊，&lt;50 利客隊）</div>
        ${dimHtml}
        ${
          mlHtml
            ? `<div class="card-title" style="margin-top:18px;">🤖 ML 特徵貢獻拆解（正值利主隊，負值利客隊）</div>${mlHtml}`
            : `<p class="text-muted" style="font-size:12px; margin-top:14px;">註：即將開賽賽事會顯示完整 ML 特徵拆解；任意自訂對賽在手機雲端版以 Poisson ＋ Elo ＋ 規則即時運算。</p>`
        }
      </div>
    </div>

    <div class="two-col">
      ${renderRecentTable(an.home_team, an.home_stats.recent5_matches)}
      ${renderRecentTable(an.away_team, an.away_stats.recent5_matches)}
    </div>

    <div class="card">
      <div class="card-title">⚔️ 歷史對賽往績 (H2H)</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>日期</th><th>主隊</th><th>比數</th><th>客隊</th></tr></thead>
          <tbody>${h2hRows || `<tr><td colspan="4" class="text-muted">近季暫無交手紀錄</td></tr>`}</tbody>
        </table>
      </div>
    </div>
  `;
}

/* ---------------- Tab 3: Team Power Rankings ---------------- */
async function loadRankings() {
  await ensureReady();
  const league = document.getElementById("rank-league").value;
  const tbody = document.getElementById("rankings-tbody");
  if (STATIC_SNAPSHOT) {
    RANKINGS_DATA = STATIC_SNAPSHOT.rankings?.[league] || [];
    RANKINGS_SORT = { key: "elo", asc: false };
    renderRankingsTable();
    return;
  }
  tbody.innerHTML = `<tr><td colspan="13" class="empty-state">載入戰力榜中...</td></tr>`;
  const res = await apiGet(`/api/teams?league=${encodeURIComponent(league)}`);
  RANKINGS_DATA = res.teams || [];
  RANKINGS_SORT = { key: "elo", asc: false };
  renderRankingsTable();
}

function sortRankings(key) {
  if (RANKINGS_SORT.key === key) {
    RANKINGS_SORT.asc = !RANKINGS_SORT.asc;
  } else {
    RANKINGS_SORT.key = key;
    RANKINGS_SORT.asc = key === "team" || key === "rank" || key === "defense";
  }
  renderRankingsTable();
}

function renderRankingsTable() {
  const tbody = document.getElementById("rankings-tbody");
  const league = document.getElementById("rank-league").value;
  if (!RANKINGS_DATA.length) {
    tbody.innerHTML = `<tr><td colspan="13" class="empty-state">暫無數據，請先更新數據。</td></tr>`;
    return;
  }
  const sorted = [...RANKINGS_DATA].sort((a, b) => {
    const va = a[RANKINGS_SORT.key] ?? -999;
    const vb = b[RANKINGS_SORT.key] ?? -999;
    if (typeof va === "string") {
      return RANKINGS_SORT.asc ? va.localeCompare(vb) : vb.localeCompare(va);
    }
    return RANKINGS_SORT.asc ? va - vb : vb - va;
  });

  RANKINGS_SORTED_VIEW = sorted;
  tbody.innerHTML = sorted
    .map(
      (t, idx) => `
      <tr style="cursor:pointer;" onclick="quickInspectTeam('${esc(league)}', ${idx})">
        <td class="text-muted">${t.rank}</td>
        <td><b>${esc(zhTeam(t.team))}</b> <span class="text-muted" style="font-size:11px;">${zhTeam(t.team) !== t.team ? esc(t.team) : ""}</span></td>
        <td class="text-gold">${t.elo.toFixed(1)}</td>
        <td class="${t.attack >= 1.15 ? "text-pos" : ""}">${t.attack.toFixed(2)}</td>
        <td class="${t.defense <= 0.88 ? "text-pos" : (t.defense >= 1.15 ? "text-neg" : "")}">${t.defense.toFixed(2)}</td>
        <td>${renderFormDots(t.form5)}</td>
        <td><b>${t.ppg5.toFixed(2)}</b></td>
        <td>${t.gf5.toFixed(1)} / ${t.ga5.toFixed(1)}</td>
        <td>${pct(t.sot_ratio5, 1)}</td>
        <td>${t.home_ppg.toFixed(2)}</td>
        <td>${t.away_ppg.toFixed(2)}</td>
        <td>${pct(t.o25_rate10, 0)}</td>
        <td>${pct(t.btts_rate10, 0)}</td>
        <td>${t.cf5 !== null && t.cf5 !== undefined ? `${t.cf5.toFixed(1)} / ${t.ca5.toFixed(1)}` : "-"}</td>
        <td>${t.co95_rate10 !== null && t.co95_rate10 !== undefined ? pct(t.co95_rate10, 0) : "-"}</td>
      </tr>`
    )
    .join("");
}

let RANKINGS_SORTED_VIEW = [];

async function quickInspectTeam(league, idx) {
  const t = RANKINGS_SORTED_VIEW[idx];
  if (!t) return;
  switchTab("analyzer");
  document.getElementById("an-league").value = league;
  await loadAnalyzerTeams(t.team, null);
  showToast(`已載入 ${zhTeam(t.team)} 至對戰分析器，請選擇客隊後點擊「即時分析」`);
}

/* ---------------- Tab 4: Walk-Forward Backtest Lab ---------------- */
function updateBacktestSeasons() {
  if (!APP_STATUS || !APP_STATUS.leagues) return;
  const lg = document.getElementById("bt-league").value;
  const info = APP_STATUS.leagues.find((x) => x.code === lg);
  const sel = document.getElementById("bt-season");
  const seasons = info?.seasons || [];
  sel.innerHTML =
    `<option value="ALL">全部已載入賽季 (${seasons.join(", ") || "-"})</option>` +
    seasons
      .map((s) => {
        const label = s.includes("/") || (s.length === 4 && s.startsWith("20"))
          ? `${s} 賽季`
          : `20${s.slice(0, 2)}-20${s.slice(2)} 賽季 (${s})`;
        return `<option value="${esc(s)}">${esc(label)}</option>`;
      })
      .join("");
}

async function runBacktest() {
  await ensureReady();
  const out = document.getElementById("backtest-output");

  if (STATIC_SNAPSHOT) {
    const lg = document.getElementById("bt-league").value;
    const rawMkt = document.getElementById("bt-market").value;
    const mkt = rawMkt === "OU25" ? "OU25" : (rawMkt === "AH" ? "AH" : "1X2");
    const key = `${lg}_${mkt}`;
    const res = STATIC_SNAPSHOT.backtests?.[key];
    if (!res) {
      out.innerHTML = `<div class="card empty-state">雲端快照暫無 ${esc(key)} 回測結果。</div>`;
      return;
    }
    renderBacktestResult(res, true);
    return;
  }

  const btn = document.getElementById("btn-run-bt");
  btn.disabled = true;
  btn.innerHTML = `<span class="spinner"></span><span>逐場回測演算中...</span>`;
  out.innerHTML = `<div class="card empty-state">正在執行嚴格時間序 Walk-Forward 回測...</div>`;

  try {
    const payload = {
      league: document.getElementById("bt-league").value,
      season_filter: document.getElementById("bt-season").value,
      market: document.getElementById("bt-market").value,
      min_ev: Number(document.getElementById("bt-min-ev").value) / 100.0,
      min_odds: Number(document.getElementById("bt-min-odds").value),
      max_odds: Number(document.getElementById("bt-max-odds").value),
      staking: document.getElementById("bt-staking").value,
    };
    const res = await apiPost("/api/backtest", payload);
    if (!res.ok) {
      out.innerHTML = `<div class="card empty-state">${esc(res.error)}</div>`;
      return;
    }
    renderBacktestResult(res, false);
  } catch (e) {
    out.innerHTML = `<div class="card empty-state">回測發生錯誤：${esc(e.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.innerHTML = `<span>🚀 執行 Walk-Forward 回測</span>`;
  }
}

function buildEquitySvg(curve, initialBankroll) {
  if (!curve || curve.length < 2) {
    return `<div class="empty-state">符合條件嘅歷史下注場次少於 2 場（例如歐聯／歐霸免費歷史數據暫不含歷史莊家賠率，或可調低 EV% 門檻）。但模型仍已訓練完成，可喺「自訂對戰」手動輸入馬會賠率即時算 EV！</div>`;
  }
  const W = 900, H = 250, padL = 54, padR = 20, padT = 18, padB = 30;
  const vals = [initialBankroll, ...curve.map((c) => c.bankroll)];
  const minV = Math.min(...vals) * 0.985;
  const maxV = Math.max(...vals) * 1.015;
  const range = Math.max(1e-3, maxV - minV);

  const pts = [{ bet_no: 0, date: "Start", bankroll: initialBankroll }, ...curve];
  const xOf = (i) => padL + (i / (pts.length - 1)) * (W - padL - padR);
  const yOf = (v) => padT + (1 - (v - minV) / range) * (H - padT - padB);

  const polyPoints = pts.map((p, i) => `${xOf(i).toFixed(1)},${yOf(p.bankroll).toFixed(1)}`).join(" ");
  const lastVal = pts[pts.length - 1].bankroll;
  const lineColor = lastVal >= initialBankroll ? "#10b981" : "#f43f5e";
  const baseY = yOf(initialBankroll);

  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((t) => {
    const v = minV + t * range;
    const y = yOf(v);
    return `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="#1e2d4a" stroke-dasharray="3,3" />
      <text x="${padL - 8}" y="${(y + 4).toFixed(1)}" fill="#93a7c8" font-size="11" text-anchor="end">${v.toFixed(1)}</text>`;
  }).join("");

  const areaPath =
    `M ${xOf(0).toFixed(1)},${yOf(pts[0].bankroll).toFixed(1)} ` +
    pts.map((p, i) => `L ${xOf(i).toFixed(1)},${yOf(p.bankroll).toFixed(1)}`).join(" ") +
    ` L ${xOf(pts.length - 1).toFixed(1)},${(H - padB).toFixed(1)} L ${xOf(0).toFixed(1)},${(H - padB).toFixed(1)} Z`;

  return `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:auto; display:block;">
      <defs>
        <linearGradient id="eqGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${lineColor}" stop-opacity="0.32" />
          <stop offset="100%" stop-color="${lineColor}" stop-opacity="0.01" />
        </linearGradient>
      </defs>
      ${yTicks}
      <line x1="${padL}" y1="${baseY.toFixed(1)}" x2="${W - padR}" y2="${baseY.toFixed(1)}" stroke="#64748b" stroke-width="1.2" stroke-dasharray="5,4" />
      <path d="${areaPath}" fill="url(#eqGrad)" />
      <polyline fill="none" stroke="${lineColor}" stroke-width="2.4" points="${polyPoints}" />
      <text x="${padL}" y="${H - 8}" fill="#93a7c8" font-size="11">${esc(pts[1]?.date || "")}</text>
      <text x="${W - padR}" y="${H - 8}" fill="#93a7c8" font-size="11" text-anchor="end">${esc(pts[pts.length - 1]?.date || "")}（第 ${pts[pts.length - 1].bet_no} 注）</text>
    </svg>`;
}

function renderBacktestResult(res, isStaticPreset) {
  const s = res.summary;
  const roiCls = s.roi_pct >= 0 ? "text-pos" : "text-neg";
  const profCls = s.net_profit >= 0 ? "text-pos" : "text-neg";

  const staticNote = isStaticPreset
    ? `<div class="value-banner neutral" style="margin-bottom:14px;">
         <span>☁️ <b>手機雲端版</b>顯示各聯賽標準 Walk-Forward 預跑回測（EV ≥ 4%、賠率 1.45–4.20、固定 1u 注碼）。</span>
         <span>自訂進階參數可於電腦本機版執行。</span>
       </div>`
    : "";

  const betRows = (res.recent_bets || [])
    .map(
      (b) => `
      <tr>
        <td class="text-muted">${esc(b.date)}</td>
        <td>${esc(zhTeam(b.home))} vs ${esc(zhTeam(b.away))}</td>
        <td><b>${esc(b.score)}</b></td>
        <td><span class="league-badge">${esc(b.market)} ${esc(b.selection)}</span></td>
        <td>${pct(b.model_prob)}</td>
        <td>${b.odds.toFixed(2)}</td>
        <td class="text-gold">${signedPct(b.ev)}</td>
        <td>${b.stake.toFixed(2)}u</td>
        <td>${
          b.outcome === "HW"
            ? `<span class="text-pos">贏半</span>`
            : b.outcome === "P"
              ? `<span class="text-muted">走盤</span>`
              : b.outcome === "HL"
                ? `<span class="text-neg">輸半</span>`
                : b.won
                  ? `<span class="text-pos">贏</span>`
                  : `<span class="text-neg">輸</span>`
        }</td>
        <td class="${b.profit >= 0 ? "text-pos" : "text-neg"}">${b.profit >= 0 ? "+" : ""}${b.profit.toFixed(2)}u</td>
        <td>${b.bankroll.toFixed(2)}u</td>
      </tr>`
    )
    .join("");

  document.getElementById("backtest-output").innerHTML = `
    ${staticNote}
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">回測 ROI</div>
        <div class="kpi-value ${roiCls}">${s.roi_pct >= 0 ? "+" : ""}${s.roi_pct.toFixed(2)}%</div>
        <div class="kpi-sub">總投注額 ${s.total_staked.toFixed(1)}u</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">淨盈虧 / 期末資金</div>
        <div class="kpi-value ${profCls}">${s.net_profit >= 0 ? "+" : ""}${s.net_profit.toFixed(2)}u</div>
        <div class="kpi-sub">起始 100u → 期末 ${s.final_bankroll.toFixed(2)}u</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">勝率 / 下注場次</div>
        <div class="kpi-value">${s.win_rate_pct.toFixed(1)}%</div>
        <div class="kpi-sub">${s.wins} 勝 ${s.losses} 負（共 ${s.total_bets} 注，均賠 ${s.avg_odds.toFixed(2)}）</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">最大回撤 (Max Drawdown)</div>
        <div class="kpi-value text-neg">-${s.max_drawdown_pct.toFixed(2)}%</div>
        <div class="kpi-sub">已評估樣本 ${s.evaluated_matches} 場</div>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <div class="card-title">📈 資金曲線 (Equity Curve — 虛線為 100u 起始本金)</div>
        <div class="chart-box">${buildEquitySvg(res.equity_curve, s.initial_bankroll)}</div>
      </div>
      <div class="card">
        <div class="card-title">🎯 模型機率校準度 vs 莊家基準 (越低越準)</div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>指標</th><th>本系統混合模型</th><th>莊家去水基準</th></tr>
            </thead>
            <tbody>
              <tr>
                <td><b>Brier Score</b>（越低越好）</td>
                <td><b>${s.model_brier ?? "-"}</b></td>
                <td>${s.book_brier ?? "-"}</td>
              </tr>
              <tr>
                <td><b>Log-Loss</b>（越低越好）</td>
                <td><b>${s.model_logloss ?? "-"}</b></td>
                <td>${s.book_logloss ?? "-"}</td>
              </tr>
              <tr>
                <td><b>最高機率命中率</b></td>
                <td><b>${s.model_acc_pct !== null ? s.model_acc_pct + "%" : "-"}</b></td>
                <td>${s.book_acc_pct !== null ? s.book_acc_pct + "%" : "-"}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="text-muted" style="font-size:12px; margin-top:12px;">
          嚴格 Walk-Forward 機制：每場預測只用歷史過去數據與真實莊家賠率結算，絕無未來數據洩漏。
        </p>
      </div>
    </div>

    <div class="card">
      <div class="card-title">🧾 歷史模擬下注紀錄（最近 ${res.recent_bets.length} 筆）</div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>日期</th><th>對賽</th><th>賽果</th><th>盤口</th><th>模型勝率</th>
              <th>賠率</th><th>EV</th><th>注碼</th><th>結果</th><th>盈虧</th><th>結餘</th>
            </tr>
          </thead>
          <tbody>${betRows || `<tr><td colspan="11" class="empty-state">暫無符合條件之紀錄</td></tr>`}</tbody>
        </table>
      </div>
    </div>
  `;
}

/* ---------------- Screenshot Vision OCR (OpenRouter Free Vision — HK No-VPN) ---------------- */
const OR_KEY_STORAGE = "fq_openrouter_api_key";
const OR_FREE_VISION_MODELS = [
  "google/gemma-4-26b-a4b-it:free",
  "google/gemma-4-31b-it:free",
  "nvidia/nemotron-3.5-super-vl:free",
  "meta/muse-ember-1.1:free",
  "openrouter/free",
];

function refreshKeyBadge() {
  const badge = document.getElementById("or-key-badge");
  if (!badge) return;
  const saved = (localStorage.getItem(OR_KEY_STORAGE) || "").trim();
  badge.textContent = saved ? "Key 已設定 ✅" : "設定免費 Key";
}

function toggleApiKeyBox(forceOpen = null) {
  const box = document.getElementById("or-key-box");
  if (!box) return;
  const show = forceOpen !== null ? forceOpen : box.style.display === "none";
  box.style.display = show ? "block" : "none";
  if (show) {
    const inp = document.getElementById("or-api-key-input");
    if (inp) inp.value = localStorage.getItem(OR_KEY_STORAGE) || "";
  }
}

function saveOpenRouterKey() {
  const inp = document.getElementById("or-api-key-input");
  const val = (inp?.value || "").trim();
  if (!val || val.length < 12) {
    showToast("請貼上完整嘅 OpenRouter API Key（sk-or-v1-...）");
    return;
  }
  localStorage.setItem(OR_KEY_STORAGE, val);
  refreshKeyBadge();
  toggleApiKeyBox(false);
  showToast("✅ API Key 已安全儲存於你手機本機！而家可以按「📸 上載馬會截圖」");
}

function clearOpenRouterKey() {
  localStorage.removeItem(OR_KEY_STORAGE);
  const inp = document.getElementById("or-api-key-input");
  if (inp) inp.value = "";
  refreshKeyBadge();
  showToast("已清除本機儲存嘅 API Key");
}

function triggerScreenshotPicker() {
  const key = (localStorage.getItem(OR_KEY_STORAGE) || "").trim();
  if (!key) {
    toggleApiKeyBox(true);
    showToast("首次使用請先貼上免費 OpenRouter API Key（香港免 VPN）", 4200);
    return;
  }
  const fi = document.getElementById("screenshot-input");
  if (fi) {
    fi.value = "";
    fi.click();
  }
}

function compressImageToBase64(file, maxWidth = 1280, quality = 0.85) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("讀取圖片失敗"));
    reader.onload = () => {
      const img = new Image();
      img.onerror = () => reject(new Error("圖片格式無法解碼"));
      img.onload = () => {
        let w = img.width;
        let h = img.height;
        if (w > maxWidth) {
          h = Math.round((h * maxWidth) / w);
          w = maxWidth;
        }
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        const ctx = canvas.getContext("2d");
        ctx.drawImage(img, 0, 0, w, h);
        resolve(canvas.toDataURL("image/jpeg", quality));
      };
      img.src = reader.result;
    };
    reader.readAsDataURL(file);
  });
}

function findLeagueAndTeamsFromNames(rawHome, rawAway, rawLeague = null) {
  // Strict gender hard-isolation: NEVER map female competitions/teams onto senior men's leagues
  if (detectGenderJS(rawHome, rawAway, rawLeague) === "female") {
    return null;
  }
  const norm = (s) => String(s || "").toLowerCase().replace(/[\s\-_.'()（）]/g, "");
  const hq = norm(rawHome);
  const aq = norm(rawAway);
  if (!hq && !aq) return null;

  // Build candidate team lists per league
  const leagues = STATIC_SNAPSHOT?.rankings
    ? Object.keys(STATIC_SNAPSHOT.rankings)
    : ["E0", "SP1", "I1", "D1", "E1", "E2", "SP2", "J1", "AUS", "UCL", "UEL", "FA", "EFL", "CDR", "DFB", "COPPA"];

  const scoreMatch = (query, teamEn) => {
    if (!query) return 0;
    const enN = norm(teamEn);
    const zhN = norm(zhTeam(teamEn));
    if (query === zhN || query === enN) return 100;
    if (zhN && (zhN.includes(query) || query.includes(zhN)) && Math.min(zhN.length, query.length) >= 2) return 80;
    if (enN && (enN.includes(query) || query.includes(enN)) && Math.min(enN.length, query.length) >= 4) return 75;
    return 0;
  };

  let best = null;
  for (const lg of leagues) {
    const teamList = (STATIC_SNAPSHOT?.rankings?.[lg] || []).map((t) => t.team);
    if (!teamList.length) continue;
    let bestH = null, bestHS = 0;
    let bestA = null, bestAS = 0;
    for (const t of teamList) {
      const sh = scoreMatch(hq, t);
      if (sh > bestHS) { bestHS = sh; bestH = t; }
      const sa = scoreMatch(aq, t);
      if (sa > bestAS) { bestAS = sa; bestA = t; }
    }
    const tot = bestHS + bestAS;
    // Prefer domestic leagues slightly over cups when both teams exist in domestic league
    const bonus = ["E0", "SP1", "I1", "D1", "E1", "E2", "SP2", "J1", "AUS"].includes(lg) && bestHS >= 75 && bestAS >= 75 ? 15 : 0;
    if (bestH && bestA && bestH !== bestA && tot + bonus > (best?.score || 0)) {
      best = { league: lg, home: bestH, away: bestA, score: tot + bonus };
    }
  }
  return best;
}

const ANALYZER_ODDS_INPUT_IDS = [
  "an-odd-h", "an-odd-d", "an-odd-a",
  "an-odd-o25", "an-odd-u25",
  "an-odd-ahh", "an-odd-aha",
  "an-odd-co", "an-odd-cu",
  "an-odd-ht-h", "an-odd-ht-d", "an-odd-ht-a",
  "an-odd-ht-o", "an-odd-ht-u",
];

const ANALYZER_LINE_SELECT_DEFAULTS = {
  "an-ou-line": "2.5",
  "an-ah-line": "AUTO",
  "an-corner-line": "AUTO",
  "an-ht-ou-line": "AUTO",
};

const ANALYZER_DEFAULT_PLACEHOLDERS = {
  "an-odd-h": "2.10",
  "an-odd-d": "3.40",
  "an-odd-a": "3.30",
  "an-odd-o25": "1.85",
  "an-odd-u25": "1.95",
  "an-odd-ahh": "1.90",
  "an-odd-aha": "1.92",
  "an-odd-co": "1.85",
  "an-odd-cu": "1.90",
  "an-odd-ht-h": "2.45",
  "an-odd-ht-d": "2.15",
  "an-odd-ht-a": "4.20",
  "an-odd-ht-o": "1.90",
  "an-odd-ht-u": "1.85",
};

function clearFieldValidationStyles() {
  for (const id of [...ANALYZER_ODDS_INPUT_IDS, ...Object.keys(ANALYZER_LINE_SELECT_DEFAULTS)]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.classList.remove("ocr-error-field", "ocr-warn-field", "ocr-missing-field");
  }
}

function clearAnalyzerOddsFields(opts = {}) {
  const { notify = false, keepStatusBar = false } = opts || {};
  clearFieldValidationStyles();
  for (const id of ANALYZER_ODDS_INPUT_IDS) {
    const el = document.getElementById(id);
    if (el) {
      el.value = "";
      if (ANALYZER_DEFAULT_PLACEHOLDERS[id]) {
        el.placeholder = ANALYZER_DEFAULT_PLACEHOLDERS[id];
      }
    }
  }
  for (const [selId, defVal] of Object.entries(ANALYZER_LINE_SELECT_DEFAULTS)) {
    const sel = document.getElementById(selId);
    if (sel) sel.value = defVal;
  }
  if (!keepStatusBar) {
    const bar = document.getElementById("scan-status-bar");
    if (bar) {
      bar.style.display = "none";
      bar.dataset.source = "";
    }
  }
  if (notify) {
    showToast("🗑️ 已清空所有盤口賠率欄位");
  }
}

function bindAnalyzerOddsInputListeners() {
  for (const id of [...ANALYZER_ODDS_INPUT_IDS, ...Object.keys(ANALYZER_LINE_SELECT_DEFAULTS)]) {
    const el = document.getElementById(id);
    if (!el || el.dataset.ocrBound) continue;
    el.dataset.ocrBound = "1";
    const clearSelf = () => {
      el.classList.remove("ocr-error-field", "ocr-warn-field", "ocr-missing-field");
      if (ANALYZER_DEFAULT_PLACEHOLDERS[id] && el.placeholder === "未提供") {
        el.placeholder = ANALYZER_DEFAULT_PLACEHOLDERS[id];
      }
      const bar = document.getElementById("scan-status-bar");
      if (bar && bar.dataset.source === "ocr") {
        bar.dataset.source = "edited";
      }
    };
    el.addEventListener("input", clearSelf);
    el.addEventListener("change", clearSelf);
  }
}

function parseOcrOddValue(raw) {
  if (raw === null || raw === undefined || raw === "" || typeof raw === "boolean") return null;
  if (typeof raw === "number") {
    return Number.isFinite(raw) && raw >= 1.01 && raw <= 100.0 ? Number(raw.toFixed(2)) : null;
  }
  const s = String(raw).trim().replace(/^@/, "");
  if (!s || /^null|none|n\/a|未提供|-$/i.test(s)) return null;
  const n = Number(s);
  return Number.isFinite(n) && n >= 1.01 && n <= 100.0 ? Number(n.toFixed(2)) : null;
}

function parseOcrLineValue(raw) {
  if (raw === null || raw === undefined || raw === "" || typeof raw === "boolean") return null;
  if (typeof raw === "number") {
    return Number.isFinite(raw) ? Math.round(raw * 100) / 100 : null;
  }
  const s = String(raw)
    .trim()
    .replace(/[\[\]()（）\s球角]/g, "")
    .replace(/平手/g, "0");
  if (!s || /^null|none|n\/a|未提供|auto|-$/i.test(s)) return null;
  if (s.includes("/")) {
    const parts = s.split("/");
    if (parts.length === 2) {
      const a = Number(parts[0]);
      let b = Number(parts[1]);
      if (Number.isFinite(a) && Number.isFinite(b)) {
        // Handle shorthand like "-0.5/1" meaning "-0.5/-1"
        if (a < 0 && b > 0 && !parts[1].startsWith("+")) {
          b = -b;
        }
        return Math.round(((a + b) / 2) * 100) / 100;
      }
    }
    return null;
  }
  const n = Number(s);
  return Number.isFinite(n) ? Math.round(n * 100) / 100 : null;
}

function readCurrentFormOdds() {
  const getOdd = (id) => parseOcrOddValue(document.getElementById(id)?.value);
  const getLine = (id) => {
    const v = document.getElementById(id)?.value;
    if (!v || v === "AUTO") return null;
    return parseOcrLineValue(v);
  };
  const oddsO = getOdd("an-odd-o25");
  const oddsU = getOdd("an-odd-u25");
  return {
    odds_h: getOdd("an-odd-h"),
    odds_d: getOdd("an-odd-d"),
    odds_a: getOdd("an-odd-a"),
    ht_odds_h: getOdd("an-odd-ht-h"),
    ht_odds_d: getOdd("an-odd-ht-d"),
    ht_odds_a: getOdd("an-odd-ht-a"),
    ou_line: (oddsO !== null || oddsU !== null) ? getLine("an-ou-line") : null,
    odds_o: oddsO,
    odds_u: oddsU,
    ah_line: getLine("an-ah-line"),
    odds_ahh: getOdd("an-odd-ahh"),
    odds_aha: getOdd("an-odd-aha"),
    corner_line: getLine("an-corner-line"),
    odds_co: getOdd("an-odd-co"),
    odds_cu: getOdd("an-odd-cu"),
    ht_ou_line: getLine("an-ht-ou-line"),
    ht_odds_o: getOdd("an-odd-ht-o"),
    ht_odds_u: getOdd("an-odd-ht-u"),
  };
}

function validateOddsSanity(clean) {
  const errors = [];
  const warnings = [];
  const errorIds = new Set();
  const warnIds = new Set();
  const addErr = (msg, ids = []) => {
    errors.push(msg);
    ids.forEach((id) => errorIds.add(id));
  };
  const addWarn = (msg, ids = []) => {
    warnings.push(msg);
    ids.forEach((id) => warnIds.add(id));
  };

  // 1. Full-Time 1X2 (主客和 HAD)
  const hadIds = ["an-odd-h", "an-odd-d", "an-odd-a"];
  const hadArr = [clean.odds_h, clean.odds_d, clean.odds_a];
  const hadCount = hadArr.filter((x) => x !== null).length;
  if (hadCount > 0 && hadCount < 3) {
    addErr("主客和 (1X2) 僅識別到部分賠率，請補齊或核對主/和/客三項數字。", hadIds);
  } else if (hadCount === 3) {
    const sumHad = 1 / clean.odds_h + 1 / clean.odds_d + 1 / clean.odds_a;
    if (sumHad < 1.0 || sumHad > 1.28) {
      addErr(
        `主客和 (1X2) 隱含機率總和異常（${(sumHad * 100).toFixed(1)}%，正常應為 101%–128%），疑似錯讀其他盤口或欄位錯位，請手動核對！`,
        hadIds
      );
    } else if (sumHad < 1.01 || sumHad > 1.22) {
      addWarn(
        `主客和 (1X2) 隱含機率總和為 ${(sumHad * 100).toFixed(1)}%（略偏離一般馬會 110%–118%），建議快速核對。`,
        hadIds
      );
    }
  }

  // 2. Half-Time 1X2 (半場主客和 FHA)
  const fhaIds = ["an-odd-ht-h", "an-odd-ht-d", "an-odd-ht-a"];
  const fhaArr = [clean.ht_odds_h, clean.ht_odds_d, clean.ht_odds_a];
  const fhaCount = fhaArr.filter((x) => x !== null).length;
  if (fhaCount > 0 && fhaCount < 3) {
    addErr("半場主客和 (FHA) 僅識別到部分賠率，請補齊或核對半場主/和/客。", fhaIds);
  } else if (fhaCount === 3) {
    const sumFha = 1 / clean.ht_odds_h + 1 / clean.ht_odds_d + 1 / clean.ht_odds_a;
    if (sumFha < 1.0 || sumFha > 1.30) {
      addErr(
        `半場主客和 (FHA) 隱含機率總和異常（${(sumFha * 100).toFixed(1)}%，正常應為 101%–130%），疑似識別異常，請手動核對！`,
        fhaIds
      );
    }
    if (clean.ht_odds_d < 1.40) {
      addWarn(
        `半場和 (FHA) 賠率極低（${clean.ht_odds_d.toFixed(2)}），疑似即場走地賠率、錯配賽事或識別異常，請核對是否為賽前盤口！`,
        fhaIds
      );
    }
    if (
      hadCount === 3 &&
      Math.abs(clean.odds_h - clean.ht_odds_h) < 0.001 &&
      Math.abs(clean.odds_d - clean.ht_odds_d) < 0.001 &&
      Math.abs(clean.odds_a - clean.ht_odds_a) < 0.001
    ) {
      addErr("全場「主客和」與「半場主客和」賠率完全相同，疑似重複誤讀同一區塊，請手動核對！", [...hadIds, ...fhaIds]);
    }
  }

  // 3. Asian Handicap (讓球 AH) — includes 3-way HHA (讓球主客和) confusion detector!
  const ahIds = ["an-ah-line", "an-odd-ahh", "an-odd-aha"];
  const hasAhOdds = clean.odds_ahh !== null || clean.odds_aha !== null;
  if (hasAhOdds) {
    if (clean.odds_ahh === null || clean.odds_aha === null) {
      addErr("讓球 (AH) 僅識別到單邊賠率，請手動核對主讓/客受讓兩邊賠率。", ahIds);
    } else {
      const sumAh = 1 / clean.odds_ahh + 1 / clean.odds_aha;
      if (sumAh < 0.99) {
        addErr(
          `讓球 (AH) 隱含機率總和過低（${(sumAh * 100).toFixed(1)}% < 100%），極可能誤讀了 3 選項「讓球主客和」（如主[-1]/和[-1]/客[+1]）而非 2 選項「讓球」！請手動核對。`,
          ahIds
        );
      } else if (sumAh > 1.24) {
        addErr(
          `讓球 (AH) 隱含機率總和過高（${(sumAh * 100).toFixed(1)}%），疑似識別錯位，請手動核對！`,
          ahIds
        );
      }
      if (clean.ah_line === null) {
        addWarn("已讀取讓球賠率但未識別到讓球盤口線，請手動選擇「主隊讓球盤 (AH)」。", ["an-ah-line"]);
      } else if (clean.ah_line < -4.0 || clean.ah_line > 4.0) {
        addErr(`讓球盤口線（${clean.ah_line}）超出合理範圍（-4 至 +4），請手動核對！`, ["an-ah-line"]);
      }
      // Cross-check AH direction against 1X2 favorite
      if (hadCount === 3 && clean.ah_line !== null) {
        if (clean.odds_h <= 1.75 && clean.ah_line > 0.01) {
          addErr(
            `主客和顯示主隊明顯熱門（主勝 ${clean.odds_h.toFixed(2)}），但讓球線為受讓（+${clean.ah_line}），方向矛盾，請核對正負號！`,
            ["an-ah-line", "an-odd-h"]
          );
        } else if (clean.odds_a <= 1.75 && clean.ah_line < -0.01) {
          addErr(
            `主客和顯示客隊明顯熱門（客勝 ${clean.odds_a.toFixed(2)}），但讓球線為主讓（${clean.ah_line}），方向矛盾，請核對正負號！`,
            ["an-ah-line", "an-odd-a"]
          );
        }
      }
    }
  }

  // 4. 2-way Over/Under markets: Full-Time OU, Corners, Half-Time FHL
  const twoWaySpecs = [
    {
      name: "大小球 (OU)",
      line: clean.ou_line,
      o: clean.odds_o,
      u: clean.odds_u,
      minL: 0.5,
      maxL: 7.5,
      ids: ["an-ou-line", "an-odd-o25", "an-odd-u25"],
    },
    {
      name: "角球大細 (CHL)",
      line: clean.corner_line,
      o: clean.odds_co,
      u: clean.odds_cu,
      minL: 4.5,
      maxL: 18.5,
      ids: ["an-corner-line", "an-odd-co", "an-odd-cu"],
    },
    {
      name: "半場大細 (FHL)",
      line: clean.ht_ou_line,
      o: clean.ht_odds_o,
      u: clean.ht_odds_u,
      minL: 0.5,
      maxL: 3.5,
      ids: ["an-ht-ou-line", "an-odd-ht-o", "an-odd-ht-u"],
    },
  ];
  for (const sp of twoWaySpecs) {
    if (sp.o === null && sp.u === null) continue;
    if (sp.o === null || sp.u === null) {
      addErr(`${sp.name} 僅識別到單邊賠率，請手動補齊大/細兩邊數字。`, sp.ids);
      continue;
    }
    const s2 = 1 / sp.o + 1 / sp.u;
    if (s2 < 1.0 || s2 > 1.25) {
      addErr(
        `${sp.name} 隱含機率總和異常（${(s2 * 100).toFixed(1)}%，正常應為 101%–125%），疑似錯讀，請手動核對！`,
        sp.ids
      );
    }
    if (sp.line !== null && (sp.line < sp.minL || sp.line > sp.maxL)) {
      addErr(`${sp.name} 盤口線（${sp.line}）超出合理範圍，請手動核對！`, [sp.ids[0]]);
    }
  }

  return {
    errors,
    warnings,
    errorIds: Array.from(errorIds),
    warnIds: Array.from(warnIds),
    ok: errors.length === 0,
  };
}

function applyFieldValidationHighlights(check) {
  for (const id of [...ANALYZER_ODDS_INPUT_IDS, ...Object.keys(ANALYZER_LINE_SELECT_DEFAULTS)]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.classList.remove("ocr-error-field", "ocr-warn-field");
  }
  for (const id of check?.warnIds || []) {
    const el = document.getElementById(id);
    if (el) el.classList.add("ocr-warn-field");
  }
  for (const id of check?.errorIds || []) {
    const el = document.getElementById(id);
    if (el) {
      el.classList.remove("ocr-warn-field");
      el.classList.add("ocr-error-field");
    }
  }
}

function sanitizeAndValidateOcrResult(parsed) {
  const KNOWN_MKTS = new Set(["HAD", "FHA", "OU", "AH", "CORNER", "FHL"]);
  const rawVis = Array.isArray(parsed?.visible_markets)
    ? parsed.visible_markets.map((x) => String(x || "").trim().toUpperCase()).filter((x) => KNOWN_MKTS.has(x))
    : [];
  const enforceVis = rawVis.length > 0;
  const visSet = new Set(rawVis);
  const allowMkt = (code) => !enforceVis || visSet.has(code);

  const rawGender = String(parsed?.gender || "").trim().toLowerCase();
  const detectedFromText = detectGenderJS(parsed?.league_name, parsed?.home_team, parsed?.away_team);
  let resolvedGender = "unknown";
  if (rawGender === "female" || detectedFromText === "female") {
    resolvedGender = "female";
  } else if (rawGender === "male" || detectedFromText === "male") {
    resolvedGender = "male";
  }

  const clean = {
    league_name: parsed?.league_name ? String(parsed.league_name).trim() : null,
    gender: resolvedGender,
    home_team: parsed?.home_team ? String(parsed.home_team).trim() : null,
    away_team: parsed?.away_team ? String(parsed.away_team).trim() : null,
    odds_h: allowMkt("HAD") ? parseOcrOddValue(parsed?.odds_h) : null,
    odds_d: allowMkt("HAD") ? parseOcrOddValue(parsed?.odds_d) : null,
    odds_a: allowMkt("HAD") ? parseOcrOddValue(parsed?.odds_a) : null,
    ht_odds_h: allowMkt("FHA") ? parseOcrOddValue(parsed?.ht_odds_h ?? parsed?.fha_h) : null,
    ht_odds_d: allowMkt("FHA") ? parseOcrOddValue(parsed?.ht_odds_d ?? parsed?.fha_d) : null,
    ht_odds_a: allowMkt("FHA") ? parseOcrOddValue(parsed?.ht_odds_a ?? parsed?.fha_a) : null,
    ou_line: allowMkt("OU") ? parseOcrLineValue(parsed?.ou_line) : null,
    odds_o: allowMkt("OU") ? parseOcrOddValue(parsed?.odds_o) : null,
    odds_u: allowMkt("OU") ? parseOcrOddValue(parsed?.odds_u) : null,
    ah_line: allowMkt("AH") ? parseOcrLineValue(parsed?.ah_line) : null,
    odds_ahh: allowMkt("AH") ? parseOcrOddValue(parsed?.odds_ahh) : null,
    odds_aha: allowMkt("AH") ? parseOcrOddValue(parsed?.odds_aha) : null,
    corner_line: allowMkt("CORNER") ? parseOcrLineValue(parsed?.corner_line) : null,
    odds_co: allowMkt("CORNER") ? parseOcrOddValue(parsed?.odds_co) : null,
    odds_cu: allowMkt("CORNER") ? parseOcrOddValue(parsed?.odds_cu) : null,
    ht_ou_line: allowMkt("FHL") ? parseOcrLineValue(parsed?.ht_ou_line ?? parsed?.fhl_line) : null,
    ht_odds_o: allowMkt("FHL") ? parseOcrOddValue(parsed?.ht_odds_o ?? parsed?.fhl_o) : null,
    ht_odds_u: allowMkt("FHL") ? parseOcrOddValue(parsed?.ht_odds_u ?? parsed?.fhl_u) : null,
  };

  // Clear stray line values when their paired odds are completely absent
  if (clean.odds_o === null && clean.odds_u === null) clean.ou_line = null;
  if (clean.odds_ahh === null && clean.odds_aha === null) clean.ah_line = null;
  if (clean.odds_co === null && clean.odds_cu === null) clean.corner_line = null;
  if (clean.ht_odds_o === null && clean.ht_odds_u === null) clean.ht_ou_line = null;

  const detectedMarkets = [];
  const missingMarkets = [];
  const mktChecks = [
    {
      code: "HAD",
      label: "主客和",
      present: clean.odds_h !== null || clean.odds_d !== null || clean.odds_a !== null,
      missingIds: ["an-odd-h", "an-odd-d", "an-odd-a"],
    },
    {
      code: "FHA",
      label: "半場主客和",
      present: clean.ht_odds_h !== null || clean.ht_odds_d !== null || clean.ht_odds_a !== null,
      missingIds: ["an-odd-ht-h", "an-odd-ht-d", "an-odd-ht-a"],
    },
    {
      code: "AH",
      label: "讓球",
      present: clean.odds_ahh !== null || clean.odds_aha !== null,
      missingIds: ["an-odd-ahh", "an-odd-aha"],
    },
    {
      code: "OU",
      label: "大小球",
      present: clean.odds_o !== null || clean.odds_u !== null,
      missingIds: ["an-odd-o25", "an-odd-u25"],
    },
    {
      code: "CORNER",
      label: "角球",
      present: clean.odds_co !== null || clean.odds_cu !== null,
      missingIds: ["an-odd-co", "an-odd-cu"],
    },
    {
      code: "FHL",
      label: "半場大細",
      present: clean.ht_odds_o !== null || clean.ht_odds_u !== null,
      missingIds: ["an-odd-ht-o", "an-odd-ht-u"],
    },
  ];

  const missingFieldIds = [];
  for (const mc of mktChecks) {
    if (mc.present) {
      detectedMarkets.push(mc.label);
    } else {
      missingMarkets.push(mc.label);
      missingFieldIds.push(...mc.missingIds);
    }
  }

  const sanity = validateOddsSanity(clean);
  return {
    clean,
    detectedMarkets,
    missingMarkets,
    missingFieldIds,
    ...sanity,
  };
}

function setSelectClosestNumeric(selId, numVal) {
  const sel = document.getElementById(selId);
  if (!sel || numVal === null || numVal === undefined || Number.isNaN(Number(numVal))) return false;
  const target = Number(numVal);
  const match = Array.from(sel.options).find((o) => {
    if (o.value === "AUTO" || o.value === "") return false;
    const v = Number(o.value);
    return Number.isFinite(v) && Math.abs(v - target) < 0.02;
  });
  if (match) {
    sel.value = match.value;
    return true;
  }
  return false;
}

function extractJsonFromText(rawText) {
  if (!rawText) return null;
  const cleaned = String(rawText)
    .replace(/```json/gi, "")
    .replace(/```/g, "")
    .trim();

  // Try direct parse first
  try {
    return JSON.parse(cleaned);
  } catch (_) {}

  // Find candidate {...} blocks (from last to first, since reasoning models put final JSON at the end)
  const matches = cleaned.match(/\{[\s\S]*?\}/g) || [];
  for (let i = matches.length - 1; i >= 0; i--) {
    const candidate = matches[i].replace(/,\s*}/g, "}");
    try {
      const obj = JSON.parse(candidate);
      if (obj && typeof obj === "object") return obj;
    } catch (_) {}
  }

  // Fallback: outermost { ... }
  const first = cleaned.indexOf("{");
  const last = cleaned.lastIndexOf("}");
  if (first !== -1 && last > first) {
    try {
      return JSON.parse(cleaned.slice(first, last + 1).replace(/,\s*}/g, "}"));
    } catch (_) {}
  }
  return null;
}

async function callOpenRouterVision(apiKey, dataUrl) {
  const prompt = `請從呢張香港賽馬會（HKJC）足球賠率截圖中精準提取聯賽、性別、隊名與「實際顯示於畫面內」嘅賠率，直接輸出純 JSON（唔好加任何解釋或 Markdown）：
{"league_name":null,"gender":"unknown","home_team":null,"away_team":null,"visible_markets":[],"odds_h":null,"odds_d":null,"odds_a":null,"ht_odds_h":null,"ht_odds_d":null,"ht_odds_a":null,"ou_line":null,"odds_o":null,"odds_u":null,"ah_line":null,"odds_ahh":null,"odds_aha":null,"corner_line":null,"odds_co":null,"odds_cu":null,"ht_ou_line":null,"ht_odds_o":null,"ht_odds_u":null}

嚴格規則（必須 100% 遵守）：
1. 【嚴禁猜測或補全】只可填寫截圖中「親眼見到明確區塊標題同完整賠率數字」嘅盤口。截圖無顯示、捲出畫面外、或者只有標題未見賠率數字嘅區塊，對應欄位必須全部保持 null，絕對不可自行推測、估算或套用常見賠率！
2. visible_markets：只列出截圖內實際見到完整賠率數字嘅區塊代號（僅限從 ["HAD","FHA","OU","AH","CORNER","FHL"] 選擇）；未出現嘅區塊唔好加入，對應欄位必須全部為 null。
3. 【嚴格性別識別（不可簡化隊名）】：
   - league_name：畫面顯示嘅聯賽名稱（如「澳洲職業聯賽」「女子澳洲職業聯賽」「英超」等）。
   - home_team / away_team：畫面頂部 [主] 與 [客] 嘅隊名（必須完整保留原文，例如「FC悉尼女足」「Sydney FC (W)」絕不可刪走「女足」「女子」「(W)」）。
   - gender：凡聯賽名或隊名出現「女足」「女子」「女聯」「女盃」「Women」「ALW」「(W)」「WSL」等任何女子標記，必須輸出 "female"；明確男足賽事輸出 "male"；無法判斷則輸出 "unknown"。
4. 【嚴格核對每個區塊標題，絕不可混淆】：
   - HAD（odds_h / odds_d / odds_a）：只限標題為「主客和」嘅 3 個數字（主隊勝 / 和 / 客隊勝）。
   - FHA（ht_odds_h / ht_odds_d / ht_odds_a）：只限標題為「半場主客和」嘅 3 個數字（主隊勝 / 和 / 客隊勝）。切勿同全場「主客和」混淆。
   - 【極重要・必須完全忽略「讓球主客和」】：HKJC 嘅「讓球主客和」有 3 個選項（主隊勝[-1] / 和[-1] / 客隊勝[+1] 或 [-2]/[+2]），絕對唔係亞洲讓球盤 (AH)！必須完全跳過，切勿填入 ah_line / odds_ahh / odds_aha 或 odds_h/d/a！
   - AH（ah_line / odds_ahh / odds_aha）：只限標題為「讓球」（只有 2 個選項：左邊主隊勝[讓球線]、右邊客隊勝[受讓線]，無「和」選項；亦唔係「半場讓球」）。ah_line 必須係主隊角度數字：[-0.5/-1] 填 -0.75，[0/-0.5] 填 -0.25，[-0.5] 填 -0.5，[-1] 填 -1，[-1/-1.5] 填 -1.25，[0] 填 0，[+0.5] 填 0.5，[+0.5/+1] 填 0.75；odds_ahh 為左邊主隊賠率，odds_aha 為右邊客隊賠率。
   - OU（ou_line / odds_o / odds_u）：只限標題為「入球大細」或「大小球」（非「半場入球大細」）。例：2.5 填 2.5，2/2.5 填 2.25，2.5/3 填 2.75，3/3.5 填 3.25；截圖無此區塊則三個全填 null。
   - CORNER（corner_line / odds_co / odds_cu）：只限標題為「開出角球大細」或「角球大細」；截圖無此區塊則三個全填 null。
   - FHL（ht_ou_line / ht_odds_o / ht_odds_u）：只限標題為「半場入球大細」或「半場大細」（例：0.5/1 填 0.75，1 填 1，1/1.5 填 1.25，1.5 填 1.5）；截圖無此區塊則三個全填 null。
5. 所有賠率必須係大於 1.0 嘅純十進制數字，切勿誤讀時間（14:31）、金額（$10）、日期或賽事編號（FB1126）。`;

  let lastErr = "未知錯誤";
  for (const model of OR_FREE_VISION_MODELS) {
    try {
      const resp = await fetch("https://openrouter.ai/api/v1/chat/completions", {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${apiKey}`,
          "Content-Type": "application/json",
          "HTTP-Referer": location.origin || "https://github.io",
          "X-Title": "Football Quant Analyzer",
        },
        body: JSON.stringify({
          model,
          temperature: 0.0,
          max_tokens: 2400,
          reasoning: { effort: "none" },
          messages: [
            {
              role: "user",
              content: [
                { type: "text", text: prompt },
                { type: "image_url", image_url: { url: dataUrl } },
              ],
            },
          ],
        }),
      });
      const json = await resp.json();
      if (!resp.ok) {
        lastErr = `${model.split("/")[1] || model}: ${json?.error?.message || `HTTP ${resp.status}`}`;
        if (resp.status === 401 || resp.status === 402) {
          throw new Error(`API Key 無效或權限不足：${lastErr}`);
        }
        continue;
      }
      const msg = json?.choices?.[0]?.message || {};
      let text = "";
      if (typeof msg.content === "string") {
        text = msg.content;
      } else if (Array.isArray(msg.content)) {
        text = msg.content.map((p) => (typeof p === "string" ? p : p?.text || "")).join("\n");
      }
      let parsed = extractJsonFromText(text);
      if (!parsed && typeof msg.reasoning === "string") {
        parsed = extractJsonFromText(msg.reasoning);
      }
      if (!parsed) {
        lastErr = `${model.split("/")[1] || model}: 未能解析 JSON（回傳長度 ${text.length}）`;
        continue;
      }
      return { parsed, model };
    } catch (e) {
      if (String(e.message).includes("API Key 無效")) throw e;
      lastErr = e.message;
    }
  }
  throw new Error(`免費視覺模型暫時繁忙，請稍後再試（${lastErr}）`);
}

async function handleScreenshotUpload(ev) {
  const file = ev?.target?.files?.[0];
  if (!file) return;
  const apiKey = (localStorage.getItem(OR_KEY_STORAGE) || "").trim();
  if (!apiKey) {
    toggleApiKeyBox(true);
    return;
  }

  const btn = document.getElementById("btn-scan-shot");
  const bar = document.getElementById("scan-status-bar");
  btn.disabled = true;
  btn.innerHTML = `<span class="spinner"></span><span>AI 辨識截圖中...</span>`;
  if (bar) {
    bar.style.display = "block";
    bar.dataset.source = "ocr";
    bar.style.background = "var(--sky-bg)";
    bar.style.color = "var(--accent)";
    bar.textContent = "📸 正在壓縮截圖並呼叫 OpenRouter 免費視覺模型辨識馬會賠率...";
  }

  try {
    await ensureReady();
    const dataUrl = await compressImageToBase64(file, 1280, 0.9);
    const { parsed, model } = await callOpenRouterVision(apiKey, dataUrl);
    const validated = sanitizeAndValidateOcrResult(parsed);
    const c = validated.clean;

    // 0. Strict gender hard-isolation BEFORE clearing or overwriting ANY form field!
    const currentLeague = document.getElementById("an-league")?.value || "";
    const expectedGender = getLeagueExpectedGenderJS(currentLeague);
    if (!isGenderCompatibleJS(expectedGender, c.gender)) {
      const matchHint = [c.league_name, c.home_team && c.away_team ? `${c.home_team} vs ${c.away_team}` : (c.home_team || c.away_team)]
        .filter(Boolean)
        .join("｜");
      const blockMsg =
        `🚫 性別不符已阻擋自動填表：截圖偵測為女子賽事（${matchHint || "女足／女子聯賽"}），` +
        `與目前男足表單（${currentLeague || "男足聯賽"}）不符，已保留既有數值且不覆蓋！`;
      if (bar) {
        bar.style.background = "var(--rose-bg)";
        bar.style.color = "var(--rose)";
        bar.dataset.source = "gender-block";
        bar.textContent = blockMsg;
      }
      showToast("🚫 截圖為女子賽事，已阻擋填入男足表單！", 5000);
      return;
    }

    // 1. Auto-match league + home/away teams if recognized
    let teamMatchedMsg = "";
    if (c.home_team || c.away_team) {
      const matched = findLeagueAndTeamsFromNames(c.home_team, c.away_team, c.league_name);
      if (matched) {
        document.getElementById("an-league").value = matched.league;
        await loadAnalyzerTeams(matched.home, matched.away);
        teamMatchedMsg = `${zhTeam(matched.home)} vs ${zhTeam(matched.away)}`;
      } else {
        teamMatchedMsg = `（辨識隊名：${c.home_team || "?"} vs ${c.away_team || "?"}，請手動確認下拉選單）`;
      }
    }

    // 2. ALWAYS clear ALL previous match odds & line selects first so old values NEVER leak!
    clearAnalyzerOddsFields({ keepStatusBar: true });

    // 3. Fill ONLY markets actually present in the screenshot
    let filledCount = 0;
    const setNum = (id, v) => {
      const el = document.getElementById(id);
      if (el && v !== null && v !== undefined && Number(v) > 1.0) {
        el.value = Number(v).toFixed(2);
        filledCount++;
      }
    };
    setNum("an-odd-h", c.odds_h);
    setNum("an-odd-d", c.odds_d);
    setNum("an-odd-a", c.odds_a);
    setNum("an-odd-ht-h", c.ht_odds_h);
    setNum("an-odd-ht-d", c.ht_odds_d);
    setNum("an-odd-ht-a", c.ht_odds_a);
    if (c.odds_o !== null || c.odds_u !== null) {
      if (setSelectClosestNumeric("an-ou-line", c.ou_line)) filledCount++;
      setNum("an-odd-o25", c.odds_o);
      setNum("an-odd-u25", c.odds_u);
    }
    if (c.odds_ahh !== null || c.odds_aha !== null) {
      if (setSelectClosestNumeric("an-ah-line", c.ah_line)) filledCount++;
      setNum("an-odd-ahh", c.odds_ahh);
      setNum("an-odd-aha", c.odds_aha);
    }
    if (c.odds_co !== null || c.odds_cu !== null) {
      if (setSelectClosestNumeric("an-corner-line", c.corner_line)) filledCount++;
      setNum("an-odd-co", c.odds_co);
      setNum("an-odd-cu", c.odds_cu);
    }
    if (c.ht_odds_o !== null || c.ht_odds_u !== null) {
      if (setSelectClosestNumeric("an-ht-ou-line", c.ht_ou_line)) filledCount++;
      setNum("an-odd-ht-o", c.ht_odds_o);
      setNum("an-odd-ht-u", c.ht_odds_u);
    }

    // 4. Explicitly mark markets NOT shown in screenshot as "未提供" (empty + dashed indicator)
    for (const mid of validated.missingFieldIds) {
      const el = document.getElementById(mid);
      if (el && !el.value) {
        el.placeholder = "未提供";
        el.classList.add("ocr-missing-field");
      }
    }

    // 5. Highlight any fields that failed numeric sanity checks
    applyFieldValidationHighlights(validated);

    const modelShort = model.split("/")[1] || model;
    const detectedTxt = validated.detectedMarkets.length ? validated.detectedMarkets.join("、") : "無";
    const missingTxt = validated.missingMarkets.length ? validated.missingMarkets.join("、") : "無";

    if (filledCount === 0) {
      if (bar) {
        bar.style.background = "var(--rose-bg)";
        bar.style.color = "var(--rose)";
        bar.textContent = `⚠️ 截圖辨識異常（${modelShort}）：未能提取到任何有效賠率，已清空所有欄位，請重新截圖或手動輸入！`;
      }
      showToast("⚠️ 未能從截圖提取有效賠率，請手動輸入", 4500);
      return;
    }

    if (validated.errors.length > 0) {
      if (bar) {
        bar.style.background = "var(--rose-bg)";
        bar.style.color = "var(--rose)";
        bar.textContent =
          `⚠️ 識別異常，已暫停自動分析（${modelShort}）：${teamMatchedMsg}\n` +
          `• 已填入：${detectedTxt}｜截圖未提供（已留空）：${missingTxt}\n` +
          `• 異常項目（請手動核對標紅欄位後再按「⚡ 即時分析」）：\n  - ${[...validated.errors, ...validated.warnings].join("\n  - ")}`;
      }
      showToast("⚠️ 偵測到截圖賠率異常，請手動核對標紅欄位！", 5000);
      return;
    }

    if (validated.warnings.length > 0) {
      if (bar) {
        bar.style.background = "var(--amber-bg)";
        bar.style.color = "var(--gold)";
        bar.textContent =
          `⚠️ 截圖已填入（${modelShort}）：${teamMatchedMsg}\n` +
          `• 已填入：${detectedTxt}｜截圖未提供（已留空）：${missingTxt}\n` +
          `• 核對提示：${validated.warnings.join("；")}`;
      }
    } else if (bar) {
      bar.style.background = "var(--emerald-bg)";
      bar.style.color = "var(--emerald)";
      bar.textContent =
        `✅ 截圖辨識成功（${modelShort}）：${teamMatchedMsg}\n` +
        `• 已填入（${filledCount} 項）：${detectedTxt}｜截圖未提供（已留空）：${missingTxt}`;
    }

    await runMatchAnalysis();
  } catch (e) {
    if (bar) {
      bar.style.background = "var(--rose-bg)";
      bar.style.color = "var(--rose)";
      bar.textContent = `❌ 辨識失敗：${e.message}`;
    }
    showToast(`截圖辨識失敗：${e.message}`, 4500);
  } finally {
    btn.disabled = false;
    btn.innerHTML = `📸 上載馬會截圖自動填表`;
  }
}

/* ---------------- Cloudflare Worker Live HKJC Football Odds (HAD / HIL / HDC / CHL / FHA / FHL) ---------------- */
const HKJC_WORKER_STORAGE = "hkjc_worker_proxy_url";
const HKJC_FB_POOL_BATCHES = [
  ["HAD", "EHA"],
  ["HIL", "EHL"],
  ["HDC", "EDC"],
  ["CHL", "ECH"],
  ["FHA"],
  ["FHL"],
];
const HKJC_FB_MATCH_LIST_QUERY =
  "query matchList($startIndex: Int, $endIndex: Int,$startDate: String, $endDate: String, " +
  "$matchIds: [String], $tournIds: [String], $fbOddsTypes: [FBOddsType]!, $fbOddsTypesM: [FBOddsType]!, " +
  "$inplayOnly: Boolean, $featuredMatchesOnly: Boolean, $frontEndIds: [String], " +
  "$earlySettlementOnly: Boolean, $showAllMatch: Boolean) { " +
  "matches(startIndex: $startIndex,endIndex: $endIndex, startDate: $startDate, endDate: $endDate, " +
  "matchIds: $matchIds, tournIds: $tournIds, fbOddsTypes: $fbOddsTypesM, inplayOnly: $inplayOnly, " +
  "featuredMatchesOnly: $featuredMatchesOnly, frontEndIds: $frontEndIds, " +
  "earlySettlementOnly: $earlySettlementOnly, showAllMatch: $showAllMatch) { " +
  "id frontEndId matchDate kickOffTime status updateAt sequence esIndicatorEnabled " +
  "homeTeam { id name_en name_ch } awayTeam { id name_en name_ch } " +
  "tournament { id frontEndId nameProfileId isInteractiveServiceAvailable code name_en name_ch } " +
  "isInteractiveServiceAvailable inplayDelay venue { code name_en name_ch } " +
  "tvChannels { code name_en name_ch } liveEvents { id code } " +
  "featureStartTime featureMatchSequence " +
  "poolInfo { normalPools inplayPools sellingPools ntsInfo entInfo definedPools " +
  "ngsInfo { str name_en name_ch instNo } agsInfo { str name_en name_ch } } " +
  "runningResult { homeScore awayScore corner homeCorner awayCorner } " +
  "runningResultExtra { homeScore awayScore corner homeCorner awayCorner } " +
  "adminOperation { remark { typ } } " +
  "foPools(fbOddsTypes: $fbOddsTypes) { id status oddsType instNo inplay name_ch name_en updateAt " +
  "expectedSuspendDateTime lines { lineId status condition main combinations { " +
  "combId str status offerEarlySettlement currentOdds selections { selId str name_ch name_en } } } } } }";

function getFbWorkerUrl() {
  return (localStorage.getItem(HKJC_WORKER_STORAGE) || "").trim().replace(/\/+$/, "");
}

function refreshFbWorkerBadge() {
  const badge = document.getElementById("fb-worker-badge");
  if (!badge) return;
  badge.textContent = getFbWorkerUrl() ? "Worker 已共用 ✅" : "設定 Worker";
}

function toggleFbWorkerBox(forceOpen = null) {
  const box = document.getElementById("fb-worker-box");
  if (!box) return;
  const show = forceOpen !== null ? forceOpen : box.style.display === "none";
  box.style.display = show ? "block" : "none";
  if (show) {
    const inp = document.getElementById("fb-worker-url-input");
    if (inp) inp.value = getFbWorkerUrl();
  }
}

function saveFbWorkerUrl() {
  const inp = document.getElementById("fb-worker-url-input");
  const val = (inp?.value || "").trim().replace(/\/+$/, "");
  if (!/^https?:\/\/.+/.test(val)) {
    showToast("請輸入有效嘅 Worker 網址（https://...workers.dev）");
    return;
  }
  localStorage.setItem(HKJC_WORKER_STORAGE, val);
  refreshFbWorkerBadge();
  toggleFbWorkerBox(false);
  showToast("✅ Worker 網址已儲存（與賽馬頁共用）！");
}

function clearFbWorkerUrl() {
  localStorage.removeItem(HKJC_WORKER_STORAGE);
  const inp = document.getElementById("fb-worker-url-input");
  if (inp) inp.value = "";
  refreshFbWorkerBadge();
  showToast("已清除 Worker 網址");
}

function foldTeamKeyJS(str) {
  return String(str || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/\b(fc|afc|cf|sc|ac|as|ss|ssc|ud|cd|rcd|vfb|vfl|tsg|sv)\b/g, " ")
    .replace(/\bmanchester\b/g, "man")
    .replace(/\bunited\b/g, "utd")
    .replace(/\bwolverhampton(\s+wanderers)?\b/g, "wolves")
    .replace(/\bnottingham\b/g, "nottm")
    .replace(/\btottenham(\s+hotspur)?\b/g, "spurs")
    .replace(/\b(atletico|athletic)\b/g, "ath")
    .replace(/\bparis(\s+saint)?\s+germain\b/g, "psg")
    .replace(/\bparis\s+sg\b/g, "psg")
    .replace(/\binternazionale\b/g, "inter")
    .replace(/\binter\s+milan\b/g, "inter")
    .replace(/\bbayern\s+(munich|munchen)\b/g, "bayern")
    .replace(/[^a-z0-9\u4e00-\u9fff]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function parseHkjcCondLineJS(cond) {
  const s = String(cond || "").replace(/[\[\]\s]/g, "");
  if (!s) return null;
  if (s.includes("/")) {
    const [a, b] = s.split("/").map(Number);
    if (Number.isFinite(a) && Number.isFinite(b)) return Math.round(((a + b) / 2) * 100) / 100;
    return null;
  }
  const n = Number(s);
  return Number.isFinite(n) ? Math.round(n * 100) / 100 : null;
}

function extractFlatOddsFromHkjcMatchJS(rawMatch) {
  const out = {};
  for (const pool of rawMatch?.foPools || []) {
    if (pool?.inplay === true) continue;
    const ot = String(pool?.oddsType || "").toUpperCase();
    const lines = (pool?.lines || []).filter((ln) => {
      const st = String(ln?.status || "").toUpperCase();
      return st !== "CLOSED" && st !== "SUSPENDED" && st !== "VOID";
    });
    if (!lines.length) continue;

    const parseCombs = (ln) => {
      const map = {};
      for (const c of ln.combinations || []) {
        const cst = String(c?.status || "").toUpperCase();
        if (cst === "CLOSED" || cst === "SUSPENDED" || cst === "VOID") continue;
        const k = String(c?.str || "").toUpperCase();
        const v = Number(c?.currentOdds);
        if (k && Number.isFinite(v) && v > 1.0) map[k] = v;
      }
      return map;
    };

    if (ot === "HAD") {
      const ln = lines.find((x) => x.main) || lines[0];
      const cm = parseCombs(ln);
      if (cm.H && cm.D && cm.A) {
        out.H = cm.H; out.D = cm.D; out.A = cm.A;
      }
    } else if (ot === "HIL") {
      const ln25 = lines.find((x) => Math.abs((parseHkjcCondLineJS(x.condition) ?? -99) - 2.5) < 0.01);
      const ln = ln25 || lines.find((x) => x.main) || lines[0];
      const lv = parseHkjcCondLineJS(ln.condition);
      const cm = parseCombs(ln);
      const oVal = cm.H || cm.HIGH || cm.O;
      const uVal = cm.L || cm.LOW || cm.U;
      if (lv !== null && oVal && uVal) {
        out.OU_LINE = lv; out.O25 = oVal; out.U25 = uVal;
      }
    } else if (ot === "HDC") {
      const ln = lines.find((x) => x.main) || lines[0];
      const lv = parseHkjcCondLineJS(ln.condition);
      const cm = parseCombs(ln);
      if (lv !== null && cm.H && cm.A) {
        out.AH_LINE = lv; out.AHH = cm.H; out.AHA = cm.A;
      }
    } else if (ot === "CHL") {
      const ln = lines.find((x) => x.main) || lines[0];
      const lv = parseHkjcCondLineJS(ln.condition);
      const cm = parseCombs(ln);
      const coVal = cm.H || cm.HIGH || cm.O;
      const cuVal = cm.L || cm.LOW || cm.U;
      if (lv !== null && coVal && cuVal) {
        out.CORNER_LINE = lv; out.CO = coVal; out.CU = cuVal;
      }
    } else if (ot === "FHA") {
      const ln = lines.find((x) => x.main) || lines[0];
      const cm = parseCombs(ln);
      if (cm.H && cm.D && cm.A) {
        out.HT_H = cm.H; out.HT_D = cm.D; out.HT_A = cm.A;
      }
    } else if (ot === "FHL") {
      const ln = lines.find((x) => x.main) || lines[0];
      const lv = parseHkjcCondLineJS(ln.condition);
      const cm = parseCombs(ln);
      const hoVal = cm.H || cm.HIGH || cm.O;
      const huVal = cm.L || cm.LOW || cm.U;
      if (lv !== null && hoVal && huVal) {
        out.HT_OU_LINE = lv; out.HT_O = hoVal; out.HT_U = huVal;
      }
    }
  }
  return out;
}

function detectGenderJS(...texts) {
  let foundMale = false;
  for (const raw of texts) {
    const s = String(raw || "").trim();
    if (!s) continue;
    if (/女足|女子|女聯|女盃|女超/.test(s)) return "female";
    if (/\(\s*w\s*\)|\b(women|women's|womens|ladies|female|girls|alw|wsl|uwcl|nwsl|w-league)\b/i.test(s)) {
      return "female";
    }
    if (/男足|男子/.test(s) || /\(\s*m\s*\)|\b(men|men's|mens)\b/i.test(s)) {
      foundMale = true;
    }
  }
  return foundMale ? "male" : "unknown";
}

function getLeagueExpectedGenderJS(leagueCode) {
  const code = String(leagueCode || "").trim().toUpperCase();
  if (!code) return "male";
  if (detectGenderJS(code) === "female") return "female";
  return "male";
}

function isGenderCompatibleJS(expectedGender, actualGender) {
  const exp = String(expectedGender || "male").toLowerCase();
  const act = String(actualGender || "unknown").toLowerCase();
  if (act === "female" && exp !== "female") return false;
  if (exp === "female" && act === "male") return false;
  return true;
}

function detectFixtureGenderJS(item) {
  if (!item) return "unknown";
  const explicit = String(item.gender || "").trim().toLowerCase();
  const home = item.analysis?.home_team || item.home_team || "";
  const away = item.analysis?.away_team || item.away_team || "";
  const fromLabels = detectGenderJS(
    item.league_zh,
    item.tournament_zh,
    item.tournament_code,
    home,
    away,
    zhTeam(home),
    zhTeam(away)
  );
  if (explicit === "female" || fromLabels === "female") return "female";
  if (explicit === "male" || fromLabels === "male") return "male";
  return "unknown";
}

function isNonSeniorMensHkjcLabelJS(text) {
  const s = String(text || "").trim();
  if (!s) return false;
  if (detectGenderJS(s) === "female") return true;
  if (/青年|預備組|後備/.test(s)) return true;
  if (/\b(u-?1[7-9]|u-?2[0-3]|youth|reserves?|b\s*team)\b/i.test(s)) {
    return true;
  }
  return false;
}

function isHkjcMatchInPlayJS(rawMatch) {
  const st = String(rawMatch?.status || "").toUpperCase();
  if (st.includes("INPLAY") || st.includes("IN_PLAY") || st === "LIVE" || st === "CLOSED" || st === "COMPLETED") {
    return true;
  }
  const rr = rawMatch?.runningResult;
  if (rr && (rr.homeScore !== null && rr.homeScore !== undefined || rr.awayScore !== null && rr.awayScore !== undefined)) {
    return true;
  }
  const pools = rawMatch?.foPools || [];
  if (pools.length && pools.every((p) => p?.inplay === true)) {
    return true;
  }
  return false;
}

function teamMatchesHkjcObjJS(canonName, hkjcTeamObj, expectedGender = "male") {
  if (!canonName || !hkjcTeamObj) return false;
  const hCh = String(hkjcTeamObj.name_ch || "").trim();
  const hEn = String(hkjcTeamObj.name_en || "").trim();
  // Strict gender hard-isolation + youth/reserve block
  const teamGender = detectGenderJS(hCh, hEn);
  if (!isGenderCompatibleJS(expectedGender, teamGender)) {
    return false;
  }
  if (expectedGender === "male" && (isNonSeniorMensHkjcLabelJS(hCh) || isNonSeniorMensHkjcLabelJS(hEn))) {
    return false;
  }
  const zhCanon = zhTeam(canonName);
  if (hCh && zhCanon) {
    if (hCh === zhCanon) return true;
    // Allow substring only when neither is a distinct city-rival club (e.g. 西悉尼流浪者 vs FC悉尼)
    const minLen = Math.min(hCh.length, zhCanon.length);
    if (minLen >= 3 && (hCh.includes(zhCanon) || zhCanon.includes(hCh))) {
      const distinctPair =
        (hCh.includes("西悉尼") !== zhCanon.includes("西悉尼")) ||
        (hCh.includes("曼聯") !== zhCanon.includes("曼聯")) ||
        (hCh.includes("曼城") !== zhCanon.includes("曼城")) ||
        (hCh.includes("國米") !== zhCanon.includes("國米")) ||
        (hCh.includes("國際米蘭") !== zhCanon.includes("國際米蘭"));
      if (!distinctPair) return true;
    }
  }
  const fCanon = foldTeamKeyJS(canonName);
  const fEn = foldTeamKeyJS(hEn);
  if (fCanon && fEn) {
    if (fCanon === fEn) return true;
    // Avoid short city-name collisions like "sydney" matching "western sydney wanderers"
    const shorter = fCanon.length <= fEn.length ? fCanon : fEn;
    const longer = fCanon.length <= fEn.length ? fEn : fCanon;
    if (shorter.length >= 6 && shorter.split(" ").length >= 2 && longer.includes(shorter)) {
      return true;
    }
  }
  return false;
}

async function fetchLiveFootballOddsFromWorker() {
  const workerUrl = getFbWorkerUrl();
  if (!workerUrl) {
    toggleFbWorkerBox(true);
    showToast("請先貼上你的免費 Cloudflare Worker 網址", 3600);
    return;
  }
  await ensureReady();
  const fixtures = STATIC_SNAPSHOT ? (STATIC_SNAPSHOT.fixtures || []) : CURRENT_FIXTURES;
  if (!fixtures.length) {
    showToast("目前未有可更新之賽程清單");
    return;
  }

  const btn = document.getElementById("btn-fb-live-worker");
  const bar = document.getElementById("fb-worker-bar");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 連線馬會實盤中...";
  }
  if (bar) {
    bar.style.display = "block";
    bar.style.background = "var(--sky-bg)";
    bar.style.color = "var(--accent)";
    bar.textContent = "⚡ 正透過 Cloudflare Worker 抓取馬會足球實盤（主客和 / 大小球 / 讓球 / 角球 / 半場 FHA・FHL）...";
  }

  try {
    const mergedRaw = {};
    // Fetch paired batches + Half-Time FHA/FHL across first 2 pages in parallel (tolerant per-batch)
    const tasks = [];
    for (const batch of HKJC_FB_POOL_BATCHES) {
      for (let page = 0; page < 2; page++) {
        tasks.push({ batch, startIndex: page * 25 + 1, endIndex: (page + 1) * 25 });
      }
    }

    const settled = await Promise.allSettled(
      tasks.map(async ({ batch, startIndex, endIndex }) => {
        const resp = await fetch(workerUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            variables: {
              fbOddsTypes: batch,
              fbOddsTypesM: batch,
              inplayOnly: false,
              featuredMatchesOnly: false,
              startDate: null,
              endDate: null,
              tournIds: null,
              matchIds: null,
              tournId: null,
              tournProfileId: null,
              subType: null,
              startIndex,
              endIndex,
              frontEndIds: null,
              earlySettlementOnly: false,
              showAllMatch: false,
              tday: null,
              tIdList: null,
            },
            query: HKJC_FB_MATCH_LIST_QUERY,
          }),
        });
        if (!resp.ok) throw new Error(`Worker HTTP ${resp.status}`);
        return await resp.json();
      })
    );
    const responses = settled.filter((x) => x.status === "fulfilled").map((x) => x.value);
    if (!responses.length) {
      const firstErr = settled.find((x) => x.status === "rejected")?.reason;
      throw firstErr || new Error("無法連線 Worker");
    }

    for (const body of responses) {
      const list = body?.data?.matches || [];
      for (const m of list) {
        if (!m?.id) continue;
        if (!mergedRaw[m.id]) {
          mergedRaw[m.id] = { ...m, foPools: [...(m.foPools || [])] };
        } else {
          const seen = new Set((mergedRaw[m.id].foPools || []).map((p) => p.oddsType));
          for (const p of m.foPools || []) {
            if (p?.oddsType && !seen.has(p.oddsType)) {
              mergedRaw[m.id].foPools.push(p);
              seen.add(p.oddsType);
            }
          }
        }
      }
    }

    let genderBlockedCount = 0;
    const hkjcMatches = Object.values(mergedRaw).filter((hm) => {
      if (isHkjcMatchInPlayJS(hm)) return false;
      const t = hm?.tournament || {};
      const hmGender = detectGenderJS(
        t.code,
        t.name_en,
        t.name_ch,
        hm.homeTeam?.name_en,
        hm.homeTeam?.name_ch,
        hm.awayTeam?.name_en,
        hm.awayTeam?.name_ch
      );
      if (hmGender === "female") {
        genderBlockedCount++;
        return false;
      }
      if (
        isNonSeniorMensHkjcLabelJS(t.code) ||
        isNonSeniorMensHkjcLabelJS(t.name_en) ||
        isNonSeniorMensHkjcLabelJS(t.name_ch)
      ) {
        return false;
      }
      hm._detectedGender = hmGender;
      return true;
    });
    let matchedCount = 0;

    for (const item of fixtures) {
      const an = item.analysis;
      const expectedGender = getLeagueExpectedGenderJS(item.league);
      if (!isGenderCompatibleJS(expectedGender, detectFixtureGenderJS(item))) {
        continue;
      }
      const hit = hkjcMatches.find(
        (hm) =>
          isGenderCompatibleJS(expectedGender, hm._detectedGender || "unknown") &&
          teamMatchesHkjcObjJS(an.home_team, hm.homeTeam, expectedGender) &&
          teamMatchesHkjcObjJS(an.away_team, hm.awayTeam, expectedGender)
      );
      if (!hit) continue;
      const flat = extractFlatOddsFromHkjcMatchJS(hit);
      if (!Object.keys(flat).length) continue;

      item.odds = { ...(item.odds || {}), ...flat };
      item.analysis = rebuildMarketsAndEV(
        an,
        flat.H ?? item.odds.H ?? null,
        flat.D ?? item.odds.D ?? null,
        flat.A ?? item.odds.A ?? null,
        flat.O25 ?? item.odds.O25 ?? null,
        flat.U25 ?? item.odds.U25 ?? null,
        flat.OU_LINE ?? 2.5,
        flat.AH_LINE ?? item.odds.AH_LINE ?? null,
        flat.AHH ?? item.odds.AHH ?? null,
        flat.AHA ?? item.odds.AHA ?? null,
        flat.CORNER_LINE ?? item.odds.CORNER_LINE ?? null,
        flat.CO ?? item.odds.CO ?? null,
        flat.CU ?? item.odds.CU ?? null,
        {
          htH: flat.HT_H ?? item.odds.HT_H ?? null,
          htD: flat.HT_D ?? item.odds.HT_D ?? null,
          htA: flat.HT_A ?? item.odds.HT_A ?? null,
          htOuLine: flat.HT_OU_LINE ?? item.odds.HT_OU_LINE ?? null,
          htO: flat.HT_O ?? item.odds.HT_O ?? null,
          htU: flat.HT_U ?? item.odds.HT_U ?? null,
        }
      );
      const src = String(item.source || "");
      if (!src.includes("HKJC即時")) {
        item.source = src ? `${src}+HKJC即時` : "HKJC即時";
      }
      matchedCount++;
    }

    if (STATIC_SNAPSHOT?.fixtures) {
      STATIC_SNAPSHOT.fixtures.sort((a, b) => {
        const aAnc = a.analysis.is_parlay_anchor ? 1 : 0;
        const bAnc = b.analysis.is_parlay_anchor ? 1 : 0;
        if (bAnc !== aAnc) return bAnc - aAnc;
        const aEv = a.analysis.best_value_bet?.ev ?? -1;
        const bEv = b.analysis.best_value_bet?.ev ?? -1;
        if (bEv !== aEv) return bEv - aEv;
        return (b.analysis.rules?.signal_score || 0) - (a.analysis.rules?.signal_score || 0);
      });
    }

    await loadFixtures();
    if (bar) {
      bar.style.background = matchedCount > 0 ? "var(--emerald-bg)" : "var(--amber-bg)";
      bar.style.color = matchedCount > 0 ? "var(--emerald)" : "var(--gold)";
      const genderNote = genderBlockedCount > 0 ? `（已隔離 ${genderBlockedCount} 場女子賽事）` : "";
      bar.textContent =
        matchedCount > 0
          ? `✅ 已直連馬會實盤（掃描 ${hkjcMatches.length} 場${genderNote}）：成功即時覆蓋 ${matchedCount} 場賽事之全場及半場 (FHA/FHL) 賠率並重算全部 EV 與風控！`
          : `ℹ️ 已掃描馬會 ${hkjcMatches.length} 場實盤${genderNote}，但目前暫未對齊到本頁篩選範圍內之 16 項聯賽賽事。`;
    }
    showToast(`✅ 馬會實盤即時更新 ${matchedCount} 場！`);
  } catch (e) {
    if (bar) {
      bar.style.background = "var(--rose-bg)";
      bar.style.color = "var(--rose)";
      bar.textContent = `❌ 抓取馬會實盤失敗：${e.message}`;
    }
    showToast(`抓取失敗：${e.message}`, 4200);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "⚡ 2秒抓馬會實盤";
    }
  }
}

/* ---------------- Boot ---------------- */
window.addEventListener("DOMContentLoaded", async () => {
  refreshFbWorkerBadge();
  refreshKeyBadge();
  bindAnalyzerOddsInputListeners();
  INIT_PROMISE = loadStatus();
  await INIT_PROMISE;
  await loadFixtures();
});
