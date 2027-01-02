/* HKJC Racing Quant v2 Mobile Dashboard Logic (10-Factor + Discounted Harville + OCR + Backtest) */

let RACING_DATA = null;
let POST_RACE_REVIEW = null;
let EXPANDED_REVIEW_DATE = null;
let CURRENT_RACE_NO = 1;
let CURRENT_EXOTIC_POOL = "PQ"; // Q | PQ | TCE | F4 | QTT
const MODEL_BLEND_WEIGHT = 0.35; // 35% Model + 65% De-vigged HKJC Market (validated walk-forward)
// Lo & Bacon-Shone Discounted Harville exponents (matching models.py)
const GAMMA_2 = 0.84;
const GAMMA_3 = 0.74;
const GAMMA_4 = 0.68;

// User-entered or OCR-scanned live HKJC Win odds per race: { [raceNo]: { [horseNo]: odd } }
let LIVE_ODDS_BY_RACE = {};

function esc(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function pct(v, d = 1) {
  if (v === null || v === undefined || Number.isNaN(v)) return "-";
  return `${(v * 100).toFixed(d)}%`;
}

function signedPct(v, d = 1) {
  if (v === null || v === undefined || Number.isNaN(v)) return "-";
  const n = v * 100;
  return `${n >= 0 ? "+" : ""}${n.toFixed(d)}%`;
}

function showToast(msg, duration = 3000) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.remove("show"), duration);
}

const SCRATCHED_MARKER_RE =
  /(退出競賽|已退出|退出|退賽|停售|取消|SCRATCHED|WITHDRAWN|NON[- ]?RUNNER|SUSPENDED|\bSCR\b|\bWD\b|\bNR\b|\bSUSP\b)/i;

function isScratchedMarkerJS(val) {
  if (val === null || val === undefined) return false;
  const s = String(val).trim();
  return Boolean(s && SCRATCHED_MARKER_RE.test(s));
}

function isEmptyOrDashOddsJS(val) {
  if (val === null || val === undefined) return true;
  const s = String(val).trim().toUpperCase();
  return s === "" || s === "-" || s === "---" || s === "N/A" || s === "NULL";
}

function isRunnerScratchedJS(runner) {
  if (!runner || typeof runner !== "object") return false;
  if (runner.scratched === true || runner.is_scratched === true) return true;
  for (const k of ["status", "runner_status", "sell_status", "horse_name", "draw_raw", "jockey", "jockey_raw", "oddsValue"]) {
    if (isScratchedMarkerJS(runner[k])) return true;
  }
  if (typeof runner.live_win_odds === "string" && isScratchedMarkerJS(runner.live_win_odds)) return true;
  return false;
}

/** Filter out scratched runners prior to probability normalization, EV, and Harville calculations. */
function filterScratchedRunners(runners) {
  return (runners || []).filter((r) => !isRunnerScratchedJS(r));
}

// Synchronous pure-JS SHA-256 (matches Python hashlib.sha256 & Cloudflare Worker sha256Hex)
function sha256HexJS(input) {
  const rightRotate = (v, amt) => (v >>> amt) | (v << (32 - amt));
  const maxWord = 4294967296;
  const utf8 = new TextEncoder().encode(String(input ?? ""));
  const bitLen = utf8.length * 8;
  const words = [];
  const hash = [
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ];
  const k = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  for (let i = 0; i < utf8.length; i++) {
    words[i >> 2] |= utf8[i] << ((3 - (i % 4)) * 8);
  }
  words[utf8.length >> 2] |= 0x80 << ((3 - (utf8.length % 4)) * 8);
  const paddedLen = (((utf8.length + 8) >> 6) + 1) * 16;
  while (words.length < paddedLen) words.push(0);
  words[paddedLen - 2] = Math.floor(bitLen / maxWord);
  words[paddedLen - 1] = bitLen >>> 0;

  for (let j = 0; j < words.length; j += 16) {
    const w = words.slice(j, j + 16);
    for (let i = 16; i < 64; i++) {
      const s0 = rightRotate(w[i - 15], 7) ^ rightRotate(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rightRotate(w[i - 2], 17) ^ rightRotate(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = hash;
    for (let i = 0; i < 64; i++) {
      const S1 = rightRotate(e, 6) ^ rightRotate(e, 11) ^ rightRotate(e, 25);
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + S1 + ch + k[i] + w[i]) >>> 0;
      const S0 = rightRotate(a, 2) ^ rightRotate(a, 13) ^ rightRotate(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) >>> 0;
    }
    hash[0] = (hash[0] + a) >>> 0;
    hash[1] = (hash[1] + b) >>> 0;
    hash[2] = (hash[2] + c) >>> 0;
    hash[3] = (hash[3] + d) >>> 0;
    hash[4] = (hash[4] + e) >>> 0;
    hash[5] = (hash[5] + f) >>> 0;
    hash[6] = (hash[6] + g) >>> 0;
    hash[7] = (hash[7] + h) >>> 0;
  }
  return hash.map((v) => v.toString(16).padStart(8, "0")).join("");
}

function computeScratchedHashJS(dataOrRaces) {
  const byRace = {};
  const addRace = (r) => {
    if (!r || !r.race_no) return;
    const rno = Number(r.race_no);
    const s = new Set((r.scratched_nos || []).map(Number).filter((x) => Number.isInteger(x) && x > 0));
    for (const runner of r.runners || []) {
      if (isRunnerScratchedJS(runner) && runner.horse_no) s.add(Number(runner.horse_no));
    }
    if (s.size > 0) byRace[rno] = Array.from(s).sort((a, b) => a - b);
  };
  if (Array.isArray(dataOrRaces)) {
    dataOrRaces.forEach(addRace);
  } else if (dataOrRaces?.races) {
    dataOrRaces.races.forEach(addRace);
  } else if (dataOrRaces?.race_no) {
    addRace(dataOrRaces);
  }
  const parts = Object.entries(byRace)
    .map(([rno, nos]) => [Number(rno), nos])
    .sort((a, b) => a[0] - b[0])
    .map(([rno, nos]) => `R${rno}:${nos.join(",")}`);
  const canonical = parts.length ? parts.join(";") : "NONE";
  return sha256HexJS(canonical).slice(0, 12);
}

function discountedHarvillePlaceProbsJS(winProbs, placeSpots = 3) {
  const n = winProbs.length;
  if (n <= placeSpots) return winProbs.map(() => 1.0);
  const w2 = winProbs.map((p) => Math.pow(Math.max(1e-9, p), GAMMA_2));
  const w3 = winProbs.map((p) => Math.pow(Math.max(1e-9, p), GAMMA_3));
  const sumW2 = w2.reduce((a, b) => a + b, 0);
  const sumW3 = w3.reduce((a, b) => a + b, 0);
  const out = new Array(n).fill(0);
  for (let i = 0; i < n; i++) {
    const pi = winProbs[i];
    let p2 = 0;
    let p3 = 0;
    for (let j = 0; j < n; j++) {
      if (j === i) continue;
      const pj = winProbs[j];
      const rem2J = Math.max(1e-9, sumW2 - w2[j]);
      p2 += pj * (w2[i] / rem2J);
      if (placeSpots >= 3) {
        for (let k = 0; k < n; k++) {
          if (k === i || k === j) continue;
          const rem3JK = Math.max(1e-9, sumW3 - w3[j] - w3[k]);
          p3 += pj * (w2[k] / rem2J) * (w3[i] / rem3JK);
        }
      }
    }
    out[i] = Math.max(0.01, Math.min(0.99, pi + p2 + (placeSpots >= 3 ? p3 : 0)));
  }
  return out;
}

function _oddsStoragePrefix() {
  const dt = RACING_DATA?.meeting?.date || "latest";
  const vc = (RACING_DATA?.meeting?.venue_code || "HK").toUpperCase();
  return `hkjc_live_odds_${dt}_${vc}_`;
}

function _oddsStorageKey() {
  const scrHash = RACING_DATA?.scratched_hash || computeScratchedHashJS(RACING_DATA);
  return `${_oddsStoragePrefix()}${scrHash}`;
}

function _purgeStaleOddsStorageKeys(activeKey) {
  try {
    const dt = RACING_DATA?.meeting?.date || "latest";
    const legacyKey = `hkjc_live_odds_${dt}`;
    const prefix = _oddsStoragePrefix();
    const toRemove = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (!k || k === activeKey) continue;
      if (k === legacyKey || k.startsWith(prefix)) toRemove.push(k);
    }
    toRemove.forEach((k) => localStorage.removeItem(k));
  } catch {
    // Ignore storage access errors
  }
}

function loadSavedOdds() {
  try {
    const activeKey = _oddsStorageKey();
    let raw = localStorage.getItem(activeKey);
    if (!raw) {
      // Migrate active horses only from any prior scratched_hash key of the same meeting
      const dt = RACING_DATA?.meeting?.date || "latest";
      const prefix = _oddsStoragePrefix();
      let prevKey = null;
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && (k.startsWith(prefix) || k === `hkjc_live_odds_${dt}`)) {
          prevKey = k;
          break;
        }
      }
      if (prevKey) {
        raw = localStorage.getItem(prevKey);
        _purgeStaleOddsStorageKeys(activeKey);
      }
    }
    LIVE_ODDS_BY_RACE = raw ? JSON.parse(raw) : {};
    // Strip any scratched runners from loaded odds immediately
    for (const race of RACING_DATA?.races || []) {
      const rno = race.race_no;
      if (!LIVE_ODDS_BY_RACE[rno]) continue;
      for (const runner of race.runners || []) {
        if (isRunnerScratchedJS(runner)) {
          delete LIVE_ODDS_BY_RACE[rno][runner.horse_no];
        }
      }
    }
  } catch {
    LIVE_ODDS_BY_RACE = {};
  }
}

function persistOdds() {
  try {
    const activeKey = _oddsStorageKey();
    localStorage.setItem(activeKey, JSON.stringify(LIVE_ODDS_BY_RACE));
    _purgeStaleOddsStorageKeys(activeKey);
  } catch {
    // Ignore storage quota / private-mode errors
  }
}

function switchRaceTab(tab) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tab}`);
  });
}

function hydrateAutoLiveOdds() {
  for (const race of RACING_DATA?.races || []) {
    const rno = race.race_no;
    const scrSet = new Set(
      (race.runners || []).filter((x) => isRunnerScratchedJS(x)).map((x) => Number(x.horse_no))
    );
    if (LIVE_ODDS_BY_RACE[rno]) {
      for (const hno of scrSet) delete LIVE_ODDS_BY_RACE[rno][hno];
    }
    const autoWin = race.live_odds_meta?.win_odds;
    if (!autoWin) continue;
    if (!LIVE_ODDS_BY_RACE[rno]) LIVE_ODDS_BY_RACE[rno] = {};
    for (const [hnoStr, oddVal] of Object.entries(autoWin)) {
      const hno = Number(hnoStr);
      if (scrSet.has(hno)) continue;
      const odd = Number(oddVal);
      // Only fill if user hasn't already manually overridden or OCR'd this horse
      if (!LIVE_ODDS_BY_RACE[rno][hno] && Number.isFinite(odd) && odd > 1.0) {
        LIVE_ODDS_BY_RACE[rno][hno] = odd;
      }
    }
  }
}

async function loadRacingSnapshot() {
  const bust = `t=${Date.now()}&r=${Math.random().toString(36).slice(2, 8)}`;
  const fetchOpts = {
    cache: "reload",
    headers: { "Cache-Control": "no-cache, no-store, max-age=0", Pragma: "no-cache" },
  };
  try {
    const resp = await fetch(`data/racing_snapshot.json?${bust}`, fetchOpts);
    if (!resp.ok) throw new Error("無法載入賽馬分析快照 (data/racing_snapshot.json)");
    RACING_DATA = await resp.json();
    POST_RACE_REVIEW = RACING_DATA?.post_race_review || null;
    if (!POST_RACE_REVIEW) {
      try {
        const revResp = await fetch(`data/post_race_review.json?${bust}`, fetchOpts);
        if (revResp.ok) POST_RACE_REVIEW = await revResp.json();
      } catch (_) {}
    }
    loadSavedOdds();
    hydrateAutoLiveOdds();
    renderAll();
    return true;
  } catch (e) {
    const pill = document.getElementById("race-status-pill");
    if (pill) pill.textContent = "載入失敗";
    const detail = document.getElementById("race-detail-container");
    if (detail) {
      detail.innerHTML = `<div class="card empty-state">${esc(e?.message || "載入失敗")}</div>`;
    }
    // Keep Post-Race Review tab isolated & usable even if main snapshot fails
    if (!POST_RACE_REVIEW) {
      try {
        const revResp = await fetch(`data/post_race_review.json?${bust}`, fetchOpts);
        if (revResp.ok) POST_RACE_REVIEW = await revResp.json();
      } catch (_) {}
    }
    safeRenderPostRaceReview();
    return false;
  }
}

async function reloadRacingSnapshot() {
  const ok = await loadRacingSnapshot();
  if (ok) {
    showToast("✅ 已繞過快取重新讀取最新賽馬排位與模型分析！");
  } else {
    showToast("⚠️ 賽馬分析快照載入失敗，請檢查資料檔案或網路連線。");
  }
}

function compBadgeHtml(label) {
  if (!label) return "";
  const cls =
    label === "重心分明"
      ? "comp-clear"
      : (label === "混戰場次" || label === "新馬混戰")
        ? "comp-open"
        : "comp-even";
  return `<span class="comp-badge ${cls}">${esc(label)}</span>`;
}

function getTodayHKTDateStr() {
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Hong_Kong",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(new Date());
    const y = parts.find((p) => p.type === "year")?.value || "";
    const m = parts.find((p) => p.type === "month")?.value || "";
    const d = parts.find((p) => p.type === "day")?.value || "";
    if (y && m && d) return `${y}-${m}-${d}`;
  } catch (_) {}
  const hkt = new Date(Date.now() + 8 * 3600 * 1000);
  return hkt.toISOString().slice(0, 10);
}

function isStaleMeetingDate(dateStr) {
  const s = String(dateStr || "").trim().slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  return s < getTodayHKTDateStr();
}

function renderAll() {
  const m = RACING_DATA?.meeting || {};
  const hs = RACING_DATA?.history_summary || {};
  const mCount = hs.meetings_analyzed || 0;
  if (mCount) {
    const jTitle = document.getElementById("jockey-board-title");
    const tTitle = document.getElementById("trainer-board-title");
    if (jTitle) jTitle.textContent = `🏇 騎師近 ${mCount} 次賽馬日戰績榜`;
    if (tTitle) tTitle.textContent = `📋 練馬師近 ${mCount} 次賽馬日戰績榜`;
  }

  const meetingDate = String(m.date || "").trim().slice(0, 10);
  const hasRaces = Boolean(RACING_DATA?.races?.length);
  const staleMeeting = Boolean(
    RACING_DATA?.stale_racecard_skipped || (meetingDate && isStaleMeetingDate(meetingDate))
  );

  if (!RACING_DATA || !hasRaces || staleMeeting) {
    const updLabel = m.updated_at || RACING_DATA?.generated_at || `${getTodayHKTDateStr()} HKT`;
    const statusPill = document.getElementById("race-status-pill");
    if (statusPill) statusPill.textContent = `☁️ 更新：${updLabel}（非賽日）`;
    const kpiMeeting = document.getElementById("kpi-meeting");
    if (kpiMeeting) kpiMeeting.textContent = "非賽日／待公布";
    const kpiMeetingSub = document.getElementById("kpi-meeting-sub");
    if (kpiMeetingSub) kpiMeetingSub.textContent = "等待馬會公布下一賽日排位";
    const kpiRaces = document.getElementById("kpi-races-n");
    if (kpiRaces) kpiRaces.textContent = "0 場";
    const kpiHistSub = document.getElementById("kpi-history-sub");
    if (kpiHistSub) {
      kpiHistSub.textContent = `參考近 ${hs.meetings_analyzed || 0} 次賽日（${hs.total_starts || 0} 匹次）`;
    }
    const kpiTop = document.getElementById("kpi-top-banker");
    if (kpiTop) kpiTop.textContent = "暫無今期場次";
    const kpiTopSub = document.getElementById("kpi-top-banker-sub");
    if (kpiTopSub) kpiTopSub.textContent = "可先查看「賽後檢討」或「Walk-Forward 回測」";
    const kpiPace = document.getElementById("kpi-race-pace");
    if (kpiPace) kpiPace.textContent = "-";
    const kpiPaceSub = document.getElementById("kpi-race-pace-sub");
    if (kpiPaceSub) kpiPaceSub.textContent = "待下一賽日排位公布";

    const wtCard = document.getElementById("weather-track-card");
    if (wtCard) {
      wtCard.style.display = "none";
      wtCard.innerHTML = "";
    }
    const pills = document.getElementById("race-pills");
    if (pills) pills.innerHTML = "";

    const staleNote =
      staleMeeting && (meetingDate || RACING_DATA?.skipped_stale_date)
        ? `（已自動隱藏過期舊排位 ${esc(meetingDate || RACING_DATA?.skipped_stale_date)}）`
        : "";
    const detail = document.getElementById("race-detail-container");
    if (detail) {
      detail.innerHTML = `<div class="card empty-state" style="text-align:center; padding:28px 18px;">
        <div style="font-size:18px; font-weight:800; margin-bottom:8px;">📅 非賽日 ／ 等待下一賽日排位公布</div>
        <div style="font-size:13px; color:var(--text-muted); line-height:1.6; margin-bottom:14px;">
          目前無最新有效賽馬日排位表（馬會通常於賽前 2 日公布排位與初盤）${staleNote}。<br/>
          系統不會將過期舊排位當作今期場次顯示。
        </div>
        <button type="button" class="btn btn-primary btn-sm" onclick="switchRaceTab('review')">📋 查看最近賽後檢討</button>
      </div>`;
    }
    const bestEl = document.getElementById("best-bets-container");
    if (bestEl) {
      bestEl.innerHTML = `<div class="card empty-state">📅 非賽日 ／ 等待下一賽日排位公布，暫無今期重心精選。</div>`;
    }
    renderLeaderboards();
    safeRenderPostRaceReview();
    renderBacktest();
    return;
  }

  document.getElementById("race-status-pill").textContent = `☁️ 更新：${m.updated_at || "-"}`;
  document.getElementById("kpi-meeting").textContent = `${m.date || "-"} ${m.venue || ""}`;
  document.getElementById("kpi-meeting-sub").textContent = `${m.weekday || ""} · 官方排位表`;
  document.getElementById("kpi-races-n").textContent = `${m.total_races || RACING_DATA.races.length} 場`;
  document.getElementById("kpi-history-sub").textContent = `參考近 ${hs.meetings_analyzed || 0} 次賽日（${hs.total_starts || 0} 匹次）`;

  const topB = RACING_DATA.best_bets?.[0];
  if (topB) {
    const safePrefix = topB.is_safe_anchor ? "🛡️ " : "⚠️ ";
    const wpShow = topB.blended_win_prob ?? topB.win_prob;
    const ppShow = topB.blended_place_prob ?? topB.place_prob;
    const oddNote = topB.live_win_odds ? ` · 實盤 ${topB.live_win_odds}倍` : "";
    document.getElementById("kpi-top-banker").textContent = `${safePrefix}R${topB.race_no} #${topB.horse_no} ${topB.horse_name}`;
    document.getElementById("kpi-top-banker-sub").textContent =
      `${topB.is_safe_anchor ? "穩健重心" : "具風險提示"} · 獨贏 ${pct(wpShow)} · 位置 ${pct(ppShow)}${oddNote}`;
  }

  // Render race pills
  const pills = document.getElementById("race-pills");
  pills.innerHTML = RACING_DATA.races
    .map(
      (r) => `<button type="button" class="race-pill ${r.race_no === CURRENT_RACE_NO ? "active" : ""}" onclick="selectRace(${r.race_no})">
        R${r.race_no} · ${r.distance}m
      </button>`
    )
    .join("");

  renderWeatherTrackCard();
  renderRaceDetail(CURRENT_RACE_NO);
  renderBestBets();
  renderLeaderboards();
  safeRenderPostRaceReview();
  renderBacktest();
}

function _degreesToCompassZH(deg) {
  if (deg === null || deg === undefined || Number.isNaN(Number(deg))) return "";
  const dirs = ["北風", "東北風", "東風", "東南風", "南風", "西南風", "西風", "西北風"];
  const idx = Math.floor((((Number(deg) % 360) + 360) % 360 + 22.5) / 45) % 8;
  return dirs[idx];
}

/* ---------------- Bilingual HKO Weather Warning Classifier ---------------- */
const WET_TRACK_WARNING_CODES_JS = new Set([
  "WRAIN", "WRAINA", "WRAINR", "WRAINB",
  "WTS", "WTCSGNL", "WL",
  "TC1", "TC3", "TC8NE", "TC8NW", "TC8SE", "TC8SW", "TC9", "TC10",
]);
const STRONG_WIND_WARNING_CODES_JS = new Set(["WMSGNL"]);
const NON_WET_WARNING_CODES_JS = new Set(["WCOLD", "WHOT", "WFROST", "WFIRE", "WFIREY", "WFIRER"]);

