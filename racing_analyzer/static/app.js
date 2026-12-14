/* HKJC Racing Quant Mobile Dashboard Logic */

let RACING_DATA = null;
let CURRENT_RACE_NO = 1;
// User-entered live HKJC Win odds per race: { [raceNo]: { [horseNo]: odd } }
const LIVE_ODDS_BY_RACE = {};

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

function switchRaceTab(tab) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tab}`);
  });
}

async function loadRacingSnapshot() {
  try {
    const resp = await fetch(`data/racing_snapshot.json?t=${Date.now()}`, { cache: "no-store" });
    if (!resp.ok) throw new Error("無法載入賽馬分析快照 (data/racing_snapshot.json)");
    RACING_DATA = await resp.json();
    renderAll();
  } catch (e) {
    document.getElementById("race-status-pill").textContent = "載入失敗";
    document.getElementById("race-detail-container").innerHTML =
      `<div class="card empty-state">${esc(e.message)}</div>`;
  }
}

async function reloadRacingSnapshot() {
  await loadRacingSnapshot();
  showToast("✅ 已重新讀取最新賽馬排位與模型分析！");
}

function renderAll() {
  if (!RACING_DATA || !RACING_DATA.races?.length) {
    document.getElementById("race-detail-container").innerHTML =
      `<div class="card empty-state">馬會暫未公佈下一次賽馬日排位表（通常於賽前 2 日公佈）。</div>`;
    return;
  }

  const m = RACING_DATA.meeting || {};
  const hs = RACING_DATA.history_summary || {};
  document.getElementById("race-status-pill").textContent = `☁️ 更新：${m.updated_at || "-"}`;
  document.getElementById("kpi-meeting").textContent = `${m.date || "-"} ${m.venue || ""}`;
  document.getElementById("kpi-meeting-sub").textContent = `${m.weekday || ""} · 官方排位表`;
  document.getElementById("kpi-races-n").textContent = `${m.total_races || RACING_DATA.races.length} 場`;
  document.getElementById("kpi-history-sub").textContent = `參考近 ${hs.meetings_analyzed || 0} 次賽日（${hs.total_starts || 0} 匹次）`;

  const topB = RACING_DATA.best_bets?.[0];
  if (topB) {
    document.getElementById("kpi-top-banker").textContent = `R${topB.race_no} #${topB.horse_no} ${topB.horse_name}`;
    document.getElementById("kpi-top-banker-sub").textContent =
      `獨贏 ${pct(topB.win_prob)} · 位置 ${pct(topB.place_prob)} · 評分 ${topB.score}`;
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

  renderRaceDetail(CURRENT_RACE_NO);
  renderBestBets();
  renderLeaderboards();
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
}

function recalcRaceLiveOdds(raceNo) {
  renderRaceDetail(raceNo);
  showToast(`✅ 已以 50/50 市場融合更新第 ${raceNo} 場臨場獨贏 EV%！`);
}

function clearRaceLiveOdds(raceNo) {
  LIVE_ODDS_BY_RACE[raceNo] = {};
  renderRaceDetail(raceNo);
  showToast(`已清除第 ${raceNo} 場自訂賠率`);
}

