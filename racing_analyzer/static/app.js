/* HKJC Racing Quant v2 Mobile Dashboard Logic (10-Factor + Discounted Harville + OCR + Backtest) */

let RACING_DATA = null;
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

function _oddsStorageKey() {
  const dt = RACING_DATA?.meeting?.date || "latest";
  return `hkjc_live_odds_${dt}`;
}

function loadSavedOdds() {
  try {
    const raw = localStorage.getItem(_oddsStorageKey());
    LIVE_ODDS_BY_RACE = raw ? JSON.parse(raw) : {};
  } catch {
    LIVE_ODDS_BY_RACE = {};
  }
}

function persistOdds() {
  try {
    localStorage.setItem(_oddsStorageKey(), JSON.stringify(LIVE_ODDS_BY_RACE));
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
    const autoWin = race.live_odds_meta?.win_odds;
    if (!autoWin) continue;
    if (!LIVE_ODDS_BY_RACE[rno]) LIVE_ODDS_BY_RACE[rno] = {};
    for (const [hnoStr, oddVal] of Object.entries(autoWin)) {
      const hno = Number(hnoStr);
      const odd = Number(oddVal);
      // Only fill if user hasn't already manually overridden or OCR'd this horse
      if (!LIVE_ODDS_BY_RACE[rno][hno] && Number.isFinite(odd) && odd > 1.0) {
        LIVE_ODDS_BY_RACE[rno][hno] = odd;
      }
    }
  }
}

async function loadRacingSnapshot() {
  try {
    const bust = `t=${Date.now()}&r=${Math.random().toString(36).slice(2, 8)}`;
    const resp = await fetch(`data/racing_snapshot.json?${bust}`, {
      cache: "reload",
      headers: { "Cache-Control": "no-cache, no-store, max-age=0", Pragma: "no-cache" },
    });
    if (!resp.ok) throw new Error("無法載入賽馬分析快照 (data/racing_snapshot.json)");
    RACING_DATA = await resp.json();
    loadSavedOdds();
    hydrateAutoLiveOdds();
    renderAll();
  } catch (e) {
    document.getElementById("race-status-pill").textContent = "載入失敗";
    document.getElementById("race-detail-container").innerHTML =
      `<div class="card empty-state">${esc(e.message)}</div>`;
  }
}