const WET_TRACK_WARNING_RE =
  /暴雨|黃雨|紅雨|黑雨|雷暴|熱帶氣旋|颱風|烈風|暴風|八號|九號|十號|風球|山泥傾瀉|rainstorm|thunderstorm|tropical\s*cyclone|typhoon|storm\s*signal|gale|landslip/i;
const STRONG_WIND_WARNING_RE = /強烈季候風|季候風|strong\s*monsoon|monsoon/i;
const NON_WET_WARNING_RE = /寒冷|乾燥|酷熱|霜凍|火災危險|cold\s*weather|dry|very\s*hot|frost|fire\s*danger/i;
const STRONG_WIND_ADVISORY_LABEL = "吹強風／留意直路風向";

function classifySingleHkoWarningJS(name, code = "") {
  const c = String(code || "").trim().toUpperCase();
  const n = String(name || "").trim();
  if (WET_TRACK_WARNING_CODES_JS.has(c) || WET_TRACK_WARNING_RE.test(n)) {
    return "wet_track";
  }
  if (STRONG_WIND_WARNING_CODES_JS.has(c) || STRONG_WIND_WARNING_RE.test(n)) {
    return "strong_wind";
  }
  if (NON_WET_WARNING_CODES_JS.has(c) || NON_WET_WARNING_RE.test(n)) {
    return "non_wet";
  }
  return "non_wet";
}

function classifyHkoWarningsJS(rawOrList) {
  const entries = [];
  if (Array.isArray(rawOrList)) {
    for (const item of rawOrList) {
      if (typeof item === "string" && item.trim()) {
        entries.push({ code: "", name: item.trim() });
      } else if (item && typeof item === "object" && item.name && item.actionCode !== "CANCEL") {
        entries.push({ code: String(item.code || "").trim().toUpperCase(), name: String(item.name).trim() });
      }
    }
  } else if (rawOrList && typeof rawOrList === "object") {
    for (const [k, v] of Object.entries(rawOrList)) {
      if (!v || typeof v !== "object" || !v.name || v.actionCode === "CANCEL") continue;
      entries.push({ code: String(v.code || k).trim().toUpperCase(), name: String(v.name).trim() });
    }
  }

  const activeWarnings = [];
  const wetWarnings = [];
  const windWarnings = [];
  const nonWetWarnings = [];

  for (const e of entries) {
    const category = classifySingleHkoWarningJS(e.name, e.code);
    const rec = { code: e.code, name: e.name, category };
    activeWarnings.push(rec);
    if (category === "wet_track") wetWarnings.push(rec);
    else if (category === "strong_wind") windWarnings.push(rec);
    else nonWetWarnings.push(rec);
  }

  const wetTrackRisk = wetWarnings.length > 0;
  const strongWindAdvisory = windWarnings.length > 0;
  return {
    activeWarnings,
    wetWarnings,
    windWarnings,
    nonWetWarnings,
    wetTrackRisk,
    strongWindAdvisory,
    strongWindNote: strongWindAdvisory ? STRONG_WIND_ADVISORY_LABEL : "",
  };
}

function renderWeatherTrackCard() {
  const box = document.getElementById("weather-track-card");
  if (!box) return;
  const wt = RACING_DATA?.weather_track;
  if (!wt) {
    box.style.display = "none";
    return;
  }
  box.style.display = "block";

  const w = wt.weather || {};
  const t = wt.track || {};
  const spec = t.course_spec || {};
  const warns = w.active_warnings || [];

  const tempStr =
    w.temp_c !== null && w.temp_c !== undefined
      ? `${Number(w.temp_c).toFixed(1)}°C`
      : (w.forecast_temp_min_c != null && w.forecast_temp_max_c != null
          ? `${w.forecast_temp_min_c}–${w.forecast_temp_max_c}°C`
          : "暫無實測");
  const humStr = w.humidity_pct != null ? `濕度 ${Math.round(w.humidity_pct)}%` : "";
  const rain1hStr = w.rain_1h_mm != null ? `近1小時雨量 ${Number(w.rain_1h_mm).toFixed(1)}mm` : "";
  const nowSub = [w.temp_station ? `${w.temp_station}測站` : "", humStr, rain1hStr].filter(Boolean).join(" · ") || "點擊右側即時抓取天文台實況";

  const rainProb = w.rain_prob_pct != null ? Math.round(Number(w.rain_prob_pct)) : null;
  const rainTone = rainProb != null && rainProb >= 60 ? "text-neg" : (rainProb != null && rainProb >= 40 ? "text-gold" : "text-pos");
  const fcMain =
    rainProb != null
      ? `<span class="${rainTone}">降雨率 ${rainProb}%</span>${w.rain_window_mm ? ` · ${Number(w.rain_window_mm).toFixed(1)}mm` : ""}`
      : (w.psr ? `顯著降雨：${esc(w.psr)}` : (w.forecast_desc ? esc(w.forecast_desc.slice(0, 14)) : "暫無預報"));
  const fcRange =
    w.forecast_temp_min_c != null && w.forecast_temp_max_c != null
      ? `${w.forecast_temp_min_c}–${w.forecast_temp_max_c}°C`
      : "";
  const fcSub = [w.window_label || "", fcRange, w.forecast_desc || ""].filter(Boolean).join(" · ") || "賽時降雨與溫度預報";

  const windMain =
    w.wind_speed_kmh != null
      ? `${esc(w.wind_dir_zh || "")} ${Math.round(Number(w.wind_speed_kmh))} km/h`
      : (w.forecast_wind ? esc(w.forecast_wind.slice(0, 14)) : "待更新");
  const windSub = w.wind_note || w.forecast_wind || "賽道風向與直路順逆風評估";

  const goingTone = t.turf_tone || "emerald";
  const goingBadge = `<span class="tag tag-${esc(goingTone)}">${esc(t.turf_going || "好地")}</span>`;
  const awtBadge = t.has_awt_races && t.awt_going ? ` <span class="tag tag-slate">泥:${esc(t.awt_going)}</span>` : "";
  const readings = [];
  if (t.penetrometer != null) readings.push(`度地儀 ${Number(t.penetrometer).toFixed(2)}`);
  if (t.clegg_hammer != null) readings.push(`泥地硬度 ${Number(t.clegg_hammer).toFixed(1)}`);
  if (w.rain_24h_mm != null && Number(w.rain_24h_mm) > 0) readings.push(`24h雨量 ${Number(w.rain_24h_mm).toFixed(1)}mm`);
  if (t.watering_mm != null && Number(t.watering_mm) > 0) readings.push(`灑水 ${Number(t.watering_mm).toFixed(1)}mm`);
  const specDims = spec.width_m ? `闊 ${spec.width_m}m · 直路 ${spec.straight_m}m（${spec.narrowness || ""}）` : "";
  const trackSub = [spec.label || "", specDims, readings.join(" · ")].filter(Boolean).join(" · ");

  const wCls = classifyHkoWarningsJS(warns);
  const wetTrackRisk =
    typeof w.wet_track_risk === "boolean"
      ? w.wet_track_risk
      : (warns.length ? wCls.wetTrackRisk : Boolean(w.has_rain_or_storm_warning));
  const strongWindAdvisory =
    typeof w.strong_wind_advisory === "boolean"
      ? w.strong_wind_advisory
      : wCls.strongWindAdvisory;

  const warnBadges = wCls.activeWarnings.length
    ? wCls.activeWarnings
        .map((x) => {
          if (x.category === "wet_track") {
            return `<span class="tag tag-rose">⚠️ ${esc(x.name)}</span>`;
          }
          if (x.category === "strong_wind") {
            return `<span class="tag tag-sky">💨 ${esc(x.name)}（${STRONG_WIND_ADVISORY_LABEL}）</span>`;
          }
          return `<span class="tag tag-slate">ℹ️ ${esc(x.name)}</span>`;
        })
        .join(" ")
    : "";
  const srcText = (wt.sources || []).length ? wt.sources.join(" + ") : "馬會跑道規格庫";
  const noteCls =
    wetTrackRisk || (t.turf_wetness_level || 0) >= 2
      ? "alert"
      : ((t.turf_wetness_level || 0) === 1 ? "wet" : "");
  const windAdvisoryNote =
    !wetTrackRisk && strongWindAdvisory
      ? (w.strong_wind_note || STRONG_WIND_ADVISORY_LABEL)
      : "";
  const noteParts = [spec.bias_summary, t.rain_alert, windAdvisoryNote].filter(Boolean);

  box.innerHTML = `
    <div class="card-title" style="margin-bottom:10px; flex-wrap:wrap;">
      <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
        <span>🌤️ 馬場天氣與賽道狀況（${esc(wt.venue || "")}）</span>
        ${warnBadges}
      </div>
      <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
        <span class="text-muted" style="font-size:11px;">來源：${esc(srcText)}</span>
        <button id="btn-refresh-weather" type="button" class="btn btn-sm" onclick="refreshLiveWeatherClient()">🌦️ 即時刷新天氣</button>
      </div>
    </div>
    <div class="env-grid">
      <div class="env-box">
        <div class="env-label">🌡️ 馬場實時天氣（天文台）</div>
        <div class="env-val">${esc(tempStr)}</div>
        <div class="env-sub">${esc(nowSub)}</div>
      </div>
      <div class="env-box">
        <div class="env-label">🌧️ 賽時降雨與溫度預報</div>
        <div class="env-val">${fcMain}</div>
        <div class="env-sub">${esc(fcSub)}</div>
      </div>
      <div class="env-box">
        <div class="env-label">💨 風向與直路影響</div>
        <div class="env-val">${windMain}</div>
        <div class="env-sub">${esc(windSub)}</div>
      </div>
      <div class="env-box">
        <div class="env-label">🌿 官方掛牌與賽道規格</div>
        <div class="env-val">${goingBadge}${awtBadge}</div>
        <div class="env-sub">${esc(trackSub)}</div>
      </div>
    </div>
    ${noteParts.length ? `<div class="track-note-bar ${noteCls}"><b>🧭 賽道策略提示：</b>${esc(noteParts.join("；"))}</div>` : ""}
  `;
}