function computeBlendedMarketForRace(race) {
  const oddsMap = LIVE_ODDS_BY_RACE[race.race_no] || {};
  const runners = race.runners || [];
  // Compute overround if user entered >= 5 horses; otherwise use standard HKJC ~17.5% Win takeout (overround ~1.21)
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
    // 50% Model Win% + 50% De-vigged Market Win%
    const blendedP = 0.50 * r.win_prob + 0.50 * mktProb;
    const ev = blendedP * odd - 1.0;
    const kellyPct = ev > 0 ? Math.min(0.05, (ev / (odd - 1.0)) * 0.25) * 100.0 : 0;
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

function renderRaceDetail(raceNo) {
  const race = RACING_DATA.races.find((r) => r.race_no === raceNo) || RACING_DATA.races[0];
  if (!race) return;

  document.getElementById("kpi-race-pace").textContent = race.pace?.type || "-";
  document.getElementById("kpi-race-pace-sub").textContent = race.pace?.hint || "-";

  const rec = race.recommendations || {};
  const bk = rec.banker;
  const dk = rec.dark_horse;
  const qs = rec.quinella_top || [];
  const liveMap = computeBlendedMarketForRace(race);
  const oddsInputMap = LIVE_ODDS_BY_RACE[race.race_no] || {};

  // Highlight any positive EV live value horses
  const liveValueHorses = Object.entries(liveMap)
    .filter(([, v]) => v.ev > 0.03)
    .sort((a, b) => b[1].ev - a[1].ev);

  const liveBanner = liveValueHorses.length
    ? `<div class="value-banner" style="margin-bottom:14px;">
         <div>
           <b class="text-pos">💎 臨場 50/50 融合值博馬：</b>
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

      const evCell = lv
        ? `<span class="${lv.ev > 0 ? "text-pos" : "text-neg"}">${signedPct(lv.ev, 1)}</span>
           <div class="text-muted" style="font-size:10px;">融合 ${pct(lv.blendedP)}</div>`
        : `<span class="text-muted">-</span>`;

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
          <td>${r.weight}</td>
          <td class="text-muted" style="font-size:12px;">${esc(r.last6_raw || "-")}</td>
          <td><span class="tag tag-slate">${esc(r.style)}</span></td>
          <td class="text-gold"><b>${r.score.toFixed(1)}</b></td>
          <td class="text-pos"><b>${pct(r.win_prob)}</b><div class="text-muted" style="font-size:10px;">公平 ${r.fair_win_odds}</div></td>
          <td style="color:#38bdf8;"><b>${pct(r.place_prob)}</b><div class="text-muted" style="font-size:10px;">公平 ${r.fair_place_odds}</div></td>
          <td>
            <input class="odds-mini" type="number" step="0.1" min="1.1" placeholder="獨贏"
              value="${oddVal}"
              onchange="updateLiveOdd(${race.race_no}, ${r.horse_no}, this.value)" />
          </td>
          <td>${evCell}</td>
        </tr>`;
    })
    .join("");

  document.getElementById("race-detail-container").innerHTML = `
    <div class="card">
      <div class="card-title" style="flex-wrap:wrap;">
        <span>第 ${race.race_no} 場 － ${esc(race.race_name)}（${esc(race.post_time)} HKT）</span>
        <div>
          <span class="league-badge">${esc(race.venue)} · ${esc(race.surface)} ${esc(race.track)}</span>
          <span class="league-badge" style="margin-left:4px;">${race.distance}米 · ${esc(race.race_class)} (${esc(race.rating_band)})</span>
        </div>
      </div>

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
            最強連贏 Top 2：${qs.slice(0, 2).map((q) => `${esc(q.pair)} (${pct(q.prob, 1)})`).join(" ｜ ")}
          </div>
        </div>
      </div>

      <div class="card-title" style="margin-top:6px;">
        <span>📊 全場排位評分與臨場賠率 EV 模擬（輸入馬會獨贏賠率即做 50/50 市場融合）</span>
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
              <th>負磅</th><th>6次近績</th><th>跑法</th><th>評分</th><th>獨贏%</th><th>位置%</th>
              <th>馬會獨贏</th><th>50/50 EV</th>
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
    .map(
      (b, idx) => `
      <div class="fixture-card ${idx < 3 ? "has-value" : ""}">
        <div class="fx-head">
          <div>
            <span class="league-badge">第 ${b.race_no} 場 · ${esc(b.race_name)}</span>
            <span style="margin-left:6px;">${esc(b.post_time)} HKT</span>
          </div>
          <span class="grade-badge ${idx === 0 ? "grade-S" : (idx < 3 ? "grade-A" : "grade-B")}">信心 #${idx + 1}</span>
        </div>
        <div style="display:flex; justify-content:space-between; align-items:center;">
          <div>
            <div style="font-size:18px; font-weight:800; color:var(--gold);">🛡️ #${b.horse_no} ${esc(b.horse_name)}</div>
            <div class="text-muted" style="font-size:12px;">${b.distance}米 · ${esc(b.race_class)} · ${esc(b.pace_type)}</div>
          </div>
          <div style="text-align:right;">
            <div class="text-pos" style="font-size:16px; font-weight:800;">獨贏 ${pct(b.win_prob)}</div>
            <div class="text-muted" style="font-size:12px;">位置 ${pct(b.place_prob)} · 公平 ${b.fair_win_odds}</div>
          </div>
        </div>
        <div class="value-banner neutral">
          <span>🎯 ${esc(b.legs_str)}</span>
          <button type="button" class="btn btn-sm" onclick="selectRace(${b.race_no})">查看全場</button>
        </div>
      </div>`
    )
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

    renderRaceDetail(targetRaceNo);
    if (bar) {
      bar.style.background = "var(--emerald-bg)";
      bar.style.color = "var(--emerald)";
      bar.textContent = `✅ 辨識成功（${model.split("/")[1] || model}）：第 ${targetRaceNo} 場已自動填入 ${count} 匹馬獨贏賠率，並完成 50/50 市場融合 EV% 計算！`;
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

window.addEventListener("DOMContentLoaded", () => {
  refreshRaceKeyBadge();
  loadRacingSnapshot();
});