async function reloadRacingSnapshot() {
  await loadRacingSnapshot();
  showToast("✅ 已繞過快取重新讀取最新賽馬排位與模型分析！");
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

function renderAll() {
  if (!RACING_DATA || !RACING_DATA.races?.length) {
    document.getElementById("race-detail-container").innerHTML =
      `<div class="card empty-state">馬會暫未公佈下一次賽馬日排位表（通常於賽前 2 日公佈）。</div>`;
    renderBacktest();
    return;
  }

  const m = RACING_DATA.meeting || {};
  const hs = RACING_DATA.history_summary || {};
  document.getElementById("race-status-pill").textContent = `☁️ 更新：${m.updated_at || "-"}`;
  document.getElementById("kpi-meeting").textContent = `${m.date || "-"} ${m.venue || ""}`;
  document.getElementById("kpi-meeting-sub").textContent = `${m.weekday || ""} · 官方排位表`;
  document.getElementById("kpi-races-n").textContent = `${m.total_races || RACING_DATA.races.length} 場`;
  document.getElementById("kpi-history-sub").textContent = `參考近 ${hs.meetings_analyzed || 0} 次賽日（${hs.total_starts || 0} 匹次）`;

  const mCount = hs.meetings_analyzed || 0;
  if (mCount) {
    const jTitle = document.getElementById("jockey-board-title");
    const tTitle = document.getElementById("trainer-board-title");
    if (jTitle) jTitle.textContent = `🏇 騎師近 ${mCount} 次賽馬日戰績榜`;
    if (tTitle) tTitle.textContent = `📋 練馬師近 ${mCount} 次賽馬日戰績榜`;
  }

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
  renderBacktest();
}

function _degreesToCompassZH(deg) {
  if (deg === null || deg === undefined || Number.isNaN(Number(deg))) return "";
  const dirs = ["北風", "東北風", "東風", "東南風", "南風", "西南風", "西風", "西北風"];
  const idx = Math.floor((((Number(deg) % 360) + 360) % 360 + 22.5) / 45) % 8;
  return dirs[idx];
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

  const warnBadges = warns.length
    ? warns.map((x) => `<span class="tag tag-rose">⚠️ ${esc(x.name)}</span>`).join(" ")
    : "";
  const srcText = (wt.sources || []).length ? wt.sources.join(" + ") : "馬會跑道規格庫";
  const noteCls =
    w.has_rain_or_storm_warning || (t.turf_wetness_level || 0) >= 2
      ? "alert"
      : ((t.turf_wetness_level || 0) === 1 ? "wet" : "");
  const noteParts = [spec.bias_summary, t.rain_alert].filter(Boolean);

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

    if (warnRes.status === "fulfilled" && warnRes.value && typeof warnRes.value === "object") {
      const active = [];
      let storm = false;
      for (const [k, v] of Object.entries(warnRes.value)) {
        if (!v || typeof v !== "object" || !v.name || v.actionCode === "CANCEL") continue;
        active.push({ code: v.code || k, name: v.name });
        if (/暴雨|雷暴|熱帶氣旋|風球|季候風/.test(v.name)) storm = true;
      }
      w.active_warnings = active;
      w.has_rain_or_storm_warning = storm;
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

    if (sources.length) {
      wt.sources = sources;
      renderWeatherTrackCard();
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
  const runners = race.runners || [];
  // Compute overround if user entered >= 75% of field; otherwise use standard HKJC ~17.5% Win takeout (overround ~1.21)
  const entered = runners.filter((r) => oddsMap[r.horse_no] > 1.0);
  let overround = 1.21;
  if (entered.length >= Math.max(6, Math.floor(runners.length * 0.75))) {
    const invSum = entered.reduce((acc, r) => acc + 1.0 / oddsMap[r.horse_no], 0);
    if (invSum > 1.0) overround = invSum;
  }

  const out = {};
  for (const r of runners) {
    const odd = oddsMap[r.horse_no];
    if (!odd || odd <= 1.0) continue;
    const mktProb = Math.min(0.85, (1.0 / odd) / overround);
    // 35% Model Win% + 65% De-vigged Market Win%
    const blendedP = MODEL_BLEND_WEIGHT * r.win_prob + (1.0 - MODEL_BLEND_WEIGHT) * mktProb;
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
  const runners = race.runners || [];
  const raw = runners.map((r) => {
    const lv = liveMap[r.horse_no];
    return {
      horse_no: r.horse_no,
      horse_name: r.horse_name,
      p: lv ? lv.blendedP : r.win_prob,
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
               return `<b>#${hno} ${esc(rr?.horse_name)}</b> @${v.odd.toFixed(1)} (EV ${signedPct(v.ev, 1)} | 凱利 ${v.kellyPct.toFixed(1)}%)`;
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

      const evCell = lv
        ? `<span class="${lv.ev > 0 ? "text-pos" : "text-neg"}">${signedPct(lv.ev, 1)}</span>
           <div class="text-muted" style="font-size:10px;">融合 ${pct(lv.blendedP)}</div>`
        : `<span class="text-muted">-</span>`;

      const plaNote = r.live_place_odds
        ? `<div class="text-muted" style="font-size:10px;">位置 @${r.live_place_odds.toFixed(1)}</div>`
        : "";
      return `
        <tr ${lv && lv.ev > 0.03 ? 'style="background:rgba(16,185,129,0.09);"' : ""}>
          <td><span class="rank-badge ${rankCls}">${r.model_rank}</span></td>
          <td><b>${r.horse_no}</b></td>
          <td>
            <b>${esc(r.horse_name)}</b>
            <div style="margin-top:3px;">${tagsHtml}</div>
          </td>
          <td class="${drawTone}"><b>${r.draw}</b></td>
          <td>${esc(r.jockey_raw || r.jockey)}</td>
          <td>${esc(r.trainer)}</td>
          <td>${weightCell}</td>
          <td class="text-muted" style="font-size:12px;">${esc(r.last6_raw || "-")}</td>
          <td><span class="tag tag-slate">${esc(r.style)}</span></td>
          <td class="text-gold"><b>${r.score.toFixed(1)}</b></td>
          <td class="text-pos"><b>${pct(r.win_prob)}</b><div class="text-muted" style="font-size:10px;">公平 ${r.fair_win_odds}</div></td>
          <td style="color:#38bdf8;"><b>${pct(r.place_prob)}</b><div class="text-muted" style="font-size:10px;">公平 ${r.fair_place_odds}</div></td>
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

  const tp = race.track_profile || {};
  const goingBadgeHtml = tp.going_label
    ? `<span class="tag tag-${esc(tp.going_tone || "emerald")}" style="margin-left:4px;">${esc(tp.going_label)}</span>`
    : "";
  const dimsBadgeHtml = tp.width_m
    ? `<span class="league-badge" style="margin-left:4px;">闊 ${tp.width_m}m · 直路 ${tp.straight_m}m</span>`
    : "";
  const raceTrackBarCls =
    tp.has_rain_or_storm_warning || (tp.wetness_level || 0) >= 2
      ? "alert"
      : ((tp.wetness_level || 0) === 1 ? "wet" : "");
  const raceTrackNoteHtml = tp.bias_note
    ? `<div class="track-note-bar ${raceTrackBarCls}" style="margin-top:0; margin-bottom:14px;">
         <b>🌿 本場賽道與場地提示：</b>${esc(tp.bias_note)}
         ${tp.penetrometer != null ? ` ｜ <b>度地儀 ${Number(tp.penetrometer).toFixed(2)}</b>` : ""}
         ${tp.clegg_hammer != null ? ` ｜ <b>泥地硬度 ${Number(tp.clegg_hammer).toFixed(1)}</b>` : ""}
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
        </div>
      </div>

      ${raceTrackNoteHtml}
      ${liveBanner}

      <div class="rec-grid">
        <div class="rec-card banker">
          <div class="kpi-label">🛡️ 本場重心穩膽 (Model #1)</div>
          <div style="font-size:18px; font-weight:800; color:var(--gold); margin:4px 0;">
            ${bk ? `#${bk.horse_no} ${esc(bk.horse_name)}` : "-"}
          </div>
          <div class="text-muted" style="font-size:12px;">
            ${bk ? `評分 ${bk.score}（領先次名 +${bk.margin_over_2nd}）｜ 獨贏 ${pct(bk.win_prob)}（公平 ${bk.fair_win_odds}）｜ 位置 ${pct(bk.place_prob)}` : ""}
          </div>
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
  const list = RACING_DATA.best_bets || [];
  if (!list.length) {
    box.innerHTML = `<div class="card empty-state">暫無重心場次。</div>`;
    return;
  }
  box.innerHTML = list
    .map((b, idx) => {
      const isSafe = Boolean(b.is_safe_anchor);
      const flags = b.anchor_risk_flags || [];
      const wpShow = b.blended_win_prob ?? b.win_prob;
      const ppShow = b.blended_place_prob ?? b.place_prob;
      const wpLabel = b.blended_win_prob != null ? "35/65融合獨贏" : "模型獨贏";
      const liveOddsLine = b.live_win_odds
        ? ` · 實盤獨贏 <b>${Number(b.live_win_odds).toFixed(1)}</b>${b.live_place_odds ? ` / 位 ${Number(b.live_place_odds).toFixed(1)}` : ""}`
        : "";
      const safetyBadge = isSafe
        ? `<span class="tag tag-emerald">🛡️ 穩健重心（已過風控）</span>`
        : `<span class="tag tag-rose">⚠️ 具變數（宜輕注／勿重手）</span>`;
      const flagsHtml = flags.length
        ? `<div class="tags-row" style="margin-top:2px;">${flags.map((f) => `<span class="tag tag-amber">⚠️ ${esc(f)}</span>`).join("")}</div>`
        : "";
      return `
      <div class="fixture-card ${isSafe ? "has-value" : ""}">
        <div class="fx-head">
          <div style="display:flex; align-items:center; gap:5px; flex-wrap:wrap;">
            <span class="league-badge">第 ${b.race_no} 場 · ${esc(b.race_name)}</span>
            <span>${esc(b.post_time)} HKT</span>
            ${compBadgeHtml(b.competitiveness)}
          </div>
          <span class="grade-badge ${isSafe && idx === 0 ? "grade-S" : (isSafe ? "grade-A" : "grade-C")}">${isSafe ? `穩膽 #${idx + 1}` : `參考 #${idx + 1}`}</span>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
          <div>
            <div style="font-size:17px; font-weight:800; color:${isSafe ? "var(--gold)" : "var(--text)"};">${isSafe ? "🛡️" : "⚠️"} #${b.horse_no} ${esc(b.horse_name)}</div>
            <div class="text-muted" style="font-size:11.5px;">${b.distance}米 · ${esc(b.race_class)}${b.going ? ` · ${esc(b.going)}` : ""} · ${esc(b.pace_type)}${liveOddsLine}</div>
            <div style="margin-top:4px;">${safetyBadge}</div>
          </div>
          <div style="text-align:right;">
            <div class="text-pos" style="font-size:15px; font-weight:800;">${wpLabel} ${pct(wpShow)}</div>
            <div class="text-muted" style="font-size:11.5px;">位置 ${pct(ppShow)} · 公平 ${b.fair_win_odds}</div>
          </div>
        </div>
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
  let sellStatus = "";

  for (const pool of meetings[0]?.pmPools || []) {
    const ot = String(pool?.oddsType || "").toUpperCase();
    if (ot !== "WIN" && ot !== "PLA") continue;
    if (pool.sellStatus) sellStatus = String(pool.sellStatus);
    for (const node of pool.oddsNodes || []) {
      const hno = Number(String(node?.combString || "").replace(/^0+/, ""));
      const odd = Number(node?.oddsValue);
      if (!Number.isInteger(hno) || hno < 1 || !Number.isFinite(odd) || odd <= 1.0) continue;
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
  return {
    available: Object.keys(winOdds).length >= 2,
    sellStatus,
    winOdds,
    placeOdds,
    hotFavs,
    oddsDrops,
  };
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
    bar.textContent = `⚡ 正透過 Cloudflare Worker 抓取 ${dateStr} ${m.venue || venueCode} 全部 ${RACING_DATA.races.length} 場馬會實盤獨贏／位置賠率...`;
  }

  try {
    const races = RACING_DATA.races;
    let openRaces = 0;

    // Fetch in polite batches of 3 races concurrently (~1.5-2s total)
    for (let i = 0; i < races.length; i += 3) {
      const slice = races.slice(i, i + 3);
      const batchRes = await Promise.all(
        slice.map(async (race) => {
          const resp = await fetch(workerUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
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
          const json = await resp.json();
          if (json?.errors?.length) {
            throw new Error(json.errors[0]?.message || "HKJC GraphQL error");
          }
          return { race, parsed: parseHkjcRacingPmPoolsJS(json) };
        })
      );

      for (const { race, parsed } of batchRes) {
        if (!parsed.available) continue;
        openRaces++;
        const rno = race.race_no;
        if (!LIVE_ODDS_BY_RACE[rno]) LIVE_ODDS_BY_RACE[rno] = {};
        for (const [hnoStr, wOdd] of Object.entries(parsed.winOdds)) {
          LIVE_ODDS_BY_RACE[rno][Number(hnoStr)] = wOdd;
        }
        race.live_odds_meta = {
          available: true,
          sell_status: parsed.sellStatus,
          win_odds: parsed.winOdds,
          place_odds: parsed.placeOdds,
        };
        for (const runner of race.runners || []) {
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

    persistOdds();
    if (openRaces > 0) {
      recomputeBestBetsWithLiveOddsJS();
    }
    renderRaceDetail(CURRENT_RACE_NO);

    if (openRaces > 0) {
      if (bar) {
        bar.style.background = "var(--emerald-bg)";
        bar.style.color = "var(--emerald)";
        bar.textContent = `✅ 馬會實盤更新成功：已即時抓齊 ${openRaces}/${races.length} 場獨贏與位置賠率，並完成 35/65 融合 EV% 與全彩池重算！`;
      }
      showToast(`✅ 已即時抓齊 ${openRaces} 場馬會實盤賠率！`);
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

function recomputeBestBetsWithLiveOddsJS() {
  if (!RACING_DATA?.races?.length) return;
  const rebuilt = [];
  for (const race of RACING_DATA.races) {
    const runners = race.runners || [];
    if (!runners.length) continue;
    const oddsMap = LIVE_ODDS_BY_RACE[race.race_no] || {};
    const liveMap = computeBlendedMarketForRace(race);
    const hasOdds = Object.keys(liveMap).length >= 2;

    const rawBp = runners.map((r) => (liveMap[r.horse_no]?.blendedP ?? r.win_prob ?? 0.05));
    const bpSum = rawBp.reduce((a, b) => a + b, 0) || 1;
    const normBp = rawBp.map((p) => p / bpSum);
    const liveEnt =
      normBp.length > 1
        ? -normBp.reduce((acc, p) => acc + p * Math.log(Math.max(p, 1e-12)), 0) / Math.log(normBp.length)
        : 0;

    const enriched = runners.map((r, i) => ({ ...r, _nbp: normBp[i] }));
    enriched.sort((a, b) => b._nbp - a._nbp);
    const top = enriched[0];
    const sec = enriched[1];

    const oddsSorted = Object.entries(oddsMap)
      .filter(([, o]) => Number(o) > 1.0)
      .sort((a, b) => Number(a[1]) - Number(b[1]))
      .map(([k]) => Number(k));
    const bkNo = Number(top.horse_no);
    const bkOdd = oddsMap[bkNo] || top.live_win_odds || null;
    const bkPlaOdd = top.live_place_odds || null;
    const mktRank = oddsSorted.includes(bkNo) ? oddsSorted.indexOf(bkNo) + 1 : 99;
    const bMargin = top._nbp - (sec ? sec._nbp : 0);

    const flags = [];
    const starts = Number(top.starts_count ?? (top.last6 || []).length);
    const debutants = Number(race.debutants_count ?? runners.filter((x) => !(x.last6 || []).length).length);
    if (starts < 3) flags.push(`少賽經驗（僅跑${starts}仗）`);
    if (debutants >= 3) flags.push(`同場${debutants}匹初出新馬（未露底混戰）`);
    if (race.surface === "全天候跑道" && top.is_awt_debut) flags.push("首戰泥地無同場地實績");
    const tp = race.track_profile || {};
    if ((tp.wetness_level || 0) >= 2 && top.is_wet_unproven) flags.push("變化地／大雨變數（重心膽未有濕地實績）");
    if (tp.has_rain_or_storm_warning) flags.push("天文台暴雨／風暴警告生效（臨場場地變數高）");
    if (top.post_win_heavy_weight) flags.push("上仗贏馬後負重磅／大幅加分");
    if (liveEnt >= 0.945) flags.push("實盤混戰（多匹勢均力敵）");
    if (hasOdds && (mktRank > 2 || (bkOdd && bkOdd >= 6.5))) {
      flags.push(bkOdd ? `市場未完全認同（實盤第${mktRank}熱 @${Number(bkOdd).toFixed(1)}倍）` : "市場未確認");
    }

    const marketAgrees = !hasOdds || (mktRank <= 2 && bkOdd && bkOdd < 6.5);
    const isSafe = flags.length === 0 && marketAgrees && top._nbp >= 0.20 && bMargin >= 0.04;
    const conf = Math.max(5, +(top._nbp * 100 + bMargin * 110 + (1 - liveEnt) * 35 - flags.length * 10).toFixed(1));
    const legs = enriched.slice(1, 4).map((x) => `${x.horse_no} ${x.horse_name}`).join("、");

    const bkObj = {
      horse_no: bkNo,
      horse_name: top.horse_name,
      score: top.score,
      win_prob: top.win_prob,
      place_prob: top.place_prob,
      blended_win_prob: +top._nbp.toFixed(4),
      blended_place_prob: top.blended_place_prob ?? top.place_prob,
      live_win_odds: bkOdd,
      live_place_odds: bkPlaOdd,
      fair_win_odds: +(1 / Math.max(top._nbp, 0.005)).toFixed(1),
      margin_over_2nd: +(top.score - (sec ? sec.score : 0)).toFixed(1),
      starts_count: starts,
      is_safe_anchor: isSafe,
      anchor_risk_flags: flags,
    };
    if (race.recommendations) {
      race.recommendations.banker = bkObj;
      race.recommendations.banker_legs_str = `${bkNo} ${top.horse_name} 膽拖 ${legs}`;
    }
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
      legs_str: `${bkNo} ${top.horse_name} 膽拖 ${legs}`,
    });
  }
  rebuilt.sort((a, b) => (b.is_safe_anchor ? 1 : 0) - (a.is_safe_anchor ? 1 : 0) || b.confidence - a.confidence);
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
  loadRacingSnapshot();
});