async function refreshLiveWeatherClient() {
  if (!RACING_DATA?.weather_track) return;
  const btn = document.getElementById("btn-refresh-weather");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 讀取天文台...";
  }
  const wt = RACING_DATA.weather_track;
  const vc = (wt.venue_code || RACING_DATA?.meeting?.venue_code || "ST").toUpperCase();
  const meetingDate = wt.meeting_date || RACING_DATA?.meeting?.date || "";
  const isHV = vc === "HV";
  const lat = isHV ? 22.2735 : 22.3999;
  const lon = isHV ? 114.1822 : 114.2059;
  const tempStations = isHV ? ["跑馬地", "香港公園", "黃竹坑", "香港天文台"] : ["沙田", "大埔", "將軍澳", "香港天文台"];
  const rainDistricts = isHV ? ["灣仔", "中西區", "東區"] : ["沙田", "大埔", "黃大仙"];
  const sources = [];

  try {
    const [rhrRes, fndRes, warnRes, omRes] = await Promise.allSettled([
      fetch("https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=rhrread&lang=tc").then((r) => r.json()),
      fetch("https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=fnd&lang=tc").then((r) => r.json()),
      fetch("https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=warnsum&lang=tc").then((r) => r.json()),
      fetch(
        `https://api.open-meteo.com/v1/forecast?latitude=${lat}&longitude=${lon}&hourly=temperature_2m,relative_humidity_2m,precipitation_probability,precipitation,wind_speed_10m,wind_direction_10m&timezone=Asia%2FHong_Kong&forecast_days=7`
      ).then((r) => r.json()),
    ]);

    const w = wt.weather || (wt.weather = {});
    if (rhrRes.status === "fulfilled" && rhrRes.value) {
      const rhr = rhrRes.value;
      const tList = rhr.temperature?.data || [];
      const tMap = Object.fromEntries(tList.map((x) => [x.place, Number(x.value)]));
      for (const st of tempStations) {
        if (Number.isFinite(tMap[st])) {
          w.temp_c = tMap[st];
          w.temp_station = st;
          break;
        }
      }
      const rList = rhr.rainfall?.data || [];
      const rMap = Object.fromEntries(rList.map((x) => [x.place, Number(x.max)]));
      for (const dist of rainDistricts) {
        if (Number.isFinite(rMap[dist])) {
          w.rain_1h_mm = rMap[dist];
          w.rain_district = dist;
          break;
        }
      }
      const rhVal = rhr.humidity?.data?.[0]?.value;
      if (Number.isFinite(Number(rhVal))) w.humidity_pct = Number(rhVal);
      sources.push("天文台實測(即時)");
    }

    if (fndRes.status === "fulfilled" && fndRes.value?.weatherForecast?.length) {
      const ymd = String(meetingDate).replace(/\D/g, "").slice(0, 8);
      const fc = fndRes.value.weatherForecast.find((x) => x.forecastDate === ymd) || fndRes.value.weatherForecast[0];
      if (fc) {
        w.forecast_desc = fc.forecastWeather || w.forecast_desc;
        w.forecast_wind = fc.forecastWind || w.forecast_wind;
        w.psr = fc.PSR || w.psr;
        if (fc.forecastMintemp?.value != null) w.forecast_temp_min_c = Number(fc.forecastMintemp.value);
        if (fc.forecastMaxtemp?.value != null) w.forecast_temp_max_c = Number(fc.forecastMaxtemp.value);
        sources.push("天文台預報");
      }
    }

    let refreshedWarnCls = null;
    if (warnRes.status === "fulfilled" && warnRes.value && typeof warnRes.value === "object") {
      refreshedWarnCls = classifyHkoWarningsJS(warnRes.value);
      w.active_warnings = refreshedWarnCls.activeWarnings;
      w.wet_warnings = refreshedWarnCls.wetWarnings;
      w.wind_warnings = refreshedWarnCls.windWarnings;
      w.non_wet_warnings = refreshedWarnCls.nonWetWarnings;
      w.wet_track_risk = refreshedWarnCls.wetTrackRisk;
      w.strong_wind_advisory = refreshedWarnCls.strongWindAdvisory;
      w.strong_wind_note = refreshedWarnCls.strongWindNote;
      w.has_rain_or_storm_warning = refreshedWarnCls.wetTrackRisk;
    }

    if (omRes.status === "fulfilled" && omRes.value?.hourly?.time?.length) {
      const h = omRes.value.hourly;
      const startH = isHV ? 18 : 12;
      const endH = isHV ? 23 : 18;
      const probs = [], precs = [], wspds = [], wdirs = [], temps = [];
      for (let i = 0; i < h.time.length; i++) {
        const ts = String(h.time[i]);
        if (meetingDate && !ts.startsWith(meetingDate.slice(0, 10))) continue;
        const hr = Number(ts.slice(11, 13));
        if (hr >= startH && hr <= endH) {
          if (h.precipitation_probability?.[i] != null) probs.push(Number(h.precipitation_probability[i]));
          if (h.precipitation?.[i] != null) precs.push(Number(h.precipitation[i]));
          if (h.wind_speed_10m?.[i] != null) wspds.push(Number(h.wind_speed_10m[i]));
          if (h.wind_direction_10m?.[i] != null) wdirs.push(Number(h.wind_direction_10m[i]));
          if (h.temperature_2m?.[i] != null) temps.push(Number(h.temperature_2m[i]));
        }
      }
      if (probs.length) {
        w.rain_prob_pct = Math.max(...probs);
        w.rain_window_mm = +precs.reduce((a, b) => a + b, 0).toFixed(1);
        w.window_label = `${String(startH).padStart(2, "0")}:00–${String(endH).padStart(2, "0")}:00 HKT`;
        if (temps.length) {
          w.forecast_temp_min_c = +Math.min(...temps).toFixed(1);
          w.forecast_temp_max_c = +Math.max(...temps).toFixed(1);
        }
        if (wspds.length) {
          w.wind_speed_kmh = +(wspds.reduce((a, b) => a + b, 0) / wspds.length).toFixed(1);
          const midDir = wdirs[Math.floor(wdirs.length / 2)];
          w.wind_dir_deg = midDir;
          w.wind_dir_zh = _degreesToCompassZH(midDir);
        }
        sources.push("Open-Meteo");
      }
    }

    if (refreshedWarnCls || sources.length) {
      const wetRiskNow = Boolean(w.wet_track_risk ?? w.has_rain_or_storm_warning);
      const windAdvNow = Boolean(w.strong_wind_advisory);
      const windNoteNow = w.strong_wind_note || (windAdvNow ? STRONG_WIND_ADVISORY_LABEL : "");
      const isDryLabel = (lbl) => !/黏|軟|爛|濕|慢地|封地/.test(String(lbl || ""));
      const rainWin = Number(w.rain_window_mm || 0);
      const rain24 = Number(w.rain_24h_mm || 0);
      const rainProb = Number(w.rain_prob_pct || 0);
      const computedWetLvl = (lbl) => {
        if (wetRiskNow || rainWin >= 8 || rain24 >= 20) return 2;
        if (!isDryLabel(lbl)) return /好至黏|濕快/.test(String(lbl || "")) ? 1 : 2;
        if (rainProb >= 55 || rainWin >= 2 || rain24 >= 8) return 1;
        return 0;
      };
      if (wt.track) {
        wt.track.wind_advisory = windNoteNow;
        const tLvl = computedWetLvl(wt.track.turf_going);
        wt.track.turf_wetness_level = tLvl;
        wt.track.turf_tone = tLvl >= 2 ? "rose" : (tLvl === 1 ? "amber" : (/快地/.test(String(wt.track.turf_going || "")) ? "sky" : "emerald"));
        if (!wetRiskNow && tLvl < 2) {
          wt.track.rain_alert = tLvl === 1 ? `賽時有雨風險（降雨率 ${Math.round(rainProb)}%），留意臨場掛牌變化` : "";
        }
      }
      for (const r of RACING_DATA?.races || []) {
        if (r.track_profile) {
          r.track_profile.wet_track_risk = wetRiskNow;
          r.track_profile.has_rain_or_storm_warning = wetRiskNow;
          r.track_profile.strong_wind_advisory = windAdvNow;
          r.track_profile.strong_wind_note = windNoteNow;
          const rLvl = computedWetLvl(r.track_profile.going_label || r.going);
          r.track_profile.wetness_level = rLvl;
          r.track_profile.going_tone = rLvl >= 2 ? "rose" : (rLvl === 1 ? "amber" : (/快地/.test(String(r.track_profile.going_label || "")) ? "sky" : "emerald"));
        }
      }
    }

    if (sources.length) {
      wt.sources = sources;
      renderWeatherTrackCard();
      recomputeBestBetsWithLiveOddsJS();
      renderRaceDetail(CURRENT_RACE_NO);
      showToast(`✅ 已即時更新${wt.venue || ""}馬場天文台與賽時天氣！`);
    } else {
      showToast("⚠️ 無法連線天文台／天氣 API，保留原快照數據");
    }
  } catch (e) {
    showToast(`天氣更新失敗：${e.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🌦️ 即時刷新天氣";
    }
  }
}

function selectRace(rno) {
  CURRENT_RACE_NO = rno;
  switchRaceTab("card");
  document.querySelectorAll(".race-pill").forEach((el) => {
    el.classList.toggle("active", el.textContent.trim().startsWith(`R${rno} `));
  });
  renderRaceDetail(rno);
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function updateLiveOdd(raceNo, horseNo, val) {
  if (!LIVE_ODDS_BY_RACE[raceNo]) LIVE_ODDS_BY_RACE[raceNo] = {};
  const n = Number(val);
  if (Number.isFinite(n) && n > 1.0) {
    LIVE_ODDS_BY_RACE[raceNo][horseNo] = n;
  } else {
    delete LIVE_ODDS_BY_RACE[raceNo][horseNo];
  }
  persistOdds();
}

function recalcRaceLiveOdds(raceNo) {
  persistOdds();
  renderRaceDetail(raceNo);
  showToast(`✅ 已以 35/65 市場融合更新第 ${raceNo} 場臨場獨贏 EV% 與全彩池組合！`);
}

function clearRaceLiveOdds(raceNo) {
  LIVE_ODDS_BY_RACE[raceNo] = {};
  persistOdds();
  renderRaceDetail(raceNo);
  showToast(`已清除第 ${raceNo} 場自訂賠率`);
}

function computeBlendedMarketForRace(race) {
  const oddsMap = LIVE_ODDS_BY_RACE[race.race_no] || {};
  const runners = filterScratchedRunners(race.runners || []);
  if (!runners.length) return {};

  // Re-normalize active runners' model win probs before market blending
  const rawWpSum = runners.reduce((acc, r) => acc + Math.max(0, Number(r.win_prob) || 0), 0);
  const normWp = {};
  for (const r of runners) {
    normWp[r.horse_no] = rawWpSum > 0 ? Math.max(0, Number(r.win_prob) || 0) / rawWpSum : 1 / runners.length;
  }

  // Compute overround across ACTIVE runners only
  const entered = runners.filter((r) => Number(oddsMap[r.horse_no]) > 1.0);
  let overround = 1.21;
  if (entered.length >= Math.max(6, Math.floor(runners.length * 0.75))) {
    const invSum = entered.reduce((acc, r) => acc + 1.0 / Number(oddsMap[r.horse_no]), 0);
    if (invSum > 1.0) overround = invSum;
  }

  const out = {};
  for (const r of runners) {
    const odd = Number(oddsMap[r.horse_no]);
    if (!Number.isFinite(odd) || odd <= 1.0) continue;
    const mktProb = Math.min(0.85, (1.0 / odd) / overround);
    // 35% Re-normalized Active Model Win% + 65% De-vigged Market Win%
    const blendedP = MODEL_BLEND_WEIGHT * normWp[r.horse_no] + (1.0 - MODEL_BLEND_WEIGHT) * mktProb;
    const ev = blendedP * odd - 1.0;
    const kellyPct = ev > 0 ? Math.min(0.04, (ev / Math.max(0.05, odd - 1.0)) * 0.25) * 100.0 : 0;
    out[r.horse_no] = {
      odd,
      mktProb,
      blendedP,
      fairOdds: 1.0 / Math.max(blendedP, 0.005),
      ev,
      kellyPct,
    };
  }
  return out;
}

function selectExoticPool(poolCode) {
  CURRENT_EXOTIC_POOL = poolCode;
  renderRaceDetail(CURRENT_RACE_NO);
}

/* ---------------- Discounted Harville Exotic Pools Engine (Q / PQ / TCE / F4 / QTT) ---------------- */
function getEffectiveWinProbs(race, liveMap) {
  const runners = filterScratchedRunners(race.runners || []);
  const raw = runners.map((r) => {
    const lv = liveMap[r.horse_no];
    return {
      horse_no: r.horse_no,
      horse_name: r.horse_name,
      p: lv ? lv.blendedP : (Number(r.win_prob) || 0),
      isBlended: Boolean(lv),
    };
  });
  const tot = raw.reduce((a, b) => a + b.p, 0) || 1.0;
  return raw
    .map((x) => {
      const p = Math.max(1e-6, x.p / tot);
      return {
        ...x,
        p,
        w2: Math.pow(p, GAMMA_2),
        w3: Math.pow(p, GAMMA_3),
        w4: Math.pow(p, GAMMA_4),
      };
    })
    .sort((a, b) => b.p - a.p);
}

function permsOf(arr) {
  if (arr.length <= 1) return [arr];
  const out = [];
  for (let i = 0; i < arr.length; i++) {
    const rest = arr.slice(0, i).concat(arr.slice(i + 1));
    for (const p of permsOf(rest)) out.push([arr[i], ...p]);
  }
  return out;
}

function computeExoticPools(race, liveMap) {
  const eff = getEffectiveWinProbs(race, liveMap);
  const n = eff.length;
  const anyBlended = eff.some((x) => x.isBlended);
  const sumW2 = eff.reduce((a, b) => a + b.w2, 0);
  const sumW3 = eff.reduce((a, b) => a + b.w3, 0);
  const sumW4 = eff.reduce((a, b) => a + b.w4, 0);

  const dhOrd2 = (a, b) => a.p * (b.w2 / Math.max(1e-9, sumW2 - a.w2));
  const dhOrd3 = (a, b, c) =>
    a.p *
    (b.w2 / Math.max(1e-9, sumW2 - a.w2)) *
    (c.w3 / Math.max(1e-9, sumW3 - a.w3 - b.w3));
  const dhOrd4 = (a, b, c, d) =>
    a.p *
    (b.w2 / Math.max(1e-9, sumW2 - a.w2)) *
    (c.w3 / Math.max(1e-9, sumW3 - a.w3 - b.w3)) *
    (d.w4 / Math.max(1e-9, sumW4 - a.w4 - b.w4 - c.w4));

  const top6 = eff.slice(0, Math.min(6, n));
  const top5 = eff.slice(0, Math.min(5, n));

  // 1. Quinella (連贏 Q): exact Top 2 any order
  const qList = [];
  for (let i = 0; i < top6.length; i++) {
    for (let j = i + 1; j < top6.length; j++) {
      const a = top6[i], b = top6[j];
      const prob = dhOrd2(a, b) + dhOrd2(b, a);
      qList.push({
        label: `#${a.horse_no} ${a.horse_name} ＋ #${b.horse_no} ${b.horse_name}`,
        nos: [a.horse_no, b.horse_no],
        prob,
      });
    }
  }
  qList.sort((a, b) => b.prob - a.prob);

  // 2. Quinella Place (位置 Q PQ): both in Top 3 (if n >= 8) else Top 2
  const pqList = [];
  for (let i = 0; i < top6.length; i++) {
    for (let j = i + 1; j < top6.length; j++) {
      const a = top6[i], b = top6[j];
      let prob = 0;
      if (n < 8) {
        prob = dhOrd2(a, b) + dhOrd2(b, a);
      } else {
        for (let k = 0; k < n; k++) {
          const c = eff[k];
          if (c.horse_no === a.horse_no || c.horse_no === b.horse_no) continue;
          prob +=
            dhOrd3(a, b, c) +
            dhOrd3(b, a, c) +
            dhOrd3(a, c, b) +
            dhOrd3(b, c, a) +
            dhOrd3(c, a, b) +
            dhOrd3(c, b, a);
        }
      }
      pqList.push({
        label: `#${a.horse_no} ${a.horse_name} ＋ #${b.horse_no} ${b.horse_name}`,
        nos: [a.horse_no, b.horse_no],
        prob: Math.min(0.95, prob),
      });
    }
  }
  pqList.sort((a, b) => b.prob - a.prob);

  // 3. Tierce (三重彩 TCE): exact order 1st -> 2nd -> 3rd
  const tceList = [];
  for (let i = 0; i < top5.length; i++) {
    for (let j = 0; j < top5.length; j++) {
      if (j === i) continue;
      for (let k = 0; k < top5.length; k++) {
        if (k === i || k === j) continue;
        const a = top5[i], b = top5[j], c = top5[k];
        tceList.push({
          label: `#${a.horse_no} ${a.horse_name} → #${b.horse_no} ${b.horse_name} → #${c.horse_no} ${c.horse_name}`,
          prob: dhOrd3(a, b, c),
        });
      }
    }
  }
  tceList.sort((a, b) => b.prob - a.prob);

  // 4. First 4 (四連環 F4): exact Top 4 any order
  const f4List = [];
  const f4Cands = eff.slice(0, Math.min(6, n));
  for (let i = 0; i < f4Cands.length; i++) {
    for (let j = i + 1; j < f4Cands.length; j++) {
      for (let k = j + 1; k < f4Cands.length; k++) {
        for (let m = k + 1; m < f4Cands.length; m++) {
          const quad = [f4Cands[i], f4Cands[j], f4Cands[k], f4Cands[m]];
          let prob = 0;
          for (const perm of permsOf(quad)) {
            prob += dhOrd4(perm[0], perm[1], perm[2], perm[3]);
          }
          f4List.push({
            label: quad.map((x) => `#${x.horse_no} ${x.horse_name}`).join(" ＋ "),
            prob,
          });
        }
      }
    }
  }
  f4List.sort((a, b) => b.prob - a.prob);

  // 5. Quartet (四重彩 QTT): exact order 1st -> 2nd -> 3rd -> 4th
  const qttList = [];
  const qttCands = eff.slice(0, Math.min(5, n));
  for (let i = 0; i < qttCands.length; i++) {
    for (let j = 0; j < qttCands.length; j++) {
      if (j === i) continue;
      for (let k = 0; k < qttCands.length; k++) {
        if (k === i || k === j) continue;
        for (let m = 0; m < qttCands.length; m++) {
          if (m === i || m === j || m === k) continue;
          const a = qttCands[i], b = qttCands[j], c = qttCands[k], d = qttCands[m];
          qttList.push({
            label: `#${a.horse_no} ${a.horse_name} → #${b.horse_no} ${b.horse_name} → #${c.horse_no} ${c.horse_name} → #${d.horse_no} ${d.horse_name}`,
            prob: dhOrd4(a, b, c, d),
          });
        }
      }
    }
  }
  qttList.sort((a, b) => b.prob - a.prob);

  // Smart Ticket Suggestions (膽拖 / 複式) with exact combined hit probabilities
  const h = eff;
  const sumOrd3 = (list3) => list3.reduce((acc, [a, b, c]) => acc + dhOrd3(a, b, c), 0);
  const sumOrd4 = (list4) => list4.reduce((acc, [a, b, c, d]) => acc + dhOrd4(a, b, c, d), 0);

  const qBanker3 = n >= 4 ? [1, 2, 3].reduce((acc, idx) => acc + dhOrd2(h[0], h[idx]) + dhOrd2(h[idx], h[0]), 0) : 0;
  let qBox4 = 0;
  if (n >= 4) {
    for (let i = 0; i < 4; i++) for (let j = i + 1; j < 4; j++) qBox4 += dhOrd2(h[i], h[j]) + dhOrd2(h[j], h[i]);
  }
  let pqBanker3 = 0;
  if (n >= 4) {
    const legSet = new Set([h[1].horse_no, h[2].horse_no, h[3].horse_no]);
    if (n < 8) {
      pqBanker3 = qBanker3;
    } else {
      for (let i = 0; i < n; i++) {
        for (let j = 0; j < n; j++) {
          if (j === i) continue;
          for (let k = 0; k < n; k++) {
            if (k === i || k === j) continue;
            const trio = [eff[i].horse_no, eff[j].horse_no, eff[k].horse_no];
            if (trio.includes(h[0].horse_no) && trio.some((x) => legSet.has(x))) {
              pqBanker3 += dhOrd3(eff[i], eff[j], eff[k]);
            }
          }
        }
      }
    }
  }

  let tceBanker4 = 0, tceBox4 = 0;
  if (n >= 5) {
    const legs = [h[1], h[2], h[3], h[4]];
    const tList = [];
    for (let i = 0; i < 4; i++) for (let j = 0; j < 4; j++) if (i !== j) tList.push([h[0], legs[i], legs[j]]);
    tceBanker4 = sumOrd3(tList);
  }
  if (n >= 4) {
    tceBox4 = sumOrd3(permsOf([h[0], h[1], h[2], h[3]]).map((p) => p.slice(0, 3)));
  }

  let f4Banker4 = 0, f4Box5 = 0;
  if (n >= 5) {
    const legs = [h[1], h[2], h[3], h[4]];
    for (let omit = 0; omit < 4; omit++) {
      const quad = [h[0], ...legs.filter((_, idx) => idx !== omit)];
      f4Banker4 += sumOrd4(permsOf(quad));
    }
    const five = [h[0], h[1], h[2], h[3], h[4]];
    for (let omit = 0; omit < 5; omit++) {
      const quad = five.filter((_, idx) => idx !== omit);
      f4Box5 += sumOrd4(permsOf(quad));
    }
  }

  let qttBanker4 = 0, qttBox4 = 0;
  if (n >= 5) {
    const legs = [h[1], h[2], h[3], h[4]];
    const qList4 = [];
    for (let i = 0; i < 4; i++) for (let j = 0; j < 4; j++) if (j !== i) for (let k = 0; k < 4; k++) if (k !== i && k !== j) qList4.push([h[0], legs[i], legs[j], legs[k]]);
    qttBanker4 = sumOrd4(qList4);
  }
  if (n >= 4) {
    qttBox4 = sumOrd4(permsOf([h[0], h[1], h[2], h[3]]));
  }

  const fmtH = (arr) => arr.map((x) => `#${x.horse_no} ${x.horse_name}`).join("、");
  const tickets = {
    Q: n >= 4 ? [
      { title: "膽拖 3 腳（3 注 · $30）", picks: `#${h[0].horse_no} ${h[0].horse_name} 膽拖 ${fmtH(h.slice(1, 4))}`, prob: qBanker3 },
      { title: "4 匹複式（6 注 · $60）", picks: fmtH(h.slice(0, 4)), prob: qBox4 },
    ] : [],
    PQ: n >= 4 ? [
      { title: "位置Q 膽拖 3 腳（3 注 · $30）", picks: `#${h[0].horse_no} ${h[0].horse_name} 膽拖 ${fmtH(h.slice(1, 4))}`, prob: pqBanker3 },
      { title: "最穩雙膽配搭（1 注 · $10）", picks: pqList[0]?.label || "-", prob: pqList[0]?.prob || 0 },
    ] : [],
    TCE: n >= 5 ? [
      { title: "頭馬單膽拖 4 腳（12 注 · $120，彈性 $1/注 = $12）", picks: `第1名 #${h[0].horse_no} ${h[0].horse_name} → 2/3名 ${fmtH(h.slice(1, 5))}`, prob: tceBanker4 },
      { title: "4 匹複式三重彩（24 注 · $240，彈性 $1/注 = $24）", picks: fmtH(h.slice(0, 4)), prob: tceBox4 },
    ] : [],
    F4: n >= 5 ? [
      { title: "四連環 1 膽拖 4 腳（4 注 · $40）", picks: `#${h[0].horse_no} ${h[0].horse_name} 膽拖 ${fmtH(h.slice(1, 5))}`, prob: f4Banker4 },
      { title: "5 匹複式四連環（5 注 · $50）", picks: fmtH(h.slice(0, 5)), prob: f4Box5 },
    ] : [],
    QTT: n >= 5 ? [
      { title: "頭馬單膽拖 4 腳（24 注 · 彈性 $1/注 = $24）", picks: `第1名 #${h[0].horse_no} ${h[0].horse_name} → 2/3/4名 ${fmtH(h.slice(1, 5))}`, prob: qttBanker4 },
      { title: "4 匹複式四重彩（24 注 · 彈性 $1/注 = $24）", picks: fmtH(h.slice(0, 4)), prob: qttBox4 },
    ] : [],
  };

  return {
    anyBlended,
    pools: { Q: qList.slice(0, 5), PQ: pqList.slice(0, 5), TCE: tceList.slice(0, 5), F4: f4List.slice(0, 5), QTT: qttList.slice(0, 5) },
    tickets,
  };
}

function renderExoticSection(race, liveMap) {
  const ex = computeExoticPools(race, liveMap);
  const meta = {
    PQ: { name: "位置 Q (PQ)", desc: "兩匹馬同時跑入前 3 名（不分次序）" },
    Q: { name: "連贏 (Q)", desc: "兩匹馬包辦冠亞軍（不分次序）" },
    TCE: { name: "三重彩 (TCE)", desc: "順序命中冠、亞、季軍" },
    F4: { name: "四連環 (F4)", desc: "四匹馬包辦前 4 名（不分次序）" },
    QTT: { name: "四重彩 (QTT)", desc: "順序命中前 4 名（馬會支援彈性 $1/注）" },
  };
  const cur = meta[CURRENT_EXOTIC_POOL] || meta.PQ;
  const rows = ex.pools[CURRENT_EXOTIC_POOL] || [];
  const tks = ex.tickets[CURRENT_EXOTIC_POOL] || [];

  const tabBtns = Object.entries(meta)
    .map(
      ([k, v]) => `<button type="button" class="exotic-btn ${k === CURRENT_EXOTIC_POOL ? "active" : ""}" onclick="selectExoticPool('${k}')">${v.name}</button>`
    )
    .join("");

  const tkHtml = tks
    .map(
      (t) => `<div class="ticket-box">
        <div style="font-weight:700; color:var(--gold); margin-bottom:4px;">🎟️ ${esc(t.title)}</div>
        <div style="margin-bottom:4px;">${esc(t.picks)}</div>
        <div class="text-pos">組合總命中率：<b>${pct(t.prob, 1)}</b>（公平回報約 ${(1 / Math.max(t.prob, 0.001)).toFixed(1)} 倍）</div>
      </div>`
    )
    .join("");

  const trs = rows
    .map(
      (r, idx) => `<tr>
        <td class="text-muted">${idx + 1}</td>
        <td><b>${esc(r.label)}</b></td>
        <td class="text-pos"><b>${pct(r.prob, 2)}</b></td>
        <td class="text-gold"><b>$${Math.round(10 / Math.max(r.prob, 0.0001)).toLocaleString()}</b> <span class="text-muted" style="font-size:11px;">(${(1 / Math.max(r.prob, 0.0001)).toFixed(1)}x)</span></td>
      </tr>`
    )
    .join("");

  return `
    <div class="card">
      <div class="card-title" style="flex-wrap:wrap;">
        <span>🎯 進階彩池組合引擎（連贏 / 位置Q / 三重彩 / 四連環 / 四重彩）</span>
        <span class="tag ${ex.anyBlended ? "tag-emerald" : "tag-slate"}">${ex.anyBlended ? "已連動臨場 35/65 融合賠率" : "Discounted Harville 模型推算（入臨場獨贏自動重算）"}</span>
      </div>
      <div class="exotic-tabs">${tabBtns}</div>
      <div class="text-muted" style="font-size:12px; margin-bottom:10px;">
        <b>${cur.name}</b>：${cur.desc}
      </div>
      ${tkHtml ? `<div class="ticket-grid">${tkHtml}</div>` : ""}
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>#</th><th>Top 5 精選單式組合</th><th>Discounted Harville 命中率</th><th>理論公平派彩（每 $10）</th></tr>
          </thead>
          <tbody>${trs || `<tr><td colspan="4" class="empty-state">參賽馬匹數不足</td></tr>`}</tbody>
        </table>
      </div>
    </div>`;
}

const MIN_REVIEW_TIER_SAMPLE = 5;
const MIN_REVIEW_EV_SAMPLE = 5;
const MIN_COMBO_HISTORICAL_LOSSES = 2;
const HOT_LOSS_ORDER = ["PRICE_TRAP", "PACE_LOCK", "WEIGHT_TAX", "CHAOS_FIELD"];
const PRIORITY_LOSS_COMBOS = new Set(["PRICE_TRAP+WEIGHT_TAX", "PRICE_TRAP+CHAOS_FIELD"]);

function _getReviewDataJS() {
  return POST_RACE_REVIEW || RACING_DATA?.post_race_review || null;
}

function _canonicalLossPairJS(a, b) {
  const arr = [String(a), String(b)].sort((x, y) => {
    const ix = HOT_LOSS_ORDER.indexOf(x);
    const iy = HOT_LOSS_ORDER.indexOf(y);
    return (ix === -1 ? 99 : ix) - (iy === -1 ? 99 : iy) || x.localeCompare(y);
  });
  return `${arr[0]}+${arr[1]}`;
}

function classifyReviewTierJS(race, bk, liveMap = {}) {
  if (!bk) return "C";
  if (bk.is_overbet_no_edge || bk.gate_status === "OVERBET_NO_EDGE") return "C";
  if (Number(bk.downgrade_count || 0) >= 2) return "C";
  if (bk.is_safe_anchor) {
    const effWp = Number(bk.blended_win_prob ?? bk.win_prob ?? 0);
    const bMargin = Number(bk.blended_margin ?? 0);
    const scoreMargin = Number(bk.margin_over_2nd ?? 0);
    return (effWp >= 0.25 || bMargin >= 0.08 || scoreMargin >= 5.0) ? "S" : "A";
  }
  const hasLiveEvPick = Object.values(liveMap || {}).some(
    (v) => Number(v?.ev) >= 0.05 && Number(v?.odd) >= 1.8 && Number(v?.odd) <= 25.0
  );
  const hasRunnerEvPick = (race?.runners || []).some(
    (r) => !isRunnerScratchedJS(r) && Number(r.live_ev) >= 0.05 && Number(r.live_win_odds) >= 1.8 && Number(r.live_win_odds) <= 25.0
  );
  const flagsLen = (bk.anchor_risk_flags || []).length;
  if (hasLiveEvPick || hasRunnerEvPick || (race?.competitiveness === "重心分明" && flagsLen <= 1)) {
    return "B";
  }
  return "C";
}

function getTierReviewStatsJS(tier) {
  const t = ["S", "A", "B", "C"].includes(tier) ? tier : "C";
  const rev = _getReviewDataJS();
  const row = (rev?.tier_breakdown || []).find((x) => x.tier === t) || RACING_DATA?.review_insights?.tiers?.[t] || {};
  const races = Number(row.races || 0);
  const sufficient = races >= MIN_REVIEW_TIER_SAMPLE;
  const winRate = Number(row.banker_win_rate || 0);
  const placeRate = Number(row.banker_place_rate || 0);
  const qpRate = Number(row.qp_rate || 0);
  const bkRoi = Number(row.banker_flat_roi_pct || 0);
  if (sufficient) {
    const roiStr = `${bkRoi >= 0 ? "+" : ""}${bkRoi.toFixed(0)}%`;
    const tone = bkRoi >= 0 ? "tag-emerald" : "tag-slate";
    return {
      tier: t,
      races,
      sufficient: true,
      winRate,
      placeRate,
      qpRate,
      bkRoi,
      compactText: `歷史(${races}場) 獨贏${(winRate * 100).toFixed(0)}%・位${(placeRate * 100).toFixed(0)}%・ROI ${roiStr}`,
      badgeHtml: `<span class="tag ${tone}" title="累計賽後檢討表現（post_race_review.json）">📊 ${esc(t)}級歷史(${races}場) 獨贏${(winRate * 100).toFixed(0)}%・位${(placeRate * 100).toFixed(0)}%・ROI ${esc(roiStr)}</span>`,
    };
  }
  return {
    tier: t,
    races,
    sufficient: false,
    winRate,
    placeRate,
    qpRate,
    bkRoi,
    compactText: `樣本累積中(${races}/${MIN_REVIEW_TIER_SAMPLE}場)`,
    badgeHtml: `<span class="tag tag-slate" title="此評級累計結算未滿 ${MIN_REVIEW_TIER_SAMPLE} 場，標示為樣本累積中">📊 ${esc(t)}級歷史：樣本累積中 (${races}/${MIN_REVIEW_TIER_SAMPLE}場)</span>`,
  };
}

function getEvBucketKeyJS(ev) {
  const v = Number(ev);
  if (!Number.isFinite(v) || v < 0) return "neg";
  if (v < 0.05) return "low";
  if (v < 0.12) return "mid";
  if (v < 0.25) return "high";
  return "ultra";
}

function getEvReviewStatsJS(ev) {
  const key = getEvBucketKeyJS(ev);
  const rev = _getReviewDataJS();
  const row = (rev?.ev_breakdown || []).find((x) => x.key === key) || RACING_DATA?.review_insights?.ev_buckets?.[key] || {};
  const count = Number(row.count || 0);
  const sufficient = count >= MIN_REVIEW_EV_SAMPLE;
  const winPct = Number(row.actual_win_pct || 0);
  const placePct = Number(row.actual_place_pct || 0);
  const flatRoi = Number(row.flat_roi_pct || 0);
  if (sufficient) {
    const roiStr = `${flatRoi >= 0 ? "+" : ""}${flatRoi.toFixed(0)}%`;
    return {
      key,
      count,
      sufficient: true,
      winPct,
      placePct,
      flatRoi,
      shortText: `歷史(${count}注) 勝${winPct.toFixed(0)}%・位${placePct.toFixed(0)}%・ROI ${roiStr}`,
    };
  }
  return {
    key,
    count,
    sufficient: false,
    winPct,
    placePct,
    flatRoi,
    shortText: `樣本累積中(${count}/${MIN_REVIEW_EV_SAMPLE}注)`,
  };
}

function buildReviewLossStatsJS() {
  const rev = _getReviewDataJS();
  const causes = {};
  for (const x of rev?.hot_banker_loss_breakdown || []) {
    if (x?.code) causes[x.code] = x;
  }
  const combos = {};
  const preCombos = RACING_DATA?.review_insights?.loss_combos;
  if (preCombos && typeof preCombos === "object") {
    for (const [k, v] of Object.entries(preCombos)) {
      combos[k] = { ...v };
    }
  } else {
    for (const day of rev?.daily_reviews || []) {
      for (const r of day?.races || []) {
        const hl = r?.hot_banker_loss;
        const list = Array.from(new Set((hl?.causes || []).filter((c) => HOT_LOSS_ORDER.includes(c))));
        if (list.length < 2) continue;
        for (let i = 0; i < list.length; i++) {
          for (let j = i + 1; j < list.length; j++) {
            const pk = _canonicalLossPairJS(list[i], list[j]);
            if (!combos[pk]) combos[pk] = { pair_key: pk, win_losses: 0, place_losses: 0 };
            combos[pk].win_losses += 1;
            if (hl?.missed_place) combos[pk].place_losses += 1;
          }
        }
      }
    }
  }
  return { causes, combos };
}

function deriveBankerRiskCodesJS(race, bk, liveMap = {}) {
  if (!bk) return [];
  const codes = new Set();
  const dgCodes = new Set(bk.downgrade_codes || []);
  const flagsText = [
    ...(bk.anchor_risk_flags || []),
    ...(bk.downgrade_conditions || []).map((c) => c?.label || ""),
  ].join(" ");
  const runner = (race?.runners || []).find((r) => Number(r.horse_no) === Number(bk.horse_no)) || {};
  const lv = liveMap?.[bk.horse_no] || null;
  const effOdd = Number(lv?.odd ?? bk.live_win_odds ?? runner.live_win_odds ?? 0) || null;
  const effEv = lv?.ev ?? bk.live_ev ?? runner.live_ev ?? null;
  const rawWp = Number(bk.win_prob ?? runner.win_prob ?? 0);
  const modelFair = Number(bk.model_fair_win_odds) || (rawWp > 0 ? +(1 / Math.max(rawWp, 0.005)).toFixed(2) : null);

  if (
    bk.is_overbet_no_edge ||
    bk.gate_status === "OVERBET_NO_EDGE" ||
    (effOdd !== null && effOdd < 1.8) ||
    (effOdd !== null && modelFair !== null && effOdd < modelFair * 0.78) ||
    (effOdd !== null && effOdd <= 4.5 && effEv !== null && Number(effEv) <= -0.10)
  ) {
    codes.add("PRICE_TRAP");
  }
  if (
    dgCodes.has("PACE_LOCK") ||
    dgCodes.has("SCRATCHING_PACE_SHIFT") ||
    dgCodes.has("SLOW_PACE_DISADVANTAGE") ||
    dgCodes.has("SCRATCHED_PACE_IMPACT") ||
    flagsText.includes("步速")
  ) {
    codes.add("PACE_LOCK");
  }
  const effW = Number(runner.effective_weight ?? runner.weight ?? 0);
  if (
    dgCodes.has("WEIGHT_TAX") ||
    dgCodes.has("WEIGHT_OR_CLASS_RISE") ||
    Boolean(runner.post_win_heavy_weight) ||
    (Number.isFinite(effW) && effW >= 131) ||
    /(重磅|加磅|加分|升班|負重)/.test(flagsText)
  ) {
    codes.add("WEIGHT_TAX");
  }
  const debutants = Number(race?.debutants_count ?? 0);
  const startsCnt = bk.starts_count ?? runner.starts_count;
  const liveEnt = Number(race?.live_entropy ?? 0);
  if (
    dgCodes.has("CHAOS_FIELD") ||
    dgCodes.has("MULTI_DEBUTANTS") ||
    debutants >= 3 ||
    (startsCnt != null && Number(startsCnt) < 3) ||
    liveEnt >= 0.945 ||
    /(新馬|混戰|少賽經驗)/.test(flagsText)
  ) {
    codes.add("CHAOS_FIELD");
  }
  return HOT_LOSS_ORDER.filter((c) => codes.has(c));
}

function evaluateSoftRiskAdvisoryJS(race, bk, liveMap = {}) {
  const activeCodes = deriveBankerRiskCodesJS(race, bk, liveMap);
  const { causes, combos } = buildReviewLossStatsJS();
  const matched = [];
  if (activeCodes.length >= 2) {
    for (let i = 0; i < activeCodes.length; i++) {
      for (let j = i + 1; j < activeCodes.length; j++) {
        const pk = _canonicalLossPairJS(activeCodes[i], activeCodes[j]);
        const isPriority = PRIORITY_LOSS_COMBOS.has(pk);
        const hist = combos[pk] || {};
        const winLosses = Number(hist.win_losses || 0);
        const placeLosses = Number(hist.place_losses || 0);
        if (isPriority || winLosses >= MIN_COMBO_HISTORICAL_LOSSES) {
          matched.push({ pair_key: pk, isPriority, winLosses, placeLosses });
        }
      }
    }
  }
  if (!matched.length) {
    return { triggered: false, activeCodes, matched: [], badgeText: "", detailText: "" };
  }
  matched.sort((a, b) => b.winLosses - a.winLosses || (b.isPriority ? 1 : 0) - (a.isPriority ? 1 : 0));
  const top = matched[0];
  const comboStr = activeCodes.join(" + ");
  const evParts = [];
  if (top.winLosses > 0) {
    evParts.push(`歷史同組合倒灶 ${top.winLosses} 場（失位 ${top.placeLosses} 場）`);
  }
  const cBits = activeCodes
    .map((c) => causes[c])
    .filter((x) => Number(x?.win_losses || 0) > 0)
    .map((x) => `${x.code} ${x.win_losses}場(${Number(x.share_pct || 0).toFixed(0)}%)`);
  if (cBits.length) evParts.push(`累計敗因：${cBits.join(" / ")}`);

  const recommendation = "避開重注獨贏，改輕注位置Q或觀望";
  return {
    triggered: true,
    severity: activeCodes.includes("PRICE_TRAP") ? "high" : "medium",
    activeCodes,
    matched,
    badgeText: `⚠️ 軟性風控：${comboStr}｜避開重注獨贏`,
    detailText: evParts.length
      ? `${evParts.join("；")}｜軟性風控：${recommendation}`
      : `歷史樣本累積中｜高風險疊加（${comboStr}），軟性風控：${recommendation}`,
  };
}

function renderRaceDetail(raceNo) {
  const race = RACING_DATA.races.find((r) => r.race_no === raceNo) || RACING_DATA.races[0];
  if (!race) return;

  document.getElementById("kpi-race-pace").textContent = race.pace?.type || "-";
  document.getElementById("kpi-race-pace-sub").textContent = race.pace?.hint || "-";

  const rec = race.recommendations || {};
  const bk = rec.banker;
  const dk = rec.dark_horse;
  const qs = rec.quinella_top || [];
  const qps = rec.qp_top || [];
  const liveMap = computeBlendedMarketForRace(race);
  const oddsInputMap = LIVE_ODDS_BY_RACE[race.race_no] || {};

  // Highlight any positive EV live value horses
  const liveValueHorses = Object.entries(liveMap)
    .filter(([, v]) => v.ev > 0.03)
    .sort((a, b) => b[1].ev - a[1].ev);

  const liveBanner = liveValueHorses.length
    ? `<div class="value-banner" style="margin-bottom:14px;">
         <div>
           <b class="text-pos">💎 臨場 35/65 融合值博馬：</b>
           ${liveValueHorses
             .slice(0, 3)
             .map(([hno, v]) => {
               const rr = race.runners.find((x) => x.horse_no === Number(hno));
               const evHist = getEvReviewStatsJS(v.ev);
               return `<b>#${hno} ${esc(rr?.horse_name)}</b> @${v.odd.toFixed(1)} (EV ${signedPct(v.ev, 1)} | 凱利 ${v.kellyPct.toFixed(1)}% · <span class="text-muted">${esc(evHist.shortText)}</span>)`;
             })
             .join(" ／ ")}
         </div>
       </div>`
    : "";

  const paceCols = ["領放", "跟前", "居中", "後上"]
    .map((label) => {
      const list = race.pace?.buckets?.[label] || [];
      return `
        <div class="pace-col">
          <div class="pace-col-title">${label}（${list.length}）</div>
          ${
            list.length
              ? list
                  .map(
                    (h) => `<div class="pace-horse"><span><b>#${h.horse_no}</b> ${esc(h.horse_name)}</span><span class="text-muted">${h.draw}檔</span></div>`
                  )
                  .join("")
              : `<div class="text-muted" style="font-size:11px;">無明顯紀錄</div>`
          }
        </div>`;
    })
    .join("");

  const runnerRows = (race.runners || [])
    .map((r) => {
      const isScr = isRunnerScratchedJS(r);
      if (isScr) {
        return `
        <tr style="opacity:0.46; background:rgba(244,63,94,0.06);">
          <td><span class="tag tag-rose">SCR</span></td>
          <td><s><b>${r.horse_no}</b></s></td>
          <td>
            <s><b>${esc(r.horse_name)}</b></s>
            <div style="margin-top:3px;"><span class="tag tag-rose">已退出 (SCR)</span>${r.scratched_reason ? ` <span class="text-muted" style="font-size:10px;">${esc(r.scratched_reason)}</span>` : ""}</div>
          </td>
          <td class="text-muted">-</td>
          <td class="text-muted">${esc(r.jockey_raw || r.jockey || "-")}</td>
          <td class="text-muted">${esc(r.trainer || "-")}</td>
          <td class="text-muted">-</td>
          <td class="text-muted" style="font-size:12px;">${esc(r.last6_raw || "-")}</td>
          <td class="text-muted">-</td>
          <td class="text-muted">-</td>
          <td class="text-muted">0.0%</td>
          <td class="text-muted">0.0%</td>
          <td><input class="odds-mini" type="text" value="SCR" disabled style="opacity:0.6; text-align:center;" /></td>
          <td class="text-muted">-</td>
        </tr>`;
      }
      const rankCls = r.model_rank <= 3 ? `rank-${r.model_rank}` : "rank-other";
      const lv = liveMap[r.horse_no];
      const oddVal = oddsInputMap[r.horse_no] || "";
      const drawTone = r.factors?.draw >= 65 ? "text-pos" : (r.factors?.draw <= 38 ? "text-neg" : "");
      const tagsHtml = (r.tags || [])
        .map((t) => `<span class="tag tag-${esc(t.tone)}">${esc(t.text)}</span>`)
        .join(" ");

      const effW = r.effective_weight ?? r.weight;
      const weightCell =
        r.claim && r.claim > 0
          ? `<b>${effW}</b><div class="text-muted" style="font-size:10px;">原${r.weight}</div>`
          : `${r.weight}`;

      const evHistCell = lv && lv.ev > 0.03 ? getEvReviewStatsJS(lv.ev) : null;
      const evCell = lv
        ? `<span class="${lv.ev > 0 ? "text-pos" : "text-neg"}">${signedPct(lv.ev, 1)}</span>
           <div class="text-muted" style="font-size:10px;">融合 ${pct(lv.blendedP)}</div>
           ${evHistCell ? `<div class="text-muted" style="font-size:9.5px;">${esc(evHistCell.shortText)}</div>` : ""}`
        : `<span class="text-muted">-</span>`;

      const plaNote = r.live_place_odds
        ? `<div class="text-muted" style="font-size:10px;">位置 @${r.live_place_odds.toFixed(1)}</div>`
        : "";
      return `
        <tr ${lv && lv.ev > 0.03 ? 'style="background:rgba(16,185,129,0.09);"' : ""}>
          <td><span class="rank-badge ${rankCls}">${r.model_rank ?? "-"}</span></td>
          <td><b>${r.horse_no}</b></td>
          <td>
            <b>${esc(r.horse_name)}</b>
            <div style="margin-top:3px;">${tagsHtml}</div>
          </td>
          <td class="${drawTone}"><b>${r.draw ?? "-"}</b></td>
          <td>${esc(r.jockey_raw || r.jockey)}</td>
          <td>${esc(r.trainer)}</td>
          <td>${weightCell}</td>
          <td class="text-muted" style="font-size:12px;">${esc(r.last6_raw || "-")}</td>
          <td><span class="tag tag-slate">${esc(r.style || "-")}</span></td>
          <td class="text-gold"><b>${r.score != null ? Number(r.score).toFixed(1) : "-"}</b></td>
          <td class="text-pos"><b>${pct(r.win_prob)}</b><div class="text-muted" style="font-size:10px;">公平 ${r.fair_win_odds ?? "-"}</div></td>
          <td style="color:#38bdf8;"><b>${pct(r.place_prob)}</b><div class="text-muted" style="font-size:10px;">公平 ${r.fair_place_odds ?? "-"}</div></td>
          <td>
            <input class="odds-mini" type="number" step="0.1" min="1.1" placeholder="獨贏"
              value="${oddVal}"
              onchange="updateLiveOdd(${race.race_no}, ${r.horse_no}, this.value)" />
            ${plaNote}
          </td>
          <td>${evCell}</td>
        </tr>`;
    })
    .join("");

  const scrNos = race.scratched_nos || [];
  const scrBadgeHtml = scrNos.length
    ? `<span class="tag tag-rose" style="margin-left:4px;">🚫 退出 #${scrNos.join(",#")}</span>`
    : "";
  const reviewBannerHtml =
    rec.needs_review || race.needs_review
      ? `<div class="track-note-bar alert" style="margin-top:0; margin-bottom:12px;">
           <b>⚠️ 膽馬退出・需重新審視：</b>${esc(rec.review_alert || "原推薦重心膽已退出，已停用舊飛並以活躍馬匹重新歸一化機率與彩池，請重新確認投注策略。")}
         </div>`
      : "";
  const legsRepBannerHtml = rec.legs_replacement_note
    ? `<div class="track-note-bar wet" style="margin-top:0; margin-bottom:12px;">
         <b>🔄 拖腳已自動更新：</b>${esc(rec.legs_replacement_note)}
       </div>`
    : "";

  const tp = race.track_profile || {};
  const raceWetRisk = Boolean(tp.wet_track_risk ?? tp.has_rain_or_storm_warning);
  const raceStrongWind = Boolean(tp.strong_wind_advisory);
  const goingBadgeHtml = tp.going_label
    ? `<span class="tag tag-${esc(tp.going_tone || "emerald")}" style="margin-left:4px;">${esc(tp.going_label)}</span>`
    : "";
  const windBadgeHtml =
    !raceWetRisk && raceStrongWind
      ? `<span class="tag tag-sky" style="margin-left:4px;">💨 ${esc(tp.strong_wind_note || STRONG_WIND_ADVISORY_LABEL)}</span>`
      : "";
  const dimsBadgeHtml = tp.width_m
    ? `<span class="league-badge" style="margin-left:4px;">闊 ${tp.width_m}m · 直路 ${tp.straight_m}m</span>`
    : "";
  const raceTrackBarCls =
    raceWetRisk || (tp.wetness_level || 0) >= 2
      ? "alert"
      : ((tp.wetness_level || 0) === 1 ? "wet" : "");
  const raceTrackNoteHtml = tp.bias_note
    ? `<div class="track-note-bar ${raceTrackBarCls}" style="margin-top:0; margin-bottom:14px;">
         <b>🌿 本場賽道與場地提示：</b>${esc(tp.bias_note)}
         ${tp.penetrometer != null ? ` ｜ <b>度地儀 ${Number(tp.penetrometer).toFixed(2)}</b>` : ""}
         ${tp.clegg_hammer != null ? ` ｜ <b>泥地硬度 ${Number(tp.clegg_hammer).toFixed(1)}</b>` : ""}
       </div>`
    : "";

  const reviewTier = classifyReviewTierJS(race, bk, liveMap);
  const tierStats = getTierReviewStatsJS(reviewTier);
  const softAdv = evaluateSoftRiskAdvisoryJS(race, bk, liveMap);
  const softAdvHtml = softAdv.triggered
    ? `<div class="track-note-bar alert" style="margin-top:7px; margin-bottom:0; padding:6px 9px; font-size:11.5px;">
         <b>${esc(softAdv.badgeText)}</b>
         <div style="margin-top:2px; opacity:0.92;">${esc(softAdv.detailText)}</div>
       </div>`
    : "";

  document.getElementById("race-detail-container").innerHTML = `
    <div class="card">
      <div class="card-title" style="flex-wrap:wrap;">
        <span>第 ${race.race_no} 場 － ${esc(race.race_name)}（${esc(race.post_time)} HKT）${compBadgeHtml(race.competitiveness)}</span>
        <div style="display:flex; align-items:center; flex-wrap:wrap; gap:4px;">
          <span class="league-badge">${esc(race.venue)} · ${esc(race.surface)} ${esc(race.track)}</span>
          <span class="league-badge">${race.distance}米 · ${esc(race.race_class)} (${esc(race.rating_band)})</span>
          ${dimsBadgeHtml}
          ${goingBadgeHtml}
          ${windBadgeHtml}
          ${scrBadgeHtml}
        </div>
      </div>

      ${reviewBannerHtml}
      ${legsRepBannerHtml}
      ${raceTrackNoteHtml}
      ${liveBanner}

      <div class="rec-grid">
        <div class="rec-card banker">
          <div class="kpi-label">${
            rec.needs_review
              ? "⚠️ 候補重心（原膽退出・需重審）"
              : bk?.gate_status === "OVERBET_NO_EDGE"
                ? "⚠️ 熱膽無值博（OVERBET_NO_EDGE）"
                : bk?.gate_status === "DOWNGRADED_MULTI_RISK"
                  ? "⚠️ 熱膽已降級（多項風險）"
                  : "🛡️ 本場重心穩膽 (Model #1)"
          }</div>
          <div style="font-size:18px; font-weight:800; color:${bk?.gate_status === "OVERBET_NO_EDGE" ? "var(--rose)" : "var(--gold)"}; margin:4px 0; display:flex; align-items:center; flex-wrap:wrap; gap:6px;">
            <span>${bk ? `#${bk.horse_no} ${esc(bk.horse_name)}` : "-"}</span>
            <span class="grade-badge ${_tierGradeClass(reviewTier)}">${esc(reviewTier)}級</span>
            ${bk?.confidence_tier && bk.confidence_tier !== reviewTier ? `<span class="tag tag-slate">閘控 ${esc(bk.confidence_tier)}</span>` : ""}
          </div>
          <div style="margin:4px 0 6px;">${tierStats.badgeHtml}</div>
          <div class="text-muted" style="font-size:12px;">
            ${bk ? `評分 ${bk.score}（領先次名 +${bk.margin_over_2nd}）｜ 獨贏 ${pct(bk.blended_win_prob ?? bk.win_prob)}（公平 ${bk.fair_win_odds}）｜ 位置 ${pct(bk.blended_place_prob ?? bk.place_prob)}` : ""}
          </div>
          ${
            bk?.gate_status === "OVERBET_NO_EDGE"
              ? `<div style="margin-top:5px;"><span class="tag tag-rose">🚫 ${esc(bk.recommended_play || "OVERBET_NO_EDGE｜建議轉作位置Q膽或跳過")}</span></div>`
              : bk?.gate_status === "DOWNGRADED_MULTI_RISK"
                ? `<div style="margin-top:5px;"><span class="tag tag-amber">⚠️ ${esc(bk.recommended_play || "多項降級風險｜建議降級轉作位置Q膽")}</span></div>`
                : ""
          }
          ${
            bk?.downgrade_conditions?.length
              ? `<div class="tags-row" style="margin-top:5px;">${bk.downgrade_conditions.map((c) => `<span class="tag tag-amber">${esc(c.label)}</span>`).join("")}</div>`
              : ""
          }
          ${softAdvHtml}
        </div>
        <div class="rec-card dark">
          <div class="kpi-label">💎 潛力冷腳 / 變倍黑馬</div>
          <div style="font-size:18px; font-weight:800; color:var(--emerald); margin:4px 0;">
            ${dk ? `#${dk.horse_no} ${esc(dk.horse_name)}` : "-"}
          </div>
          <div class="text-muted" style="font-size:12px;">
            ${dk ? `評分 ${dk.score} ｜ 位置 ${pct(dk.place_prob)} ｜ 亮點：${esc((dk.tags || []).join(" / ") || "具偷襲條件")}` : ""}
          </div>
        </div>
        <div class="rec-card">
          <div class="kpi-label">🎯 建議位置 Q / 連贏配搭</div>
          <div style="font-size:14px; font-weight:700; margin:5px 0;">${esc(rec.banker_legs_str || "-")}</div>
          <div class="text-muted" style="font-size:11px;">
            最強連贏：${qs.slice(0, 2).map((q) => `${esc(q.pair)} (${pct(q.prob, 1)})`).join(" ｜ ")}
          </div>
          ${
            qps.length
              ? `<div class="text-muted" style="font-size:11px; margin-top:3px;">
                   最強位置Q：${qps.slice(0, 2).map((q) => `${esc(q.pair)} (${pct(q.prob, 1)})`).join(" ｜ ")}
                 </div>`
              : ""
          }
        </div>
      </div>

      <div class="card-title" style="margin-top:6px; flex-wrap:wrap;">
        <span>📊 全場排位評分與臨場賠率 EV 模擬（35% 模型 + 65% 市場融合）${race.live_odds_meta?.available ? ` <span class="tag tag-emerald">⚡ 已自動接入馬會實盤</span>` : ""}</span>
        <div style="display:flex; gap:6px;">
          <button type="button" class="btn btn-primary btn-sm" onclick="recalcRaceLiveOdds(${race.race_no})">⚡ 計算臨場 EV</button>
          <button type="button" class="btn btn-sm" onclick="clearRaceLiveOdds(${race.race_no})">清除賠率</button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>序</th><th>馬號</th><th>馬名與亮點標籤</th><th>檔</th><th>騎師</th><th>練馬師</th>
              <th>實負磅</th><th>6次近績</th><th>跑法</th><th>評分</th><th>獨贏%</th><th>位置%</th>
              <th>馬會獨贏</th><th>35/65 EV</th>
            </tr>
          </thead>
          <tbody>${runnerRows}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-title">⚡ 步速形勢分佈圖 － ${esc(race.pace?.type)}（${esc(race.pace?.hint)}）</div>
      <div class="pace-grid">${paceCols}</div>
    </div>

    ${renderExoticSection(race, liveMap)}
  `;
}

function renderBestBets() {
  const box = document.getElementById("best-bets-container");
  if (!box) return;
  const list = RACING_DATA.best_bets || [];
  if (!list.length) {
    box.innerHTML = `<div class="card empty-state">暫無重心場次。</div>`;
    return;
  }
  box.innerHTML = list
    .map((b, idx) => {
      const isSafe = Boolean(b.is_safe_anchor) && !b.needs_review && b.gate_status !== "OVERBET_NO_EDGE";
      const isOverbet = b.gate_status === "OVERBET_NO_EDGE" || Boolean(b.is_overbet_no_edge);
      const isMultiRisk = b.gate_status === "DOWNGRADED_MULTI_RISK";
      const flags = b.anchor_risk_flags || [];
      const wpShow = b.blended_win_prob ?? b.win_prob;
      const ppShow = b.blended_place_prob ?? b.place_prob;
      const wpLabel = b.blended_win_prob != null ? "35/65融合獨贏" : "模型獨贏";
      const liveOddsLine = b.live_win_odds
        ? ` · 實盤獨贏 <b>${Number(b.live_win_odds).toFixed(1)}</b>${b.live_place_odds ? ` / 位 ${Number(b.live_place_odds).toFixed(1)}` : ""}`
        : "";
      const safetyBadge = b.needs_review
        ? `<span class="tag tag-rose">⚠️ 原膽退出・需重新審視（勿用舊飛）</span>`
        : isOverbet
          ? `<span class="tag tag-rose">🚫 ${esc(b.recommended_play || "OVERBET_NO_EDGE｜建議轉作位置Q膽或跳過")}</span>`
          : isMultiRisk
            ? `<span class="tag tag-amber">⚠️ ${esc(b.recommended_play || "多項降級風險｜建議降級")}</span>`
            : isSafe
              ? `<span class="tag tag-emerald">🛡️ 穩健重心（已過風控）</span>`
              : `<span class="tag tag-rose">⚠️ 具變數（宜輕注／勿重手）</span>`;
      const tierBadgeLbl = isOverbet
        ? (b.recommended_action === "PQ_BANKER_ONLY" ? "位Q參考" : "SKIP")
        : isSafe
          ? `穩膽 #${idx + 1}`
          : (b.confidence_tier ? `降級 ${b.confidence_tier}` : `參考 #${idx + 1}`);
      const matchedRace = (RACING_DATA.races || []).find((r) => Number(r.race_no) === Number(b.race_no)) || {};
      const liveMapB = computeBlendedMarketForRace(matchedRace);
      const revTierB = classifyReviewTierJS(matchedRace, b, liveMapB);
      const tierStatsB = getTierReviewStatsJS(revTierB);
      const softAdvB = evaluateSoftRiskAdvisoryJS(matchedRace, b, liveMapB);
      const legRepHtml = b.legs_replacement_note
        ? `<div class="tags-row" style="margin-top:2px;"><span class="tag tag-sky">🔄 ${esc(b.legs_replacement_note)}</span></div>`
        : "";
      const flagsHtml = flags.length
        ? `<div class="tags-row" style="margin-top:2px;">${flags.map((f) => `<span class="tag tag-amber">⚠️ ${esc(f)}</span>`).join("")}</div>`
        : "";
      const softAdvBHtml = softAdvB.triggered
        ? `<div class="track-note-bar alert" style="margin-top:6px; margin-bottom:4px; padding:6px 9px; font-size:11px;">
             <b>${esc(softAdvB.badgeText)}</b>
             <div style="margin-top:2px; opacity:0.92;">${esc(softAdvB.detailText)}</div>
           </div>`
        : "";
      return `
      <div class="fixture-card ${isSafe ? "has-value" : ""}">
        <div class="fx-head">
          <div style="display:flex; align-items:center; gap:5px; flex-wrap:wrap;">
            <span class="league-badge">第 ${b.race_no} 場 · ${esc(b.race_name)}</span>
            <span>${esc(b.post_time)} HKT</span>
            ${compBadgeHtml(b.competitiveness)}
          </div>
          <span class="grade-badge ${isSafe && idx === 0 ? "grade-S" : (isSafe ? "grade-A" : "grade-C")}">${esc(tierBadgeLbl)}</span>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
          <div>
            <div style="font-size:17px; font-weight:800; color:${isSafe ? "var(--gold)" : "var(--text)"};">${isSafe ? "🛡️" : "⚠️"} #${b.horse_no} ${esc(b.horse_name)}</div>
            <div class="text-muted" style="font-size:11.5px;">${b.distance}米 · ${esc(b.race_class)}${b.going ? ` · ${esc(b.going)}` : ""} · ${esc(b.pace_type)}${liveOddsLine}</div>
            <div style="margin-top:4px; display:flex; flex-wrap:wrap; gap:4px; align-items:center;">${safetyBadge}${tierStatsB.badgeHtml}</div>
          </div>
          <div style="text-align:right;">
            <div class="text-pos" style="font-size:15px; font-weight:800;">${wpLabel} ${pct(wpShow)}</div>
            <div class="text-muted" style="font-size:11.5px;">位置 ${pct(ppShow)} · 公平 ${b.fair_win_odds}</div>
          </div>
        </div>
        ${softAdvBHtml}
        ${legRepHtml}
        ${flagsHtml}
        <div class="value-banner neutral">
          <span>🎯 ${esc(b.legs_str)}</span>
          <button type="button" class="btn btn-sm" onclick="selectRace(${b.race_no})">查看全場</button>
        </div>
      </div>`;
    })
    .join("");
}

function renderLeaderboards() {
  const renderRows = (list) =>
    (list || [])
      .map(
        (x, i) => `<tr>
          <td class="text-muted">${i + 1}</td>
          <td><b>${esc(x.name)}</b></td>
          <td>${x.starts}</td>
          <td class="text-gold"><b>${x.wins}</b></td>
          <td class="text-pos">${x.top3}</td>
          <td>${pct(x.win_rate)}</td>
          <td><b>${pct(x.top3_rate)}</b></td>
        </tr>`
      )
      .join("") || `<tr><td colspan="7" class="empty-state">暫無數據</td></tr>`;

  document.getElementById("jockey-tbody").innerHTML = renderRows(RACING_DATA.jockey_board);
  document.getElementById("trainer-tbody").innerHTML = renderRows(RACING_DATA.trainer_board);
}

function toggleReviewDay(dateStr) {
  EXPANDED_REVIEW_DATE = EXPANDED_REVIEW_DATE === dateStr ? null : dateStr;
  renderPostRaceReview();
}

function _signedNum(v, d = 2, suffix = "") {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "-";
  const n = Number(v);
  return `${n >= 0 ? "+" : ""}${n.toFixed(d)}${suffix}`;
}

function _tierGradeClass(tier) {
  if (tier === "S") return "grade-S";
  if (tier === "A") return "grade-A";
  if (tier === "B") return "grade-B";
  return "grade-C";
}

function _numFixed(v, digits = 1, fallback = "-") {
  if (v === null || v === undefined || v === "") return fallback;
  const n = Number(v);
  return Number.isFinite(n) ? n.toFixed(digits) : fallback;
}

function safeRenderPostRaceReview() {
  try {
    renderPostRaceReview();
  } catch (err) {
    console.error("renderPostRaceReview failed:", err);
    const box = document.getElementById("post-race-review-container");
    if (box) {
      box.innerHTML = `<div class="card empty-state">賽後檢討分頁渲染異常（已隔離，不影響主排位表）：${esc(err?.message || String(err))}</div>`;
    }
  }
}

function renderPostRaceReview() {
  const box = document.getElementById("post-race-review-container");
  if (!box) return;
  const rev = POST_RACE_REVIEW || RACING_DATA?.post_race_review;
  if (!rev || !rev.ok) {
    box.innerHTML = `<div class="card empty-state">尚未生成賽後檢討數據（data/post_race_review.json）。</div>`;
    return;
  }

  const cum = rev.cumulative || {};
  const pending = rev.pending_snapshots || [];
  const daily = rev.daily_reviews || [];
  const tiers = rev.tier_breakdown || [];
  const evs = rev.ev_breakdown || [];
  const lossBreakdown = rev.hot_banker_loss_breakdown || [];
  const curve = rev.equity_curve || [];
  const cal = cum.calibration || {};

  const pendingHtml = pending.length
    ? `<div class="track-note-bar" style="margin-top:0; margin-bottom:14px;">
         <b>🔒 已鎖存待結算賽前快照（${pending.length} 個賽日，防覆蓋保護生效中）：</b>
         ${pending
           .map(
             (p) =>
               `<span class="tag tag-sky" style="margin-left:4px;">${esc(p.date)} ${esc(p.venue)} · ${p.races_count}場${p.live_odds_available ? `（含實盤 ${p.live_odds_open_races}場）` : "（純模型排位）"} · 鎖存於 ${esc(p.first_captured_at || p.updated_at)}</span>`
           )
           .join(" ")}
       </div>`
    : "";

  if (!rev.has_settled_reviews || !daily.length) {
    box.innerHTML = `
      ${pendingHtml}
      <div class="card empty-state" style="line-height:1.8;">
        <div style="font-size:16px; font-weight:700; color:var(--text); margin-bottom:6px;">📋 暫未有已完場且具賽前快照的賽日結算</div>
        <div>系統已於 <code>data/prediction_snapshots/</code> 啟用賽前快照防覆蓋存檔（每場保存勝率、位置率、公平賠率、EV% 與推薦級別）。</div>
        <div>待馬會公佈官方賽果並執行 <code>build_static_site.py --refresh</code> 後，此頁將自動結算累計與逐日命中率、平注／1/4凱利 ROI 及評級／EV 區間表現。</div>
      </div>`;
    return;
  }

  if (EXPANDED_REVIEW_DATE === null && daily.length > 0 && !box.dataset.initialized) {
    EXPANDED_REVIEW_DATE = daily[0].date;
    box.dataset.initialized = "1";
  }

  const tierRows = tiers
    .map((t) => {
      const hasR = t.races > 0;
      const bkRoiCls = t.banker_flat_roi_pct >= 0 ? "text-pos" : "text-neg";
      const vbRoiCls = t.value_flat_roi_pct >= 0 ? "text-pos" : "text-neg";
      return `<tr>
        <td><span class="grade-badge ${_tierGradeClass(t.tier)}">${esc(t.label)}</span></td>
        <td><b>${t.races}</b></td>
        <td>${hasR ? `${pct(t.banker_win_rate)} <span class="text-muted">(${t.banker_wins})</span>` : "-"}</td>
        <td class="text-pos">${hasR ? `<b>${pct(t.banker_place_rate)}</b> <span class="text-muted">(${t.banker_places})</span>` : "-"}</td>
        <td>${hasR ? `${pct(t.q_rate)} <span class="text-muted">(${t.q_hits})</span>` : "-"}</td>
        <td>${hasR ? `${pct(t.qp_rate)} <span class="text-muted">(${t.qp_hits})</span>` : "-"}</td>
        <td class="${hasR ? bkRoiCls : "text-muted"}">${hasR ? `<b>${_signedNum(t.banker_flat_roi_pct, 1, "%")}</b>` : "-"}</td>
        <td class="${t.value_bets > 0 ? vbRoiCls : "text-muted"}">${t.value_bets > 0 ? `<b>${_signedNum(t.value_flat_roi_pct, 1, "%")}</b> <span class="text-muted">(${t.value_bets}注)</span>` : "-"}</td>
      </tr>`;
    })
    .join("");

  const evRows = evs
    .map((e) => {
      const hasN = e.count > 0;
      const roiCls = e.flat_roi_pct >= 0 ? "text-pos" : "text-neg";
      const kCls = e.kelly_roi_pct >= 0 ? "text-pos" : "text-neg";
      const highlight = e.key === "mid" || e.key === "high" || e.key === "ultra";
      return `<tr ${highlight && hasN ? 'style="background:rgba(16,185,129,0.06);"' : ""}>
        <td><b>${esc(e.bucket)}</b></td>
        <td>${e.count ?? 0}</td>
        <td>${hasN ? _numFixed(e.avg_odds, 1) : "-"}</td>
        <td>${hasN ? `${_numFixed(e.pred_win_pct, 1)}%` : "-"}</td>
        <td class="text-gold"><b>${hasN ? `${_numFixed(e.actual_win_pct, 1)}%` : "-"}</b></td>
        <td class="text-pos">${hasN ? `${_numFixed(e.actual_place_pct, 1)}%` : "-"}</td>
        <td class="${hasN ? roiCls : "text-muted"}">${hasN ? _signedNum(e.flat_profit, 2, "u") : "-"}</td>
        <td class="${hasN ? roiCls : "text-muted"}"><b>${hasN ? _signedNum(e.flat_roi_pct, 1, "%") : "-"}</b></td>
        <td class="${hasN && e.kelly_roi_pct !== 0 ? kCls : "text-muted"}">${hasN && e.kelly_roi_pct !== 0 ? _signedNum(e.kelly_roi_pct, 1, "%") : "-"}</td>
      </tr>`;
    })
    .join("");

  const curveRows = curve
    .slice()
    .reverse()
    .map((pt) => {
      const fpCls = pt.flat_profit_cum >= 0 ? "text-pos" : "text-neg";
      const bpCls = pt.banker_flat_profit_cum >= 0 ? "text-pos" : "text-neg";
      const kVal = Number.isFinite(Number(pt.kelly_bankroll)) ? Number(pt.kelly_bankroll) : 100;
      const kDiff = kVal - 100;
      const kCls = kDiff >= 0 ? "text-pos" : "text-neg";
      return `<tr>
        <td><b>${esc(pt.date)}</b> ${esc(pt.venue || "")}</td>
        <td>${pt.races_settled ?? 0} 場</td>
        <td>${pt.bets_cum ?? 0} 注</td>
        <td class="${fpCls}"><b>${_signedNum(pt.flat_profit_cum, 2, "u")}</b></td>
        <td class="${bpCls}">${_signedNum(pt.banker_flat_profit_cum, 2, "u")}</td>
        <td class="${kCls}"><b>${_numFixed(kVal, 2)}</b> (${_signedNum(kDiff, 1, "%")})</td>
      </tr>`;
    })
    .join("");

  const calLine =
    cal.races > 0
      ? `<div class="text-muted" style="font-size:12px; margin-bottom:10px;">
           📏 賽前快照機率校準（${cal.races} 場）：
           純模型 Log-Loss <b>${cal.model_logloss != null ? cal.model_logloss.toFixed(4) : "-"}</b> ｜
           市場去水 <b>${cal.market_logloss != null ? cal.market_logloss.toFixed(4) : "-"}</b> ｜
           35/65 融合 <b class="text-pos">${cal.blended_logloss != null ? cal.blended_logloss.toFixed(4) : "-"}</b>
           （Brier：模型 ${cal.model_brier != null ? cal.model_brier.toFixed(5) : "-"} / 融合 ${cal.blended_brier != null ? cal.blended_brier.toFixed(5) : "-"}）
         </div>`
      : "";

  const dailyCardsHtml = daily
    .map((day) => {
      const ds = day.summary || {};
      const isOpen = EXPANDED_REVIEW_DATE === day.date;
      const srcNote = (day.odds_sources || []).includes("pre_race_live")
        ? `<span class="tag tag-emerald">賽前實盤鎖存</span>`
        : `<span class="tag tag-slate">終盤賠率對照</span>`;
      const goingBadge = day.going ? `<span class="tag tag-sky">${esc(day.going)}</span>` : "";

      let bodyHtml = "";
      if (isOpen) {
        const raceRows = (day.races || [])
          .map((r) => {
            const bk = r.banker || {};
            const h = r.hits || {};
            const hitTags = [];
            if (h.banker_win) hitTags.push(`<span class="tag tag-gold">🏆 獨贏</span>`);
            else if (h.banker_place) hitTags.push(`<span class="tag tag-emerald">✅ 位置</span>`);
            if (h.banker_3legs_q) hitTags.push(`<span class="tag tag-emerald">🎯 入Q</span>`);
            else if (h.banker_3legs_qp) hitTags.push(`<span class="tag tag-sky">🎯 位Q</span>`);
            if (!hitTags.length) hitTags.push(`<span class="tag tag-slate">未中</span>`);

            const top3Str = (r.actual_top3 || [])
              .map(
                (x) =>
                  `<b>${x.place}.</b> ${esc(x.horse_name)}${x.win_odds ? `<span class="text-muted">(${x.win_odds})</span>` : ""}`
              )
              .join(" / ");
            const oddShow = Number.isFinite(Number(bk.official_odds)) && Number(bk.official_odds) > 0
              ? `${_numFixed(bk.official_odds, 1)}${Number.isFinite(Number(bk.pre_race_odds)) && Number(bk.pre_race_odds) !== Number(bk.official_odds) ? `<div class="text-muted" style="font-size:10px;">賽前 ${_numFixed(bk.pre_race_odds, 1)}</div>` : ""}`
              : (Number.isFinite(Number(bk.pre_race_odds)) && Number(bk.pre_race_odds) > 0 ? `${_numFixed(bk.pre_race_odds, 1)}` : "-");
            const evShow =
              bk.ev != null
                ? `<span class="${bk.ev >= 0 ? "text-pos" : "text-neg"}">${signedPct(bk.ev, 1)}</span>`
                : `<span class="text-muted">-</span>`;
            const bkPnlStr =
              bk.flat_profit != null
                ? `<div class="${bk.flat_profit >= 0 ? "text-pos" : "text-neg"}" style="font-size:10px;">${_signedNum(bk.flat_profit, 2, "u")}</div>`
                : "";

            return `<tr ${h.banker_win ? 'style="background:rgba(251,191,36,0.08);"' : (h.banker_place ? 'style="background:rgba(16,185,129,0.06);"' : "")}>
              <td><b>R${r.race_no}</b><div class="text-muted" style="font-size:10px;">${r.distance || ""}m</div></td>
              <td><span class="grade-badge ${_tierGradeClass(r.tier)}">${esc(r.tier)}</span></td>
              <td>
                <b>#${bk.horse_no ?? "-"} ${esc(bk.horse_name || "-")}</b>
                <div class="text-muted" style="font-size:10px;">第 ${bk.actual_place ?? "-"} 名 · 腳：${esc((r.legs || []).join("、"))}</div>
              </td>
              <td>${pct(bk.win_prob)} / <span style="color:#38bdf8;">${pct(bk.place_prob)}</span></td>
              <td>公平 ${bk.fair_win_odds ?? "-"}<div class="text-muted" style="font-size:10px;">賠率 ${oddShow}</div></td>
              <td>${evShow}${bkPnlStr}</td>
              <td style="font-size:12px;">${top3Str || "-"}</td>
              <td>${hitTags.join(" ")}</td>
            </tr>`;
          })
          .join("");

        const vbRows = (day.value_bets || [])
          .map(
            (vb) => `<tr ${vb.won ? 'style="background:rgba(16,185,129,0.1);"' : ""}>
              <td><b>R${vb.race_no}</b></td>
              <td><b>#${vb.horse_no} ${esc(vb.horse_name)}</b></td>
              <td><span class="grade-badge ${_tierGradeClass(vb.tier)}">${esc(vb.tier)}</span></td>
              <td>${_numFixed(vb.eval_odds, 1)} → <b>${_numFixed(vb.official_odds, 1)}</b></td>
              <td>${pct(vb.blended_prob)}</td>
              <td class="text-pos"><b>${signedPct(vb.ev, 1)}</b></td>
              <td>${_numFixed(vb.kelly_pct, 1)}%</td>
              <td>第 ${vb.actual_place} 名 ${vb.won ? "🏆" : (vb.placed ? "✅" : "")}</td>
              <td class="${vb.flat_profit >= 0 ? "text-pos" : "text-neg"}"><b>${_signedNum(vb.flat_profit, 2, "u")}</b></td>
            </tr>`
          )
          .join("");

        bodyHtml = `
          <div class="review-day-body">
            <div class="text-muted" style="font-size:11.5px; margin-bottom:10px;">
              賽前首存：${esc(day.first_captured_at || "-")} ｜ 最後鎖存：${esc(day.updated_at || "-")} ｜
              前三心水含頭馬 ${ds.top3_winner_hits}/${day.races_settled} (${pct(ds.top3_winner_rate)}) ｜
              重心膽平注獨贏 <b class="${ds.banker_flat_profit >= 0 ? "text-pos" : "text-neg"}">${_signedNum(ds.banker_flat_profit, 2, "u")} (${_signedNum(ds.banker_flat_roi_pct, 1, "%")})</b>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>場次</th><th>級別</th><th>賽前重心膽與配腳</th><th>勝率 / 位置率</th><th>公平 / 賠率</th><th>EV% / 盈虧</th><th>實際前 3 名</th><th>結算</th></tr>
                </thead>
                <tbody>${raceRows}</tbody>
              </table>
            </div>
            ${
              vbRows
                ? `<div style="margin-top:14px;">
                     <div style="font-size:13px; font-weight:700; margin-bottom:8px;">💎 本日正 EV 值博注單結算（${day.value_bets.length} 注中 ${ds.value_wins} 場 · 平注 ${_signedNum(ds.flat_profit, 2, "u")} / 1/4凱利 ${_signedNum(ds.kelly_roi_pct, 1, "%")}）</div>
                     <div class="table-wrap">
                       <table>
                         <thead><tr><th>場次</th><th>馬名</th><th>級別</th><th>賽前→終盤</th><th>融合勝率</th><th>EV%</th><th>凱利%</th><th>名次</th><th>平注盈虧</th></tr></thead>
                         <tbody>${vbRows}</tbody>
                       </table>
                     </div>
                   </div>`
                : `<div class="text-muted" style="font-size:12px; margin-top:10px;">本日沒有觸發 EV ≥ ${((rev.config?.min_ev || 0.05) * 100).toFixed(0)}% 的價值注單。</div>`
            }
          </div>`;
      }

      return `
        <div class="review-day-card ${isOpen ? "open" : ""}">
          <div class="review-day-head" onclick="toggleReviewDay('${esc(day.date)}')">
            <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
              <span style="font-size:15px; font-weight:800;">📅 ${esc(day.date)} ${esc(day.weekday || "")} · ${esc(day.venue || "")}</span>
              <span class="league-badge">已結算 ${day.races_settled}/${day.races_total} 場</span>
              ${goingBadge}
              ${srcNote}
            </div>
            <div class="review-metrics-strip">
              <span class="tag tag-gold">獨贏 ${ds.banker_wins}/${day.races_settled} (${pct(ds.banker_win_rate, 0)})</span>
              <span class="tag tag-emerald">位置 ${ds.banker_places}/${day.races_settled} (${pct(ds.banker_place_rate, 0)})</span>
              <span class="tag tag-sky">入Q ${ds.banker_3legs_q_hits} · 位Q ${ds.banker_3legs_qp_hits}</span>
              ${
                ds.value_bets > 0
                  ? `<span class="tag ${ds.flat_roi_pct >= 0 ? "tag-emerald" : "tag-rose"}">值博平注 ${_signedNum(ds.flat_roi_pct, 1, "%")} / Kelly ${_signedNum(ds.kelly_roi_pct, 1, "%")}</span>`
                  : `<span class="tag ${ds.banker_flat_roi_pct >= 0 ? "tag-emerald" : "tag-rose"}">膽平注 ${_signedNum(ds.banker_flat_roi_pct, 1, "%")}</span>`
              }
              <span class="text-muted" style="font-size:12px; font-weight:700;">${isOpen ? "▲ 收合" : "▼ 展開明細"}</span>
            </div>
          </div>
          ${bodyHtml}
        </div>`;
    })
    .join("");

  box.innerHTML = `
    ${pendingHtml}
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">累計已結算賽日 / 場次</div>
        <div class="kpi-value">${cum.meetings_settled} 日 · ${cum.races_settled} 場</div>
        <div class="kpi-sub">已比對 ${cum.runners_settled || 0} 匹次 · 待結算快照 ${cum.pending_meetings_count || 0} 個</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">重心膽位置 / 獨贏命中率</div>
        <div class="kpi-value text-gold">${pct(cum.banker_place_rate)} / ${pct(cum.banker_win_rate)}</div>
        <div class="kpi-sub">前三含頭馬 ${pct(cum.top3_winner_rate)} · 膽平注 ROI ${_signedNum(cum.banker_flat_roi_pct, 1, "%")}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">膽拖 3 腳入 Q / 位置 Q</div>
        <div class="kpi-value text-pos">Q ${pct(cum.banker_3legs_q_rate)} · 位Q ${pct(cum.banker_3legs_qp_rate)}</div>
        <div class="kpi-sub">前三覆蓋入Q ${pct(cum.top3_q_rate)} · 冷腳上名 ${pct(cum.dark_horse_place_rate)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">值博注平注 / 1/4 凱利 ROI</div>
        <div class="kpi-value ${(cum.flat_roi_pct || 0) >= 0 ? "text-pos" : "text-neg"}">${_signedNum(cum.flat_roi_pct, 1, "%")} / ${_signedNum(cum.kelly_roi_pct, 1, "%")}</div>
        <div class="kpi-sub">${cum.value_bets || 0} 注中 ${cum.value_wins || 0} 場 (${_signedNum(cum.flat_profit, 2, "u")}) · 回撤 ${(cum.kelly_max_drawdown_pct || 0).toFixed(1)}%</div>
      </div>
    </div>

    <div style="margin-top:4px; margin-bottom:8px; font-size:15px; font-weight:700;">📆 逐日賽後檢討明細（點擊賽日展開／收合逐場比對）</div>
    ${dailyCardsHtml}

    <div class="two-col" style="margin-top:14px;">
      <div class="card">
        <div class="card-title">🏅 不同推薦評級實際表現（S / A / B / C）</div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>評級</th><th>場數</th><th>獨贏%</th><th>位置%</th><th>入Q%</th><th>位Q%</th><th>重心平注ROI</th><th>值博平注ROI</th></tr>
            </thead>
            <tbody>${tierRows}</tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <div class="card-title">📈 不同 EV 區間實際表現</div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>EV 區間</th><th>匹次</th><th>均賠</th><th>預測勝率</th><th>實際勝率</th><th>上名率</th><th>平注盈虧</th><th>平注ROI</th><th>Kelly ROI</th></tr>
            </thead>
            <tbody>${evRows}</tbody>
          </table>
        </div>
      </div>
    </div>

    ${
      lossBreakdown.length
        ? `<div class="card">
             <div class="card-title" style="flex-wrap:wrap;">
               <span>🚨 熱膽倒灶敗因分類統計（PRICE_TRAP / PACE_LOCK / WEIGHT_TAX / CHAOS_FIELD）</span>
               <span class="text-muted" style="font-size:12px;">累計熱膽失手 ${cum.hot_banker_losses || 0} 場（三甲不入 ${cum.hot_banker_place_losses || 0} 場）｜ 閘門攔截低水無值博 ${cum.overbet_gate_blocked || 0} 場</span>
             </div>
             <div class="table-wrap">
               <table>
                 <thead><tr><th>敗因代碼</th><th>說明</th><th>倒灶場次</th><th>三甲不入</th><th>主因次數</th><th>佔比</th><th>平注虧損</th></tr></thead>
                 <tbody>
                   ${lossBreakdown
                     .map(
                       (l) => `<tr>
                         <td><span class="tag ${l.win_losses > 0 ? "tag-rose" : "tag-slate"}">${esc(l.code)}</span></td>
                         <td>${esc(l.label)}</td>
                         <td><b>${l.win_losses}</b></td>
                         <td class="${l.place_losses > 0 ? "text-neg" : "text-muted"}">${l.place_losses}</td>
                         <td>${l.primary_count}</td>
                         <td>${_numFixed(l.share_pct, 1, "0.0")}%</td>
                         <td class="${Number(l.flat_loss_units) > 0 ? "text-neg" : "text-muted"}">${Number(l.flat_loss_units) > 0 ? `-${_numFixed(l.flat_loss_units, 2, "0.00")}u` : "0.00u"}</td>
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
      curveRows
        ? `<div class="card">
             <div class="card-title">📉 累計資金曲線與賽前校準摘要（1/4 凱利初始 100.0）</div>
             ${calLine}
             <div class="table-wrap">
               <table>
                 <thead><tr><th>賽日</th><th>結算場數</th><th>累計值博注</th><th>累計值博平注</th><th>累計重心平注</th><th>1/4 凱利資金</th></tr></thead>
                 <tbody>${curveRows}</tbody>
               </table>
             </div>
           </div>`
        : ""
    }
  `;
}

function renderBacktest() {
  const box = document.getElementById("backtest-container");
  if (!box) return;
  const bt = RACING_DATA?.backtest;
  if (!bt || !bt.ok) {
    box.innerHTML = `<div class="card empty-state">${esc(bt?.error || "尚未生成 Walk-Forward 回測數據。")}</div>`;
    return;
  }

  const cfg = bt.config || {};
  const s = bt.summary || {};
  const cal = bt.calibration || {};
  const vb = bt.value_betting || {};

  const bucketRows = (cal.buckets || [])
    .map(
      (b) => `<tr>
        <td><b>${esc(b.bucket)}</b></td>
        <td>${b.starts}</td>
        <td>${b.pred_win_pct.toFixed(1)}%</td>
        <td class="text-pos"><b>${b.actual_win_pct.toFixed(1)}%</b></td>
      </tr>`
    )
    .join("");

  const betRows = (vb.recent_bets || [])
    .slice()
    .reverse()
    .map(
      (b) => `<tr>
        <td>${esc(b.date)} R${b.race_no}</td>
        <td><b>${esc(b.horse_name)}</b></td>
        <td>${b.odd.toFixed(1)}</td>
        <td>${pct(b.blended_prob)}</td>
        <td class="text-pos">${signedPct(b.ev, 1)}</td>
        <td>第 ${b.place} 名</td>
        <td class="${b.profit > 0 ? "text-pos" : "text-neg"}"><b>${b.profit > 0 ? "+" : ""}${b.profit.toFixed(2)}u</b></td>
      </tr>`
    )
    .join("") || `<tr><td colspan="7" class="empty-state">區間內暫無觸發模擬注單</td></tr>`;

  box.innerHTML = `
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">嚴格樣本外場次</div>
        <div class="kpi-value">${s.races_evaluated} 場</div>
        <div class="kpi-sub">暖身 ${cfg.warmup_meetings} 賽日 · 驗證 ${cfg.eval_meetings} 賽日</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">重心膽上名率 / 獨贏率</div>
        <div class="kpi-value text-gold">${pct(s.top1_place_rate)} / ${pct(s.top1_win_rate)}</div>
        <div class="kpi-sub">前三心水含頭馬 ${pct(s.top3_winner_rate)}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">膽拖 3 腳命中率</div>
        <div class="kpi-value text-pos">Q ${pct(s.banker_3legs_q_rate)} · 位置Q ${pct(s.banker_3legs_qp_rate)}</div>
        <div class="kpi-sub">純排位模型（未看賠率前）</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">35/65 融合模擬平注 ROI</div>
        <div class="kpi-value ${vb.flat_roi_pct >= 0 ? "text-pos" : "text-neg"}">${vb.flat_roi_pct >= 0 ? "+" : ""}${vb.flat_roi_pct.toFixed(1)}%</div>
        <div class="kpi-sub">${vb.total_bets} 注中 ${vb.wins} 場 · 1/4 凱利最大回撤 ${vb.kelly_max_drawdown_pct.toFixed(1)}%</div>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <div class="card-title">📏 機率校準評分（Log-Loss / Brier 越低越準）</div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>機率來源</th><th>Winner Log-Loss</th><th>Runner Brier Score</th><th>說明</th></tr></thead>
            <tbody>
              <tr><td>均勻基準 (1/N)</td><td>${cal.uniform_logloss?.toFixed(4)}</td><td>${cal.uniform_brier?.toFixed(5)}</td><td class="text-muted">隨機基準</td></tr>
              <tr><td><b>純模型 (未看賠率)</b></td><td><b>${cal.model_logloss?.toFixed(4)}</b></td><td><b>${cal.model_brier?.toFixed(5)}</b></td><td class="text-muted">10 維排位因子</td></tr>
              <tr><td>馬會去水市場賠率</td><td>${cal.market_logloss?.toFixed(4)}</td><td>${cal.market_brier?.toFixed(5)}</td><td class="text-muted">官方終盤獨贏</td></tr>
              <tr style="background:rgba(16,185,129,0.08);"><td><b class="text-pos">35% 模型 + 65% 市場</b></td><td class="text-pos"><b>${cal.blended_logloss?.toFixed(4)}</b></td><td class="text-pos"><b>${cal.blended_brier?.toFixed(5)}</b></td><td class="text-pos">市場融合優勢</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <div class="card-title">🎯 純模型勝率分箱校準表</div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>預測勝率區間</th><th>馬匹次數</th><th>平均預測勝率</th><th>實際勝出率</th></tr></thead>
            <tbody>${bucketRows}</tbody>
          </table>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">🧾 最近模擬價值注單紀錄（EV ≥ ${(cfg.min_ev * 100).toFixed(0)}%，賠率 ${cfg.odds_range?.[0]}–${cfg.odds_range?.[1]} 倍）</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>賽次</th><th>馬名</th><th>獨贏賠率</th><th>融合勝率</th><th>EV%</th><th>結果</th><th>平注盈虧</th></tr></thead>
          <tbody>${betRows}</tbody>
        </table>
      </div>
    </div>
  `;
}

/* ---------------- Cloudflare Worker Live HKJC Racing Odds (WIN / PLA / 落飛) ---------------- */
const HKJC_WORKER_STORAGE = "hkjc_worker_proxy_url";
const HKJC_RACING_PM_POOL_QUERY =
  "query sp4e_racing_pmPool($date: String, $venueCode: String, $oddsTypes: [OddsType], $raceNo: Int) { " +
  "raceMeetings(date: $date, venueCode: $venueCode) { " +
  "pmPools(oddsTypes: $oddsTypes, raceNo: $raceNo) { " +
  "id status sellStatus oddsType lastUpdateTime oddsLastUpdateTime " +
  "guarantee minTicketCost name_en name_ch leg { number races } " +
  "cWinSelections { composite name_ch name_en starters } " +
  "oddsNodes { combString oddsValue hotFavourite oddsDropValue bankerOdds { combString oddsValue } } } } }";

function getSavedWorkerUrl() {
  return (localStorage.getItem(HKJC_WORKER_STORAGE) || "").trim().replace(/\/+$/, "");
}

function refreshRaceWorkerBadge() {
  const badge = document.getElementById("race-worker-badge");
  if (!badge) return;
  badge.textContent = getSavedWorkerUrl() ? "Worker 已連線 ✅" : "設定 Worker";
}

function toggleRaceWorkerBox(forceOpen = null) {
  const box = document.getElementById("race-worker-box");
  if (!box) return;
  const show = forceOpen !== null ? forceOpen : box.style.display === "none";
  box.style.display = show ? "block" : "none";
  if (show) {
    const inp = document.getElementById("race-worker-url-input");
    if (inp) inp.value = getSavedWorkerUrl();
  }
}

function saveRaceWorkerUrl() {
  const inp = document.getElementById("race-worker-url-input");
  const val = (inp?.value || "").trim().replace(/\/+$/, "");
  if (!/^https?:\/\/.+/.test(val)) {
    showToast("請輸入有效嘅 Worker 網址（https://...workers.dev）");
    return;
  }
  localStorage.setItem(HKJC_WORKER_STORAGE, val);
  refreshRaceWorkerBadge();
  toggleRaceWorkerBox(false);
  showToast("✅ Worker 網址已儲存（與足球頁共用）！");
}

function clearRaceWorkerUrl() {
  localStorage.removeItem(HKJC_WORKER_STORAGE);
  const inp = document.getElementById("race-worker-url-input");
  if (inp) inp.value = "";
  refreshRaceWorkerBadge();
  showToast("已清除 Worker 網址");
}

function parseHkjcRacingPmPoolsJS(rawResp) {
  const meetings = rawResp?.data?.raceMeetings || [];
  const winOdds = {};
  const placeOdds = {};
  const hotFavs = new Set();
  const oddsDrops = {};
  const explicitScratched = new Set();
  const emptyWinCandidates = new Set();
  const scratchedReasons = {};
  let sellStatus = "";
  let poolStatus = "";

  const m0 = meetings[0];
  for (const pool of m0?.pmPools || []) {
    const ot = String(pool?.oddsType || "").toUpperCase();
    if (ot !== "WIN" && ot !== "PLA") continue;
    if (pool.sellStatus) sellStatus = String(pool.sellStatus);
    if (pool.status) poolStatus = String(pool.status);
    for (const node of pool.oddsNodes || []) {
      const hno = Number(String(node?.combString || "").replace(/^0+/, ""));
      if (!Number.isInteger(hno) || hno < 1) continue;
      const rawVal = node?.oddsValue;
      const odd = Number(rawVal);
      const isValidOdd =
        !isEmptyOrDashOddsJS(rawVal) &&
        !isScratchedMarkerJS(rawVal) &&
        Number.isFinite(odd) &&
        odd > 1.0 &&
        odd <= 999;
      if (!isValidOdd) {
        if (
          node?.scratched === true ||
          isScratchedMarkerJS(rawVal) ||
          isScratchedMarkerJS(node?.status) ||
          isScratchedMarkerJS(node?.sellStatus)
        ) {
          explicitScratched.add(hno);
          scratchedReasons[hno] = `馬會實盤標示 ${String(rawVal || node?.status || "SCR").trim()}`;
        } else if (ot === "WIN" && isEmptyOrDashOddsJS(rawVal)) {
          emptyWinCandidates.add(hno);
        }
        continue;
      }
      if (ot === "WIN") {
        winOdds[hno] = odd;
        if (node.hotFavourite) hotFavs.add(hno);
        const dropV = Number(node.oddsDropValue);
        if (Number.isFinite(dropV) && dropV > 0) oddsDrops[hno] = dropV;
      } else {
        placeOdds[hno] = odd;
      }
    }
  }

  for (const r of m0?.races || []) {
    for (const runner of r?.runners || []) {
      const hno = Number(String(runner?.no || runner?.horseNo || runner?.horse_no || "").replace(/^0+/, ""));
      if (!Number.isInteger(hno) || hno < 1) continue;
      if (
        runner?.scratched === true ||
        isScratchedMarkerJS(runner?.status) ||
        isScratchedMarkerJS(runner?.name_ch) ||
        isScratchedMarkerJS(runner?.name_en)
      ) {
        explicitScratched.add(hno);
        scratchedReasons[hno] = `馬會狀態：${runner?.status || "SCR"}`;
      }
    }
  }

  if (Array.isArray(rawResp?._proxy_scratchings?.scratched_nos)) {
    for (const h of rawResp._proxy_scratchings.scratched_nos) {
      const hno = Number(h);
      if (Number.isInteger(hno) && hno > 0) {
        explicitScratched.add(hno);
        scratchedReasons[hno] = scratchedReasons[hno] || "hkjc-odds-proxy 標示退出";
      }
    }
  }

  const sellUp = sellStatus.toUpperCase();
  const poolUp = poolStatus.toUpperCase();
  const poolOpen =
    Object.keys(winOdds).length >= 2 ||
    sellUp === "SELLING" ||
    sellUp === "SELLINGSTARTED" ||
    sellUp === "OPEN" ||
    poolUp === "SELLINGSTARTED";

  const scratchedSet = new Set(explicitScratched);
  if (poolOpen) {
    for (const hno of emptyWinCandidates) {
      if (!winOdds[hno]) {
        scratchedSet.add(hno);
        scratchedReasons[hno] = scratchedReasons[hno] || "馬會獨贏池賠率為空／停售";
      }
    }
  }
  for (const hnoStr of Object.keys(winOdds)) {
    scratchedSet.delete(Number(hnoStr));
  }

  return {
    available: Object.keys(winOdds).length >= 2,
    sellStatus,
    poolStatus,
    winOdds,
    placeOdds,
    hotFavs,
    oddsDrops,
    scratchedNos: Array.from(scratchedSet).sort((a, b) => a - b),
    scratchedReasons,
  };
}

function applyRaceScratchingsJS(race, extraScratchedNos, reasonsMap = {}) {
  const rec = race.recommendations || (race.recommendations = {});
  const prevBk = rec.banker || null;
  const prevBkNo = prevBk?.horse_no != null ? Number(prevBk.horse_no) : null;
  const prevBkName = prevBk?.horse_name || "";
  const prevLegs = Array.isArray(rec.legs) && rec.legs.length
    ? rec.legs.map((x) => ({ horse_no: Number(x.horse_no), horse_name: x.horse_name || "" }))
    : filterScratchedRunners(race.runners || [])
        .filter((r) => Number(r.horse_no) !== prevBkNo)
        .slice(0, 3)
        .map((r) => ({ horse_no: Number(r.horse_no), horse_name: r.horse_name || "" }));

  const scrSet = new Set(
    (extraScratchedNos || []).map(Number).filter((x) => Number.isInteger(x) && x > 0)
  );
  for (const r of race.runners || []) {
    if (isRunnerScratchedJS(r)) scrSet.add(Number(r.horse_no));
  }

  const rno = Number(race.race_no);
  for (const r of race.runners || []) {
    const hno = Number(r.horse_no);
    if (scrSet.has(hno)) {
      r.scratched = true;
      r.status = "SCRATCHED";
      r.scratched_reason = reasonsMap[hno] || r.scratched_reason || "已退出";
      r.model_rank = null;
      r.score = null;
      r.win_prob = 0;
      r.place_prob = 0;
      r.blended_win_prob = 0;
      r.blended_win_prob_norm = 0;
      r.blended_place_prob = 0;
      r.fair_win_odds = null;
      r.fair_place_odds = null;
      r.live_win_odds = null;
      r.live_place_odds = null;
      r.live_ev = null;
      r.live_kelly_pct = 0;
      r.hot_favourite = false;
      r.odds_drop_value = null;
      r.tags = [{ text: "已退出 (SCR)", tone: "rose" }];
      if (LIVE_ODDS_BY_RACE[rno]) delete LIVE_ODDS_BY_RACE[rno][hno];
    } else {
      r.scratched = false;
      r.status = "ACTIVE";
    }
  }

  const active = filterScratchedRunners(race.runners || []);
  const scratched = (race.runners || []).filter((r) => isRunnerScratchedJS(r)).sort((a, b) => a.horse_no - b.horse_no);

  // Prune scratched horses from pace buckets
  if (race.pace?.buckets) {
    for (const key of Object.keys(race.pace.buckets)) {
      race.pace.buckets[key] = (race.pace.buckets[key] || []).filter((x) => !scrSet.has(Number(x.horse_no)));
    }
  }

  // Re-normalize active model win & Harville place probabilities
  const placeSpots = active.length >= 8 ? 3 : 2;
  if (active.length > 0) {
    const rawWp = active.map((r) => Math.max(1e-6, Number(r.win_prob) || 0));
    const wpSum = rawWp.reduce((a, b) => a + b, 0) || 1;
    const normWp = rawWp.map((p) => p / wpSum);
    const placeProbs = discountedHarvillePlaceProbsJS(normWp, placeSpots);
    active.forEach((r, idx) => {
      r.win_prob = +normWp[idx].toFixed(4);
      r.place_prob = +placeProbs[idx].toFixed(4);
      r.fair_win_odds = +(1 / Math.max(normWp[idx], 0.005)).toFixed(1);
      r.fair_place_odds = +(1 / Math.max(placeProbs[idx], 0.01)).toFixed(2);
    });
    active.sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0) || b.win_prob - a.win_prob);
    active.forEach((r, idx) => {
      r.model_rank = idx + 1;
    });
  }

  race.runners = [...active, ...scratched];
  race.field_size = active.length;
  race.active_field_size = active.length;
  race.declared_field_size = active.length + scratched.length;
  race.place_spots = placeSpots;
  race.scratched_nos = Array.from(scrSet).sort((a, b) => a - b);
  race.scratched_count = race.scratched_nos.length;
  race.scratched_hash = computeScratchedHashJS(race);

  // Track banker & leg invalidation
  const bankerInvalidated = Boolean(rec.banker_invalidated || (prevBkNo !== null && scrSet.has(prevBkNo)));
  if (prevBkNo !== null && scrSet.has(prevBkNo)) {
    rec.scratched_banker = { horse_no: prevBkNo, horse_name: prevBkName };
  }
  rec.banker_invalidated = bankerInvalidated;
  rec.needs_review = bankerInvalidated;
  race.needs_review = bankerInvalidated;
  if (bankerInvalidated && rec.scratched_banker) {
    rec.review_alert = `原推薦重心膽 #${rec.scratched_banker.horse_no} ${rec.scratched_banker.horse_name} 已退出，本場需重新審視（已停用舊飛並改以活躍馬重算）`;
  }

  const scratchedLegs = prevLegs.filter((x) => scrSet.has(x.horse_no));
  if (scratchedLegs.length > 0) {
    rec._prev_legs_before_scratch = prevLegs;
    rec.scratched_legs = scratchedLegs;
    rec.legs_replaced = true;
  }
}

async function fetchLiveRacingOddsFromWorker() {
  const workerUrl = getSavedWorkerUrl();
  if (!workerUrl) {
    toggleRaceWorkerBox(true);
    showToast("請先貼上你的免費 Cloudflare Worker 網址", 3600);
    return;
  }
  if (!RACING_DATA?.races?.length) {
    showToast("尚未載入賽馬排位表");
    return;
  }

  const m = RACING_DATA.meeting || {};
  const dateStr = m.date || "";
  const venueCode = m.venue_code || "";
  if (!dateStr || !venueCode) {
    showToast("排位表缺少賽事日期或場地代碼");
    return;
  }

  const btn = document.getElementById("btn-race-live-worker");
  const bar = document.getElementById("race-scan-bar");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ 連線馬會實盤中...";
  }
  if (bar) {
    bar.style.display = "block";
    bar.style.background = "var(--sky-bg)";
    bar.style.color = "var(--accent)";
    bar.textContent = `⚡ 正透過 Cloudflare Worker 抓取 ${dateStr} ${m.venue || venueCode} 全部 ${RACING_DATA.races.length} 場馬會實盤獨贏／位置賠率與退出馬狀態...`;
  }

  try {
    const races = RACING_DATA.races;
    const prevMeetingHash = RACING_DATA.scratched_hash || computeScratchedHashJS(RACING_DATA);
    let openRaces = 0;

    // Fetch in polite batches of 3 races concurrently (~1.5-2s total)
    for (let i = 0; i < races.length; i += 3) {
      const slice = races.slice(i, i + 3);
      const batchRes = await Promise.all(
        slice.map(async (race) => {
          const resp = await fetch(workerUrl, {
            method: "POST",
            cache: "no-store",
            headers: {
              "Content-Type": "application/json",
              "X-Normalize-Scratchings": "1",
            },
            body: JSON.stringify({
              operationName: "sp4e_racing_pmPool",
              variables: {
                date: dateStr,
                venueCode,
                raceNo: Number(race.race_no),
                oddsTypes: ["WIN", "PLA"],
              },
              query: HKJC_RACING_PM_POOL_QUERY,
            }),
          });
          if (!resp.ok) throw new Error(`Worker HTTP ${resp.status}`);
          const headerScr = (resp.headers.get("X-Scratched-Nos") || "")
            .split(",")
            .map((x) => Number(x.trim()))
            .filter((x) => Number.isInteger(x) && x > 0);
          const json = await resp.json();
          if (json?.errors?.length) {
            throw new Error(json.errors[0]?.message || "HKJC GraphQL error");
          }
          const parsed = parseHkjcRacingPmPoolsJS(json);
          if (headerScr.length) {
            const merged = new Set([...parsed.scratchedNos, ...headerScr]);
            for (const hnoStr of Object.keys(parsed.winOdds)) merged.delete(Number(hnoStr));
            parsed.scratchedNos = Array.from(merged).sort((a, b) => a - b);
          }
          return { race, parsed };
        })
      );

      for (const { race, parsed } of batchRes) {
        const rno = race.race_no;
        const sellUp = String(parsed.sellStatus || "").toUpperCase();
        const combinedScr = new Set(parsed.scratchedNos || []);
        const reasons = { ...(parsed.scratchedReasons || {}) };

        // Detect runners dropped completely from an open selling WIN & PLA pool
        if (
          parsed.available &&
          (sellUp === "SELLING" || sellUp === "SELLINGSTARTED" || sellUp === "OPEN") &&
          Object.keys(parsed.winOdds).length >= Math.max(4, Math.floor((race.runners || []).length * 0.6))
        ) {
          for (const runner of race.runners || []) {
            const hno = Number(runner.horse_no);
            if (!parsed.winOdds[hno] && !parsed.placeOdds[hno]) {
              combinedScr.add(hno);
              reasons[hno] = reasons[hno] || "馬會實盤獨贏／位置池停售或退出";
            }
          }
        }

        if (combinedScr.size > 0) {
          applyRaceScratchingsJS(race, Array.from(combinedScr), reasons);
        }

        if (!parsed.available) continue;
        openRaces++;
        if (!LIVE_ODDS_BY_RACE[rno]) LIVE_ODDS_BY_RACE[rno] = {};
        for (const hno of combinedScr) {
          delete LIVE_ODDS_BY_RACE[rno][hno];
          delete parsed.winOdds[hno];
          delete parsed.placeOdds[hno];
        }
        for (const [hnoStr, wOdd] of Object.entries(parsed.winOdds)) {
          LIVE_ODDS_BY_RACE[rno][Number(hnoStr)] = wOdd;
        }
        race.live_odds_meta = {
          available: true,
          sell_status: parsed.sellStatus,
          win_odds: parsed.winOdds,
          place_odds: parsed.placeOdds,
          scratched_nos: race.scratched_nos || [],
          scratched_hash: race.scratched_hash || computeScratchedHashJS(race),
        };
        for (const runner of filterScratchedRunners(race.runners || [])) {
          const hno = Number(runner.horse_no);
          runner.live_win_odds = parsed.winOdds[hno] ?? null;
          runner.live_place_odds = parsed.placeOdds[hno] ?? null;
          runner.hot_favourite = parsed.hotFavs.has(hno);
          runner.odds_drop_value = parsed.oddsDrops[hno] ?? null;
          const baseTags = (runner.tags || []).filter(
            (t) => !t.text.includes("落飛") && t.text !== "大熱"
          );
          if (runner.odds_drop_value && runner.odds_drop_value >= 20) {
            baseTags.unshift({ text: `🔥 落飛(-${Math.round(runner.odds_drop_value)}%)`, tone: "amber" });
          } else if (runner.hot_favourite) {
            baseTags.push({ text: "大熱", tone: "gold" });
          }
          runner.tags = baseTags.slice(0, 6);
        }
      }
    }

    const nextMeetingHash = computeScratchedHashJS(RACING_DATA);
    const scratchedChanged = prevMeetingHash !== nextMeetingHash;
    RACING_DATA.scratched_hash = nextMeetingHash;
    if (RACING_DATA.meeting) {
      RACING_DATA.meeting.scratched_hash = nextMeetingHash;
      RACING_DATA.meeting.cache_key = `${dateStr}_${venueCode}_${nextMeetingHash}`;
    }
    RACING_DATA.cache_key = `${dateStr}_${venueCode}_${nextMeetingHash}`;

    persistOdds();
    if (openRaces > 0 || scratchedChanged) {
      recomputeBestBetsWithLiveOddsJS();
    }
    renderRaceDetail(CURRENT_RACE_NO);

    if (openRaces > 0) {
      const totalScr = races.reduce((acc, r) => acc + (r.scratched_nos?.length || 0), 0);
      const scrNote = scratchedChanged
        ? `（🚫 偵測到退出馬更新，共 ${totalScr} 匹退出，已刷新快取鍵並重算機率與膽拖！）`
        : totalScr > 0
          ? `（已同步剔除 ${totalScr} 匹退出馬）`
          : "";
      if (bar) {
        bar.style.background = scratchedChanged ? "var(--amber-bg)" : "var(--emerald-bg)";
        bar.style.color = scratchedChanged ? "var(--gold)" : "var(--emerald)";
        bar.textContent = `✅ 馬會實盤更新成功：已即時抓齊 ${openRaces}/${races.length} 場獨贏與位置賠率，並完成 35/65 融合 EV% 與全彩池重算！${scrNote}`;
      }
      showToast(scratchedChanged ? `🚫 偵測到退出馬變動！已重算機率與膽拖（共 ${totalScr} 匹退出）` : `✅ 已即時抓齊 ${openRaces} 場馬會實盤賠率！`, 4200);
    } else {
      if (bar) {
        bar.style.background = "var(--amber-bg)";
        bar.style.color = "var(--gold)";
        bar.textContent = `ℹ️ 連線正常，但馬會暫未開售 ${dateStr} 賽事獨贏／位置池（通常於賽前一日中午 12:00 開售）。`;
      }
      showToast("馬會暫未開售今期彩池，開售後再按即可即時抓取！", 3800);
    }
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

/* ---------------- HKJC Racing Screenshot OCR (Shares OpenRouter Key with Football) ---------------- */
const OR_KEY_STORAGE = "fq_openrouter_api_key";
const OR_FREE_VISION_MODELS = [
  "google/gemma-4-26b-a4b-it:free",
  "google/gemma-4-31b-it:free",
  "nvidia/nemotron-3.5-super-vl:free",
  "meta/muse-ember-1.1:free",
  "openrouter/free",
];

function refreshRaceKeyBadge() {
  const badge = document.getElementById("race-key-badge");
  if (!badge) return;
  const saved = (localStorage.getItem(OR_KEY_STORAGE) || "").trim();
  badge.textContent = saved ? "Key 已共用 ✅" : "設定免費 Key";
}

function toggleRaceKeyBox(forceOpen = null) {
  const box = document.getElementById("race-key-box");
  if (!box) return;
  const show = forceOpen !== null ? forceOpen : box.style.display === "none";
  box.style.display = show ? "block" : "none";
  if (show) {
    const inp = document.getElementById("race-api-key-input");
    if (inp) inp.value = localStorage.getItem(OR_KEY_STORAGE) || "";
  }
}

function saveRaceApiKey() {
  const inp = document.getElementById("race-api-key-input");
  const val = (inp?.value || "").trim();
  if (!val || val.length < 12) {
    showToast("請貼上完整嘅 OpenRouter API Key（sk-or-v1-...）");
    return;
  }
  localStorage.setItem(OR_KEY_STORAGE, val);
  refreshRaceKeyBadge();
  toggleRaceKeyBox(false);
  showToast("✅ API Key 已儲存（與足球頁共用）！");
}

function clearRaceApiKey() {
  localStorage.removeItem(OR_KEY_STORAGE);
  const inp = document.getElementById("race-api-key-input");
  if (inp) inp.value = "";
  refreshRaceKeyBadge();
  showToast("已清除本機 API Key");
}

function triggerRaceShotPicker() {
  const key = (localStorage.getItem(OR_KEY_STORAGE) || "").trim();
  if (!key) {
    toggleRaceKeyBox(true);
    showToast("請先貼上免費 OpenRouter API Key", 3800);
    return;
  }
  const fi = document.getElementById("race-shot-input");
  if (fi) {
    fi.value = "";
    fi.click();
  }
}

function compressRaceImage(file, maxWidth = 1280, quality = 0.85) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("讀取圖片失敗"));
    reader.onload = () => {
      const img = new Image();
      img.onerror = () => reject(new Error("圖片無法解碼"));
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
        canvas.getContext("2d").drawImage(img, 0, 0, w, h);
        resolve(canvas.toDataURL("image/jpeg", quality));
      };
      img.src = reader.result;
    };
    reader.readAsDataURL(file);
  });
}

function extractRaceJson(rawText) {
  if (!rawText) return null;
  const cleaned = String(rawText).replace(/```json/gi, "").replace(/```/g, "").trim();
  try {
    return JSON.parse(cleaned);
  } catch (_) {}
  const first = cleaned.indexOf("{");
  const last = cleaned.lastIndexOf("}");
  if (first !== -1 && last > first) {
    try {
      return JSON.parse(cleaned.slice(first, last + 1).replace(/,\s*}/g, "}"));
    } catch (_) {}
  }
  return null;
}

async function callOpenRouterRaceVision(apiKey, dataUrl) {
  const prompt = `請從呢張香港賽馬會（HKJC）賽馬賠率截圖提取場次號碼及每匹馬嘅「獨贏 (Win)」賠率，直接輸出純 JSON（唔好加任何解釋）：
{"race_no": 場次整數或null, "win_odds": {"1": 獨贏賠率數字, "2": 獨贏賠率數字}}
規則：
- race_no：如果圖中睇到「第 3 場 / R3 / Race 3」就填 3，睇唔到填 null。
- win_odds：key 係馬匹編號（"1" 到 "14"），value 係對應嘅「獨贏 (WIN)」十進制賠率數字（例如 2.8, 14, 99）；唔好填位置 (PLA) 賠率，退出馬或無賠率嘅馬唔好放入去。`;

  let lastErr = "未知錯誤";
  for (const model of OR_FREE_VISION_MODELS) {
    try {
      const resp = await fetch("https://openrouter.ai/api/v1/chat/completions", {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${apiKey}`,
          "Content-Type": "application/json",
          "HTTP-Referer": location.origin || "https://github.io",
          "X-Title": "HKJC Racing Quant",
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
      let text = typeof msg.content === "string"
        ? msg.content
        : Array.isArray(msg.content)
          ? msg.content.map((p) => (typeof p === "string" ? p : p?.text || "")).join("\n")
          : "";
      let parsed = extractRaceJson(text);
      if (!parsed && typeof msg.reasoning === "string") {
        parsed = extractRaceJson(msg.reasoning);
      }
      if (!parsed || typeof parsed.win_odds !== "object") {
        lastErr = `${model.split("/")[1] || model}: 未能解析獨贏賠率 JSON`;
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

async function handleRaceScreenshot(ev) {
  const file = ev?.target?.files?.[0];
  if (!file) return;
  const apiKey = (localStorage.getItem(OR_KEY_STORAGE) || "").trim();
  if (!apiKey) {
    toggleRaceKeyBox(true);
    return;
  }

  const btn = document.getElementById("btn-race-scan");
  const bar = document.getElementById("race-scan-bar");
  btn.disabled = true;
  btn.innerHTML = `<span class="spinner"></span><span>AI 辨識獨贏賠率中...</span>`;
  if (bar) {
    bar.style.display = "block";
    bar.style.background = "var(--sky-bg)";
    bar.style.color = "var(--accent)";
    bar.textContent = "📸 正在辨識馬會截圖內各駒獨贏賠率...";
  }

  try {
    const dataUrl = await compressRaceImage(file, 1280, 0.85);
    const { parsed, model } = await callOpenRouterRaceVision(apiKey, dataUrl);

    // Switch to detected race if valid in current meeting, else stay on CURRENT_RACE_NO
    let targetRaceNo = CURRENT_RACE_NO;
    if (parsed.race_no && RACING_DATA?.races?.some((r) => r.race_no === Number(parsed.race_no))) {
      targetRaceNo = Number(parsed.race_no);
      CURRENT_RACE_NO = targetRaceNo;
      document.querySelectorAll(".race-pill").forEach((el) => {
        el.classList.toggle("active", el.textContent.trim().startsWith(`R${targetRaceNo} `));
      });
    }

    if (!LIVE_ODDS_BY_RACE[targetRaceNo]) LIVE_ODDS_BY_RACE[targetRaceNo] = {};
    let count = 0;
    for (const [k, v] of Object.entries(parsed.win_odds || {})) {
      const hno = Number(String(k).replace(/\D/g, ""));
      const odd = Number(v);
      if (hno >= 1 && hno <= 16 && Number.isFinite(odd) && odd > 1.0) {
        LIVE_ODDS_BY_RACE[targetRaceNo][hno] = odd;
        count++;
      }
    }

    persistOdds();
    renderRaceDetail(targetRaceNo);
    if (bar) {
      bar.style.background = "var(--emerald-bg)";
      bar.style.color = "var(--emerald)";
      bar.textContent = `✅ 辨識成功（${model.split("/")[1] || model}）：第 ${targetRaceNo} 場已自動填入 ${count} 匹馬獨贏賠率，並完成 35/65 市場融合 EV% 與全彩池重算！`;
    }
    showToast(`✅ 第 ${targetRaceNo} 場已自動填入 ${count} 匹馬獨贏賠率！`);
  } catch (e) {
    if (bar) {
      bar.style.background = "var(--rose-bg)";
      bar.style.color = "var(--rose)";
      bar.textContent = `❌ 辨識失敗：${e.message}`;
    }
    showToast(`辨識失敗：${e.message}`, 4500);
  } finally {
    btn.disabled = false;
    btn.innerHTML = `📸 上載馬會賠率截圖`;
  }
}

function evaluateBankerOverbetGateJS(top, race, { liveOdd, liveEv, baseSafe, bMargin, bankerInvalidated }) {
  const MIN_ODDS = 1.8;
  const FAIR_RATIO = 0.78;
  const MAX_NEG_EV = -0.12;
  const LADDER = ["S", "A", "B", "C", "SKIP"];

  const modelWp = Number(top.win_prob || 0.05);
  const effWp = Number(top._nbp ?? top.blended_win_prob_norm ?? modelWp);
  const effPp = Number(top._bpp ?? top.blended_place_prob ?? top.place_prob ?? 0.2);
  const modelFairOdds = +(1 / Math.max(modelWp, 0.005)).toFixed(2);

  const actRunners = filterScratchedRunners(race.runners || []);
  const avgEffW = actRunners.length
    ? actRunners.reduce((s, r) => s + Number(r.effective_weight ?? r.weight ?? 125), 0) / actRunners.length
    : 125;

  const downgradeConditions = [];
  const effW = Number(top.effective_weight ?? top.weight ?? 125);
  const rcVal = Number(top.rating_change || 0);
  const tagsTxt = (top.tags || []).map((t) => t.text || "").join(" ");
  if (top.post_win_heavy_weight || effW >= Math.max(130, avgEffW + 5) || effW >= 133 || rcVal >= 6 || tagsTxt.includes("升班")) {
    downgradeConditions.push({ code: "WEIGHT_TAX", label: "負重／升班加磅" });
  }

  const paceType = race.pace?.type || "";
  const style = top.style || "未知";
  const draw = Number(top.draw || 0);
  const paceFactor = top.factors?.pace;
  if (
    (paceType === "偏慢步速" && (style === "後上" || style === "居中")) ||
    (paceType === "偏快步速" && style === "領放" && draw >= 8) ||
    (paceFactor != null && Number(paceFactor) <= 42)
  ) {
    downgradeConditions.push({ code: "PACE_LOCK", label: "慢步速／走位受困" });
  }

  const debCnt = Number(race.debutants_count || 0);
  const starts = Number(top.starts_count ?? (top.last6 || []).length);
  const comp = race.competitiveness || "";
  const ent = Number(race.live_entropy ?? race.entropy ?? 0);
  if (debCnt >= 3 || starts < 3 || comp === "新馬混戰" || comp === "混戰場次" || ent >= 0.945) {
    downgradeConditions.push({ code: "CHAOS_FIELD", label: "新馬／混戰變數" });
  }

  const scrCnt = Number(race.scratched_count || (race.scratched_nos || []).length);
  const scrFront = Number(race.scratched_front_runners_count || 0);
  if (scrFront >= 1 || scrCnt >= 2 || bankerInvalidated) {
    downgradeConditions.push({ code: "SCRATCHING_PACE_SHIFT", label: "退出馬影響步速" });
  }

  const overbetReasons = [];
  let blendedEv = liveEv != null ? Number(liveEv) : null;
  if (liveOdd && Number(liveOdd) > 1.0) {
    const odd = Number(liveOdd);
    if (blendedEv == null) blendedEv = +(effWp * odd - 1).toFixed(4);
    if (odd < MIN_ODDS) overbetReasons.push(`實盤獨贏 ${odd.toFixed(2)}倍低於門檻 ${MIN_ODDS.toFixed(1)}倍`);
    if (odd < modelFairOdds * FAIR_RATIO && blendedEv < 0) {
      overbetReasons.push(`實盤 ${odd.toFixed(2)}倍明顯低於模型公平 ${modelFairOdds.toFixed(1)}倍`);
    }
    if (blendedEv <= MAX_NEG_EV && odd <= 4.5) {
      overbetReasons.push(`35/65 融合 EV ${(blendedEv * 100).toFixed(1)}% 明顯偏負`);
    }
  }
  const isOverbet = overbetReasons.length > 0;
  const dgCnt = downgradeConditions.length;

  let baseIdx = baseSafe ? (effWp >= 0.25 || bMargin >= 0.08 ? 0 : 1) : (effWp >= 0.18 && !bankerInvalidated ? 2 : 3);
  let gateStatus = "PASS";
  let allowWinQ = !bankerInvalidated;
  let isSafeAfter = baseSafe;
  let recAction = "WIN_Q_BANKER";
  let recPlay = "可作獨贏／連贏膽";
  let tierIdx = baseIdx;
  let confPenalty = 0;

  if (isOverbet) {
    gateStatus = "OVERBET_NO_EDGE";
    allowWinQ = false;
    isSafeAfter = false;
    if (effPp >= 0.58 && dgCnt <= 1 && !bankerInvalidated) {
      recAction = "PQ_BANKER_ONLY";
      recPlay = "OVERBET_NO_EDGE｜建議轉作位置Q膽（勿作獨贏／連贏膽）";
      tierIdx = 3;
    } else {
      recAction = "SKIP_RACE";
      recPlay = "OVERBET_NO_EDGE｜低水無值博且具倒灶風險，建議跳過";
      tierIdx = 4;
    }
    confPenalty = 18 + dgCnt * 7;
  } else if (dgCnt >= 2) {
    gateStatus = "DOWNGRADED_MULTI_RISK";
    allowWinQ = false;
    isSafeAfter = false;
    if (effPp >= 0.56 && dgCnt === 2 && !bankerInvalidated) {
      recAction = "PQ_BANKER_ONLY";
      recPlay = `觸發${dgCnt}項熱膽降級條件｜建議降級轉作位置Q膽`;
      tierIdx = 3;
    } else {
      recAction = "SKIP_RACE";
      recPlay = `觸發${dgCnt}項熱膽降級條件｜建議輕注或跳過`;
      tierIdx = 4;
    }
    confPenalty = dgCnt * 8.5;
  } else if (dgCnt === 1) {
    gateStatus = "CAUTION";
    tierIdx = Math.min(3, baseIdx + 1);
    recAction = "WIN_Q_BANKER_CAUTION";
    recPlay = `留意1項熱膽風險（${downgradeConditions[0].label}），宜控注`;
    confPenalty = 5;
  }

  return {
    gate_status: gateStatus,
    is_overbet_no_edge: isOverbet,
    overbet_reasons: overbetReasons,
    allow_win_q_banker: allowWinQ,
    is_safe_anchor: isSafeAfter,
    recommended_action: recAction,
    recommended_play: recPlay,
    confidence_tier: LADDER[tierIdx],
    downgrade_conditions: downgradeConditions,
    downgrade_codes: downgradeConditions.map((c) => c.code),
    downgrade_count: dgCnt,
    confidence_penalty: confPenalty,
    model_fair_win_odds: modelFairOdds,
  };
}

function recomputeBestBetsWithLiveOddsJS() {
  if (!RACING_DATA?.races?.length) return;
  const rebuilt = [];
  for (const race of RACING_DATA.races) {
    const runners = filterScratchedRunners(race.runners || []);
    if (!runners.length) continue;
    const oddsMap = LIVE_ODDS_BY_RACE[race.race_no] || {};
    const liveMap = computeBlendedMarketForRace(race);
    const hasOdds = Object.keys(liveMap).length >= 2;

    const rawBp = runners.map((r) => (liveMap[r.horse_no]?.blendedP ?? r.win_prob ?? 0.05));
    const bpSum = rawBp.reduce((a, b) => a + b, 0) || 1;
    const normBp = rawBp.map((p) => p / bpSum);
    const placeSpots = runners.length >= 8 ? 3 : 2;
    const blendedPla = discountedHarvillePlaceProbsJS(normBp, placeSpots);
    runners.forEach((r, idx) => {
      r.blended_win_prob_norm = +normBp[idx].toFixed(4);
      r.blended_place_prob = +blendedPla[idx].toFixed(4);
    });
    const liveEnt =
      normBp.length > 1
        ? -normBp.reduce((acc, p) => acc + p * Math.log(Math.max(p, 1e-12)), 0) / Math.log(normBp.length)
        : 0;
    race.live_entropy = +liveEnt.toFixed(4);

    const enriched = runners.map((r, i) => ({ ...r, _nbp: normBp[i], _bpp: blendedPla[i] }));
    enriched.sort((a, b) => b._nbp - a._nbp);
    const top = enriched[0];
    const sec = enriched[1];

    const activeNosSet = new Set(runners.map((r) => Number(r.horse_no)));
    const oddsSorted = Object.entries(oddsMap)
      .filter(([k, o]) => activeNosSet.has(Number(k)) && Number(o) > 1.0)
      .sort((a, b) => Number(a[1]) - Number(b[1]))
      .map(([k]) => Number(k));
    const bkNo = Number(top.horse_no);
    const bkOdd = oddsMap[bkNo] || top.live_win_odds || null;
    const bkPlaOdd = top.live_place_odds || null;
    const mktRank = oddsSorted.includes(bkNo) ? oddsSorted.indexOf(bkNo) + 1 : 99;
    const bMargin = top._nbp - (sec ? sec._nbp : 0);

    const rec = race.recommendations || (race.recommendations = {});
    const bankerInvalidated = Boolean(rec.banker_invalidated || race.needs_review);
    const flags = [];
    if (bankerInvalidated && rec.scratched_banker) {
      flags.push(`原推薦重心膽 #${rec.scratched_banker.horse_no} ${rec.scratched_banker.horse_name} 已退出（需重新審視，勿沿用舊飛）`);
    }
    const starts = Number(top.starts_count ?? (top.last6 || []).length);
    const debutants = Number(race.debutants_count ?? runners.filter((x) => !(x.last6 || []).length).length);
    if (starts < 3) flags.push(`少賽經驗（僅跑${starts}仗）`);
    if (debutants >= 3) flags.push(`同場${debutants}匹初出新馬（未露底混戰）`);
    if (race.surface === "全天候跑道" && top.is_awt_debut) flags.push("首戰泥地無同場地實績");
    const tp = race.track_profile || {};
    const raceWetRisk = Boolean(tp.wet_track_risk ?? tp.has_rain_or_storm_warning);
    if ((tp.wetness_level || 0) >= 2 && top.is_wet_unproven) flags.push("變化地／大雨變數（重心膽未有濕地實績）");
    if (raceWetRisk) flags.push("天文台暴雨／風暴警告生效（臨場場地變數高）");
    if (top.post_win_heavy_weight) flags.push("上仗贏馬後負重磅／大幅加分");
    if (liveEnt >= 0.945) flags.push("實盤混戰（多匹勢均力敵）");
    if (hasOdds && (mktRank > 2 || (bkOdd && bkOdd >= 6.5))) {
      flags.push(bkOdd ? `市場未完全認同（實盤第${mktRank}熱 @${Number(bkOdd).toFixed(1)}倍）` : "市場未確認");
    }

    const marketAgrees = !hasOdds || (mktRank <= 2 && bkOdd && bkOdd < 6.5);
    const baseSafe = !bankerInvalidated && flags.length === 0 && marketAgrees && top._nbp >= 0.20 && bMargin >= 0.04;
    const gate = evaluateBankerOverbetGateJS(top, race, {
      liveOdd: bkOdd,
      liveEv: liveMap[bkNo]?.ev ?? top.live_ev,
      baseSafe,
      bMargin,
      bankerInvalidated,
    });
    if (gate.is_overbet_no_edge) {
      flags.unshift(`防熱膽倒灶：OVERBET_NO_EDGE（${gate.overbet_reasons.join("；")}）`);
    } else if (gate.downgrade_count >= 2) {
      flags.push(`防熱膽倒灶降級（符合${gate.downgrade_count}項：${gate.downgrade_conditions.map((c) => c.label).join("＋")}）`);
    }
    const isSafe = Boolean(gate.is_safe_anchor);
    const conf = Math.max(
      5,
      +(top._nbp * 100 + bMargin * 110 + (1 - liveEnt) * 35 - flags.length * 10 - gate.confidence_penalty - (bankerInvalidated ? 20 : 0)).toFixed(1)
    );
    const newLegsArr = enriched.slice(1, 4);
    const newLegsObjs = newLegsArr.map((x) => ({ horse_no: Number(x.horse_no), horse_name: x.horse_name }));
    const legs = newLegsArr.map((x) => `${x.horse_no} ${x.horse_name}`).join("、");

    // Refresh leg replacement note if any previous legs were scratched
    if (rec.scratched_legs?.length) {
      const prevLegNos = new Set((rec._prev_legs_before_scratch || []).map((x) => Number(x.horse_no)));
      const replacements = newLegsObjs.filter((x) => !prevLegNos.has(x.horse_no));
      rec.replacement_legs = replacements;
      const remStr = rec.scratched_legs.map((x) => `#${x.horse_no} ${x.horse_name}`).join("、");
      rec.legs_replacement_note = replacements.length
        ? `原拖腳 ${remStr} 已退出，已自動剔除並替換為 ${replacements.map((x) => `#${x.horse_no} ${x.horse_name}`).join("、")}`
        : `原拖腳 ${remStr} 已退出，已自動剔除`;
    }

    // Recompute top Quinella / QP from active Harville engine
    const ex = computeExoticPools(race, liveMap);
    rec.quinella_top = (ex.pools.Q || []).slice(0, 4).map((x) => ({
      pair: x.label.replaceAll("#", ""),
      nos: x.nos,
      prob: +x.prob.toFixed(4),
      fair_odds: +(1 / Math.max(x.prob, 0.005)).toFixed(1),
    }));
    rec.qp_top = (ex.pools.PQ || []).slice(0, 4).map((x) => ({
      pair: x.label.replaceAll("#", ""),
      nos: x.nos,
      prob: +x.prob.toFixed(4),
      fair_odds: +(1 / Math.max(x.prob, 0.005)).toFixed(1),
    }));

    const bkObj = {
      horse_no: bkNo,
      horse_name: top.horse_name,
      score: top.score,
      win_prob: top.win_prob,
      place_prob: top.place_prob,
      blended_win_prob: +top._nbp.toFixed(4),
      blended_place_prob: +top._bpp.toFixed(4),
      live_win_odds: bkOdd,
      live_place_odds: bkPlaOdd,
      fair_win_odds: +(1 / Math.max(top._nbp, 0.005)).toFixed(1),
      margin_over_2nd: +((Number(top.score) || 0) - (sec ? (Number(sec.score) || 0) : 0)).toFixed(1),
      starts_count: starts,
      is_safe_anchor: isSafe,
      anchor_risk_flags: flags,
      gate_status: gate.gate_status,
      is_overbet_no_edge: gate.is_overbet_no_edge,
      overbet_reasons: gate.overbet_reasons,
      allow_win_q_banker: gate.allow_win_q_banker,
      recommended_action: gate.recommended_action,
      recommended_play: gate.recommended_play,
      confidence_tier: gate.confidence_tier,
      downgrade_conditions: gate.downgrade_conditions,
      downgrade_codes: gate.downgrade_codes,
      downgrade_count: gate.downgrade_count,
      model_fair_win_odds: gate.model_fair_win_odds,
      needs_review: bankerInvalidated,
    };
    let legsStr = "";
    if (legs) {
      if (bankerInvalidated) {
        legsStr = `⚠️ 需重新審視｜候補 ${bkNo} ${top.horse_name} 膽拖 ${legs}`;
      } else if (gate.gate_status === "OVERBET_NO_EDGE") {
        legsStr = gate.recommended_action === "PQ_BANKER_ONLY"
          ? `⚠️ OVERBET_NO_EDGE｜改作位置Q膽：${bkNo} ${top.horse_name} 位Q拖 ${legs}`
          : `🚫 OVERBET_NO_EDGE｜低水無值博建議跳過（原參考：${bkNo} ${top.horse_name}）`;
      } else if (gate.gate_status === "DOWNGRADED_MULTI_RISK") {
        legsStr = gate.recommended_action === "PQ_BANKER_ONLY"
          ? `⚠️ 多項熱膽風險｜改作位置Q膽：${bkNo} ${top.horse_name} 位Q拖 ${legs}`
          : `⚠️ 多項熱膽風險｜建議輕注或跳過（原參考：${bkNo} ${top.horse_name}）`;
      } else {
        legsStr = `${bkNo} ${top.horse_name} 膽拖 ${legs}`;
      }
    }
    rec.banker = bkObj;
    rec.legs = newLegsObjs;
    rec.banker_legs_str = legsStr;

    rebuilt.push({
      race_no: race.race_no,
      race_name: race.race_name,
      post_time: race.post_time,
      distance: race.distance,
      race_class: race.race_class,
      going: race.going || "",
      pace_type: race.pace?.type || "",
      competitiveness: race.competitiveness || "形勢均勻",
      confidence: conf,
      ...bkObj,
      needs_review: bankerInvalidated,
      banker_invalidated: bankerInvalidated,
      review_alert: rec.review_alert || "",
      legs_replaced: Boolean(rec.legs_replaced),
      legs_replacement_note: rec.legs_replacement_note || "",
      scratched_nos: race.scratched_nos || [],
      legs_str: legsStr,
    });
  }
  rebuilt.sort(
    (a, b) =>
      (a.needs_review ? 1 : 0) - (b.needs_review ? 1 : 0) ||
      (b.is_safe_anchor ? 1 : 0) - (a.is_safe_anchor ? 1 : 0) ||
      (b.allow_win_q_banker !== false ? 1 : 0) - (a.allow_win_q_banker !== false ? 1 : 0) ||
      b.confidence - a.confidence
  );
  RACING_DATA.best_bets = rebuilt;

  const topB = rebuilt[0];
  if (topB) {
    const safePrefix = topB.is_safe_anchor ? "🛡️ " : "⚠️ ";
    const wpShow = topB.blended_win_prob ?? topB.win_prob;
    const ppShow = topB.blended_place_prob ?? topB.place_prob;
    const oddNote = topB.live_win_odds ? ` · 實盤 ${topB.live_win_odds}倍` : "";
    const el1 = document.getElementById("kpi-top-banker");
    const el2 = document.getElementById("kpi-top-banker-sub");
    if (el1) el1.textContent = `${safePrefix}R${topB.race_no} #${topB.horse_no} ${topB.horse_name}`;
    if (el2) el2.textContent = `${topB.is_safe_anchor ? "穩健重心" : "具風險提示"} · 獨贏 ${pct(wpShow)} · 位置 ${pct(ppShow)}${oddNote}`;
  }
  renderBestBets();
}

window.addEventListener("DOMContentLoaded", () => {
  refreshRaceWorkerBadge();
  refreshRaceKeyBadge();
  const hashTab = (window.location.hash || "").replace(/^#/, "").trim();
  const queryTab = new URLSearchParams(window.location.search).get("tab") || "";
  const initTab = queryTab || hashTab;
  if (["card", "best", "leaders", "review", "backtest"].includes(initTab)) {
    switchRaceTab(initTab);
  }
  loadRacingSnapshot();
});
