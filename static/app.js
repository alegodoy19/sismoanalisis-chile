const API = "";
const state = {
  stations: [],
  selected: new Set(),
  analyses: [],
  picks: new Map(),
  activePhase: "P",
  solution: null,
  map: null,
  stationLayer: null,
  solutionLayer: null,
  monitor: {
    running: false,
    inFlight: false,
    timer: null,
    startedAt: null,
    cycles: 0,
    failedCycles: 0,
    picks: [],
    events: [],
    attemptedBundles: new Set(),
    lastStationRows: [],
  },
};

const $ = (id) => document.getElementById(id);
const stationId = (s) => `${s.network}.${s.station}`;
const escapeHtml = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.classList.add("show");
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => el.classList.remove("show"), 3400);
}
function setStatus(id, message, kind = "") {
  const el = $(id);
  el.textContent = message;
  el.className = `inline-status ${kind}`.trim();
}
function isoNow(offsetSeconds = 0) {
  return new Date(Date.now() + offsetSeconds * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
}
function setDefaultTimes() {
  $("endTime").value = isoNow(-10);
  $("startTime").value = isoNow(-10 * 60);
}
function updateClock() {
  $("utcClock").textContent = new Date().toISOString().slice(11, 19);
}

async function checkHealth() {
  const badge = $("connectionBadge");
  try {
    const r = await fetch(`${API}/api/health`, { cache: "no-store" });
    if (!r.ok) throw new Error("Servidor web no disponible");
    const data = await r.json();
    if (data.csnConnected) {
      badge.className = "connection-badge online";
      badge.querySelector("span").textContent = "CSN · servicios FDSN activos";
      setStatus("stationSearchStatus", "Servidor CSN accesible. Inventario y descarga se consultarán en cada operación.", "success");
    } else {
      badge.className = "connection-badge offline";
      badge.querySelector("span").textContent = "CSN · sin conexión verificada";
      const failed = Object.entries(data.services || {}).filter(([,v]) => !v.ok).map(([k,v]) => `${k}: ${v.error || "sin respuesta"}`).join(" · ");
      setStatus("stationSearchStatus", `La aplicación local funciona, pero no pudo verificar los servicios del CSN. ${failed}`, "error");
    }
    $("waveformSource").textContent = "Fuente: CSN · FDSN Dataselect · UTC";
    return data;
  } catch (error) {
    badge.className = "connection-badge offline";
    badge.querySelector("span").textContent = "Servidor web desconectado";
    setStatus("stationSearchStatus", "No se pudo conectar con el servidor web de análisis. Comprueba que el sitio esté publicado y vuelve a intentarlo.", "error");
  }
}

function renderStationList() {
  const list = $("stationList");
  $("stationCount").textContent = state.stations.length;
  $("selectedCount").textContent = `${state.selected.size} seleccionadas`;
  if (!state.stations.length) {
    list.className = "station-list empty-list";
    list.innerHTML = '<div class="empty-state"><span class="empty-glyph">⌁</span><p>No hay estaciones para mostrar.</p></div>';
    updateAnalyzeEnabled();
    return;
  }
  list.className = "station-list";
  list.innerHTML = state.stations.map((s) => {
    const id = stationId(s);
    const selected = state.selected.has(id);
    const channels = s.channels.map(c => `<span class="channel-tag">${escapeHtml(c.channel)}</span>`).join("");
    return `<label class="station-item ${selected ? "selected" : ""}">
      <input type="checkbox" data-station-id="${escapeHtml(id)}" ${selected ? "checked" : ""} ${state.monitor.running || state.monitor.inFlight ? "disabled" : ""}>
      <div><div class="station-code">${escapeHtml(s.network)}.${escapeHtml(s.station)}</div>
      <div class="station-meta">${Number(s.latitude).toFixed(3)}°, ${Number(s.longitude).toFixed(3)}° · ${s.channels.length} canales</div>
      <div class="channel-tags">${channels}</div></div>
      <div class="station-coords">${s.channels.some(c => c.response) ? "RESP ✓" : "RESP —"}</div>
    </label>`;
  }).join("");
  list.querySelectorAll("input[data-station-id]").forEach((input) => {
    input.addEventListener("change", () => {
      const id = input.dataset.stationId;
      if (input.checked && state.selected.size >= 12) {
        input.checked = false;
        toast("El límite por análisis es de 12 estaciones.");
        return;
      }
      if (input.checked) state.selected.add(id); else state.selected.delete(id);
      renderStationList();
      renderMap();
    });
  });
  updateAnalyzeEnabled();
}

function updateAnalyzeEnabled() {
  $("analyzeButton").disabled = state.selected.size === 0;
  updateMonitorAvailability();
}

async function searchStations() {
  if (state.monitor.running || state.monitor.inFlight) {
    toast("Detén y espera a que termine el ciclo actual antes de cambiar el inventario.");
    return;
  }
  const button = $("searchStations");
  button.disabled = true;
  button.innerHTML = '<span class="button-icon">◌</span> Consultando inventario…';
  setStatus("stationSearchStatus", "Consultando FDSN Station del CSN…");
  state.stations = [];
  state.selected.clear();
  renderStationList();
  const params = new URLSearchParams({
    minlatitude: $("minLat").value,
    maxlatitude: $("maxLat").value,
    minlongitude: $("minLon").value,
    maxlongitude: $("maxLon").value,
    channel: $("channelFamily").value,
    network: $("networkCode").value.trim() || "*",
  });
  try {
    const response = await fetch(`${API}/api/stations?${params.toString()}`, { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "No se pudo consultar el inventario.");
    state.stations = data.stations || [];
    renderStationList();
    renderMap();
    setStatus("stationSearchStatus", `${state.stations.length} estaciones con canales ${data.channelFamily} devueltas por el CSN.`, "success");
    if (!state.stations.length) toast("No se encontraron estaciones con esos filtros.");
  } catch (error) {
    setStatus("stationSearchStatus", error.message, "error");
    toast(error.message);
  } finally {
    button.disabled = false;
    button.innerHTML = '<span class="button-icon">⌕</span> Buscar estaciones <span class="button-arrow">→</span>';
  }
}

function selectedStationsForRequest() {
  return state.stations.filter(s => state.selected.has(stationId(s))).map(s => ({
    network: s.network,
    station: s.station,
    latitude: s.latitude,
    longitude: s.longitude,
    elevation: s.elevation || 0,
    channels: s.channels.map(c => ({ channel: c.channel, location: c.location || "", sampleRate: c.sampleRate })),
  }));
}

function toIsoMillis(value) {
  if (!value) return null;
  const raw = String(value).trim();
  if (!/(Z|[+-]\d{2}:?\d{2})$/i.test(raw)) return null;
  const date = new Date(raw);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}

async function analyzeSignals() {
  if (state.monitor.running || state.monitor.inFlight) {
    toast("Detén y espera a que termine el monitoreo antes de iniciar un análisis manual.");
    return;
  }
  const selected = selectedStationsForRequest();
  if (!selected.length) return;
  const start = toIsoMillis($("startTime").value);
  const end = toIsoMillis($("endTime").value);
  if (!start || !end) return toast("Revisa las fechas: usa ISO UTC, por ejemplo 2026-12-06T20:15:00Z.");
  if (new Date(end) <= new Date(start)) return toast("El fin debe ser posterior al inicio.");
  const button = $("analyzeButton");
  button.disabled = true;
  button.innerHTML = '<span class="button-icon">◌</span> Descargando MiniSEED…';
  setStatus("analysisStatus", `Solicitando registros para ${selected.length} estaciones. No cierres esta ventana…`);
  $("waveformArea").innerHTML = '<div class="empty-wave"><div class="wave-symbol">◌</div><h3>Procesando señales</h3><p>Descargando MiniSEED y consultando respuestas instrumentales del CSN.</p></div>';
  state.analyses = [];
  state.picks.clear();
  state.solution = null;
  hideSolution();
  $("residualPanel").classList.add("hidden");
  try {
    const response = await fetch(`${API}/api/analyze`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        start, end, stations: selected,
        filterLow: Number($("filterLow").value),
        filterHigh: Number($("filterHigh").value),
      }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "El análisis no pudo completarse.");
    state.analyses = data.stations || [];
    for (const station of state.analyses) {
      const id = stationId(station);
      state.picks.set(id, { p: null, s: null });
      for (const pick of station.picks || []) {
        state.picks.get(id)[pick.phase.toLowerCase()] = { ...pick, confirmed: false, network: station.network, station: station.station, latitude: station.latitude, longitude: station.longitude, elevation: station.elevation || 0 };
      }
    }
    renderWaveforms();
    renderPicks();
    renderMap();
    const good = data.successfulStations || 0;
    const failed = (data.requestedStations || 0) - good;
    setStatus("analysisStatus", `${good}/${data.requestedStations} estaciones procesadas${failed ? ` · ${failed} con error (revisar tarjetas)` : ""}. ${data.note || ""}`, good ? "success" : "error");
    if (!good) toast("No se pudieron procesar datos de las estaciones seleccionadas.");
  } catch (error) {
    $("waveformArea").innerHTML = '<div class="empty-wave"><div class="wave-symbol">!</div><h3>No se pudo cargar el registro</h3><p>Revisa la ventana UTC, los canales o la disponibilidad del servicio FDSN del CSN.</p></div>';
    setStatus("analysisStatus", error.message, "error");
    toast(error.message);
  } finally {
    button.disabled = state.selected.size === 0;
    button.innerHTML = '<span class="button-icon">⌁</span> Descargar y analizar <span class="button-arrow">→</span>';
    updateLocateEnabled();
  }
}

function fmtTime(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toISOString().replace("T", " ").replace("Z", " UTC").slice(0, 23) + " UTC";
}

function renderWaveforms() {
  const area = $("waveformArea");
  const usable = state.analyses.filter(s => s.traces && s.traces.length);
  const traces = usable.reduce((sum, s) => sum + s.traces.length, 0);
  $("traceCounter").textContent = `${traces} trazas`;
  const calibrated = usable.length > 0 && usable.every(s => s.responseRemoved);
  $("unitBadge").textContent = usable.length ? (calibrated ? "VELOCIDAD · M/S" : "CUENTAS / M/S") : "SIN TRAZAS";
  if (!state.analyses.length) {
    area.innerHTML = '<div class="empty-wave"><div class="wave-symbol">∿</div><h3>Sin señales cargadas</h3><p>Busca estaciones, selecciona las que quieras analizar y descarga una ventana MiniSEED desde el CSN.</p></div>';
    return;
  }
  area.innerHTML = state.analyses.map((station) => {
    const id = stationId(station);
    if (station.status !== "ok") return `<div class="trace-card"><div class="trace-head"><strong>${escapeHtml(id)}</strong><span class="residual-bad">${escapeHtml(station.error || "Sin trazas")}</span></div></div>`;
    const traceHtml = station.traces.map((trace, i) => `<div class="trace-row" title="${escapeHtml(trace.responseError || (trace.responseRemoved ? "Respuesta instrumental eliminada: m/s" : "Señal en cuentas instrumentales"))}"><span class="trace-comp">${escapeHtml(trace.channel)} · ${escapeHtml(trace.units)}</span><canvas class="wave-canvas" data-station-id="${escapeHtml(id)}" data-trace-index="${i}" aria-label="Traza ${escapeHtml(trace.channel)}"></canvas><div class="trace-axis"><span>${escapeHtml(fmtTime(trace.start))}</span><span>${Number(trace.sampleRate).toFixed(1)} Hz · ${trace.npts.toLocaleString("es-CL")} muestras</span><span>${escapeHtml(fmtTime(trace.end))}</span></div></div>`).join("");
    const allPhysical = station.traces.every(t => t.units === "m/s");
    const anyPhysical = station.traces.some(t => t.units === "m/s");
    const responseLabel = allPhysical ? "RESPUESTA INSTRUMENTAL ELIMINADA" : anyPhysical ? "RESPUESTA PARCIAL · UNIDAD POR CANAL" : "UNIDAD ORIGINAL: CUENTAS";
    return `<article class="trace-card"><div class="trace-head"><strong>${escapeHtml(id)}</strong><span>${responseLabel}</span></div><div class="trace-grid">${traceHtml}</div></article>`;
  }).join("");
  area.querySelectorAll("canvas.wave-canvas").forEach((canvas) => {
    const s = state.analyses.find(x => stationId(x) === canvas.dataset.stationId);
    const tr = s?.traces?.[Number(canvas.dataset.traceIndex)];
    if (!s || !tr) return;
    drawTrace(canvas, tr, s);
    canvas.addEventListener("click", (event) => placeManualPick(event, canvas, tr, s));
  });
}

function drawTrace(canvas, trace, station) {
  const rect = canvas.getBoundingClientRect();
  const dpr = Math.max(1, window.devicePixelRatio || 1);
  const width = Math.max(260, rect.width || 800);
  const height = 76;
  canvas.width = Math.floor(width * dpr);
  canvas.height = Math.floor(height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);
  ctx.strokeStyle = "#edf1f2";
  ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(0, height/2); ctx.lineTo(width, height/2); ctx.stroke();
  for (let i=1;i<5;i++) { const x=width*i/5; ctx.beginPath();ctx.moveTo(x,8);ctx.lineTo(x,height-5);ctx.stroke(); }
  const samples = trace.samples || [];
  if (!samples.length) return;
  let maxAbs = 0;
  for (const v of samples) maxAbs = Math.max(maxAbs, Math.abs(v));
  if (!maxAbs) maxAbs = 1;
  const channel = trace.channel.slice(-1).toUpperCase();
  const color = channel === "Z" ? "#0b8886" : (channel === "N" || channel === "1") ? "#d18a4a" : "#597caa";
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.15;
  ctx.beginPath();
  const usableH = 27;
  samples.forEach((v, i) => {
    const x = 4 + (width - 8) * i / Math.max(1, samples.length - 1);
    const y = height/2 - (Number(v)/maxAbs) * usableH;
    if (i === 0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
  });
  ctx.stroke();
  const id = stationId(station);
  const picks = state.picks.get(id) || {};
  const start = new Date(trace.start).getTime();
  const end = new Date(trace.end).getTime();
  ["p","s"].forEach((phase) => {
    const pick = picks[phase];
    if (!pick?.time || !Number.isFinite(start) || !Number.isFinite(end) || end <= start) return;
    const t = new Date(pick.time).getTime();
    if (t < start || t > end) return;
    const x = 4 + (width - 8) * (t - start) / (end - start);
    ctx.strokeStyle = phase === "p" ? "#087f83" : "#d18a4a";
    ctx.globalAlpha = pick.confirmed ? 1 : 0.55;
    ctx.setLineDash(pick.confirmed ? [] : [4,3]);
    ctx.beginPath(); ctx.moveTo(x,5); ctx.lineTo(x,height-5); ctx.stroke();
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
    ctx.fillStyle = phase === "p" ? "#087f83" : "#a8672e";
    ctx.font = "600 9px IBM Plex Mono";
    ctx.fillText(phase.toUpperCase(), Math.min(width-14, x+3), 14);
  });
}

function placeManualPick(event, canvas, trace, station) {
  const rect = canvas.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
  const start = new Date(trace.start).getTime();
  const end = new Date(trace.end).getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return;
  const time = new Date(start + ratio * (end - start)).toISOString();
  const id = stationId(station);
  if (!state.picks.has(id)) state.picks.set(id, {p:null,s:null});
  const old = state.picks.get(id)[state.activePhase.toLowerCase()];
  state.picks.get(id)[state.activePhase.toLowerCase()] = {
    network: station.network, station: station.station,
    latitude: station.latitude, longitude: station.longitude, elevation: station.elevation || 0,
    phase: state.activePhase, time, score: null, source: "manual", confirmed: true,
    method: `Marca manual en ${trace.channel}`, channel: trace.channel,
  };
  renderPicks();
  renderWaveforms();
  toast(`${state.activePhase} ${old ? "actualizada" : "marcada"} · ${id}`);
}

function renderPicks() {
  const body = $("picksBody");
  const rows = [];
  for (const station of state.analyses) {
    const id = stationId(station);
    const entry = state.picks.get(id) || {p:null,s:null};
    if (!entry.p && !entry.s && station.status !== "ok") continue;
    const phaseCell = (pick, key) => `<div class="pick-edit-cell">
      <input type="text" spellcheck="false" data-pick="${key}" placeholder="Sin marca ${key.toUpperCase()}" value="${escapeHtml(pick?.time || "")}" aria-label="Tiempo de fase ${key.toUpperCase()} ${escapeHtml(id)}">
      <label class="pick-confirm"><input type="checkbox" data-confirm="${key}" ${pick?.confirmed ? "checked" : ""} ${pick?.time ? "" : "disabled"}> Validar</label>
      ${pick?.source === "auto" ? `<small class="pick-score">STA/LTA ${Number(pick.score || 0).toFixed(2)} · pendiente de revisión</small>` : ""}
    </div>`;
    const sources = [entry.p, entry.s].filter(p => p?.time).map(p => p.source === "auto" ? (p.confirmed ? "AUTO VALIDADA" : "AUTO PENDIENTE") : "MANUAL");
    rows.push(`<tr data-id="${escapeHtml(id)}"><td>${escapeHtml(id)}</td>
      <td>${phaseCell(entry.p,"p")}</td><td>${phaseCell(entry.s,"s")}</td>
      <td>${sources.length ? [...new Set(sources)].join(" / ") : "—"}</td>
      <td><button class="button outline small" data-clear="${escapeHtml(id)}">Limpiar</button></td></tr>`);
  }
  body.innerHTML = rows.length ? rows.join("") : '<tr><td colspan="5" class="table-empty">Todavía no hay fases propuestas.</td></tr>';
  body.querySelectorAll("input[data-pick]").forEach((input) => {
    input.addEventListener("change", () => {
      const row = input.closest("tr");
      const id = row.dataset.id;
      const key = input.dataset.pick;
      if (!state.picks.has(id)) state.picks.set(id, {p:null,s:null});
      const raw = input.value.trim();
      if (!raw) {
        state.picks.get(id)[key] = null;
      } else {
        const normalized = toIsoMillis(raw);
        if (!normalized) { toast("Fecha inválida. Usa ISO UTC, por ejemplo 2026-12-06T20:15:00Z."); return; }
        const station = state.analyses.find(x => stationId(x) === id);
        state.picks.get(id)[key] = {
          network: station.network, station: station.station, latitude: station.latitude,
          longitude: station.longitude, elevation: station.elevation || 0,
          phase: key.toUpperCase(), time: normalized, source: "manual", confirmed: true, method: "Revisión manual",
        };
      }
      renderPicks(); renderWaveforms();
    });
  });
  body.querySelectorAll("input[data-confirm]").forEach((input) => {
    input.addEventListener("change", () => {
      const row = input.closest("tr");
      const id = row.dataset.id;
      const key = input.dataset.confirm;
      const pick = state.picks.get(id)?.[key];
      if (!pick?.time) return;
      pick.confirmed = input.checked;
      if (input.checked && pick.source === "auto") pick.confirmedBy = "usuario";
      renderPicks();
    });
  });
  body.querySelectorAll("button[data-clear]").forEach((btn) => btn.addEventListener("click", () => {
    state.picks.set(btn.dataset.clear, {p:null,s:null});
    renderPicks(); renderWaveforms();
  }));
  const all = collectAllPicks().length;
  const confirmed = collectPicks().length;
  $("pickCount").textContent = `${confirmed} validadas / ${all} propuestas`;
  updateLocateEnabled();
}

function collectAllPicks() {
  const out = [];
  for (const entry of state.picks.values()) {
    if (entry.p?.time) out.push(entry.p);
    if (entry.s?.time) out.push(entry.s);
  }
  return out;
}
function collectPicks() {
  return collectAllPicks().filter(p => p.confirmed === true);
}
function updateLocateEnabled() {
  const picks = collectPicks();
  const stations = new Set(picks.map(p => `${p.network}.${p.station}`));
  $("locateButton").disabled = picks.length < 4 || stations.size < 3;
}

function selectPhase(phase) {
  state.activePhase = phase;
  $("pickP").classList.toggle("active-p", phase === "P");
  $("pickS").classList.toggle("active-s", phase === "S");
}

async function calculateLocation() {
  const picks = collectPicks();
  if (picks.length < 4) return toast("Faltan llegadas revisadas: se requieren al menos 4.");
  const button = $("locateButton");
  button.disabled = true;
  button.textContent = "Calculando inversión…";
  setStatus("locateStatus", "Resolviendo tiempos de viaje con TauP e inversión no lineal…");
  try {
    const response = await fetch(`${API}/api/locate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ picks, model: $("velocityModel").value }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "No se pudo resolver el hipocentro.");
    state.solution = data;
    renderSolution(data);
    renderMap();
    setStatus("locateStatus", data.warning || "Solución calculada; revisa los residuales y la geometría de estaciones.", "success");
    toast("Solución preliminar calculada.");
  } catch (error) {
    setStatus("locateStatus", error.message, "error");
    toast(error.message);
  } finally {
    button.disabled = false;
    button.innerHTML = 'Calcular hipocentro <span>→</span>';
    updateLocateEnabled();
  }
}

function hideSolution() {
  $("solutionEmpty").classList.remove("hidden");
  $("solutionValues").classList.add("hidden");
}
function renderSolution(data, options = {}) {
  $("solutionEmpty").classList.add("hidden");
  $("solutionValues").classList.remove("hidden");
  $("solutionCoords").textContent = `${Number(data.latitude).toFixed(4)}° / ${Number(data.longitude).toFixed(4)}°`;
  $("solutionDepth").textContent = `${Number(data.depthKm).toFixed(1)} km`;
  $("solutionOrigin").textContent = fmtTime(data.originTime);
  $("qualityLabel").textContent = data.quality;
  $("rmsValue").textContent = `RMS ${Number(data.rmsSeconds).toFixed(3)} s`;
  $("gapValue").textContent = `GAP ${Number(data.azimuthalGapDeg).toFixed(0)}°`;
  if (data.uncertainty) {
    $("uncertaintyLine").textContent = `Incertidumbre indicativa (1σ): ±${data.uncertainty.horizontalKm} km horizontal · ±${data.uncertainty.depthKm} km profundidad · ±${data.uncertainty.originSeconds} s origen`;
  } else {
    $("uncertaintyLine").textContent = "Incertidumbre no reportada: geometría/rango de la inversión insuficiente o mal condicionada.";
  }
  const depthNote = data.depthAtSearchBoundary ? " · profundidad en límite de búsqueda: ampliar/revisar" : "";
  $("solutionSummary").textContent = `${data.usedStations} estaciones · ${data.usedPicks} llegadas (${data.picksP} P / ${data.picksS} S) · condición numérica ${data.conditionNumber ?? "no disponible"}${depthNote}`;
  renderMap();
  const stationGeo = new Map((data.stationGeometry || []).map(s => [`${s.network}.${s.station}`, s]));
  const body = $("residualBody");
  body.innerHTML = (data.residuals || []).map(r => {
    const station = `${r.network}.${r.station}`;
    const geo = stationGeo.get(station);
    const residualClass = r.flag === "revisar" ? "residual-bad" : "residual-good";
    return `<tr><td>${escapeHtml(station)}</td><td>${escapeHtml(r.phase)}</td><td class="${residualClass}">${Number(r.residualSeconds).toFixed(3)} s${r.flag === "revisar" ? " · revisar" : ""}</td><td>${geo ? `${Number(geo.distanceKm).toFixed(1)} km` : "—"}</td><td>${escapeHtml(r.source === "auto" ? "Candidato validado" : "Manual")}</td></tr>`;
  }).join("");
  $("solutionWarning").textContent = `${data.warning || ""} Convergencia: ${data.converged ? "sí" : "no"}. ${data.message || ""}`;
  $("residualPanel").classList.remove("hidden");
  if (options.scroll !== false) $("resultsSection").scrollIntoView({ behavior: "smooth", block: "nearest" });
}


function initMap() {
  if (!window.L || !$("networkMap")) return;
  const host = $("networkMap");
  if (state.map) return;
  if (!window.L) {
    host.innerHTML = '<div class="map-fallback">No se pudo cargar Leaflet. Las consultas y cálculos siguen disponibles; el mapa requiere conexión a Internet.</div>';
    return;
  }
  state.map = L.map(host, { scrollWheelZoom: true, preferCanvas: true }).setView([-35.5, -71.0], 4);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 13,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>',
  }).addTo(state.map);
  state.stationLayer = L.layerGroup().addTo(state.map);
  state.solutionLayer = L.layerGroup().addTo(state.map);
  setTimeout(() => state.map?.invalidateSize(), 100);
}

function renderMap() {
  const host = $("networkMap");
  if (!host) return;
  if (!window.L) {
    host.innerHTML = '<div class="map-fallback">La cartografía no está disponible sin conexión. Puedes seguir utilizando las formas de onda y la inversión.</div>';
    return;
  }
  initMap();
  if (!state.map) return;
  state.stationLayer.clearLayers();
  state.solutionLayer.clearLayers();
  const sourceStations = state.stations.length ? state.stations : state.analyses;
  const selectedIds = state.selected;
  const bounds = [];
  sourceStations.forEach((station) => {
    const lat = Number(station.latitude), lon = Number(station.longitude);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
    const id = stationId(station);
    const selected = selectedIds.has(id) || state.analyses.some(a => stationId(a) === id);
    const marker = L.circleMarker([lat, lon], {
      radius: selected ? 5 : 3,
      color: selected ? "#087f83" : "#8798a4",
      fillColor: selected ? "#0a9694" : "#a9b8c0",
      fillOpacity: selected ? 0.9 : 0.55,
      weight: 1,
    }).bindPopup(`<strong>${escapeHtml(id)}</strong><br>${lat.toFixed(4)}°, ${lon.toFixed(4)}°<br>${(station.channels || []).length} canales${selected ? " · seleccionada" : ""}`);
    marker.addTo(state.stationLayer);
    bounds.push([lat, lon]);
  });
  if (state.solution) {
    const lat = Number(state.solution.latitude), lon = Number(state.solution.longitude);
    if (Number.isFinite(lat) && Number.isFinite(lon)) {
      L.marker([lat, lon], { title: "Epicentro estimado" })
        .bindPopup(`<strong>Epicentro preliminar</strong><br>${lat.toFixed(4)}°, ${lon.toFixed(4)}°<br>Profundidad: ${Number(state.solution.depthKm).toFixed(1)} km`)
        .addTo(state.solutionLayer);
      bounds.push([lat, lon]);
      (state.solution.stationGeometry || []).forEach((station) => {
        const source = sourceStations.find(s => stationId(s) === `${station.network}.${station.station}`)
          || state.analyses.find(s => stationId(s) === `${station.network}.${station.station}`);
        if (!source) return;
        L.polyline([[lat, lon], [source.latitude, source.longitude]], {
          color: "#b07a4d", weight: 1, opacity: 0.55, dashArray: "4 5",
        }).addTo(state.solutionLayer);
      });
    }
  }
  if (bounds.length) state.map.fitBounds(bounds, { padding: [24,24], maxZoom: 6 });
  setTimeout(() => state.map?.invalidateSize(), 80);
}

function exportSolution() {
  if (!state.solution) return toast("Todavía no hay una solución para exportar.");
  const payload = {
    application: "SismoAnálisis Chile",
    applicationVersion: "0.4.0",
    generatedAtUTC: new Date().toISOString(),
    source: "CSN FDSN Web Services",
    timeWindowUTC: { start: $("startTime").value, end: $("endTime").value },
    stations: state.analyses.map(s => ({ network:s.network, station:s.station, latitude:s.latitude, longitude:s.longitude, responseRemoved:s.responseRemoved, units:s.units, status:s.status })),
    picks: collectAllPicks(),
    confirmedPicksUsed: collectPicks(),
    solution: state.solution,
    velocityModel: $("velocityModel").value,
    magnitude: { ML: null, status: "No calculada: el criterio CSN descrito requiere simulación Wood-Anderson y selección/promedio de amplitudes de estaciones dentro de 600 km; falta validar una calibración numérica local para Chile." },
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = `analisis-sismico-${new Date().toISOString().slice(0,10)}.json`;
  document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
}


function monitorSelectedStations() {
  return selectedStationsForRequest().map((station) => {
    const channels = station.channels.filter((channel) => {
      const component = String(channel.channel || "").slice(-1).toUpperCase();
      return ["Z", "N", "E", "1", "2"].includes(component);
    });
    const hasVertical = channels.some((channel) => String(channel.channel).slice(-1).toUpperCase() === "Z");
    const hasHorizontal = channels.some((channel) => ["N", "E", "1", "2"].includes(String(channel.channel).slice(-1).toUpperCase()));
    return { ...station, channels, monitorReady: hasVertical && hasHorizontal };
  }).filter((station) => station.channels.length > 0);
}

function updateMonitorAvailability() {
  const button = $("startMonitorButton");
  if (!button) return;
  const ready = monitorSelectedStations();
  const readyCount = ready.filter((station) => station.monitorReady).length;
  const tooMany = readyCount > 6;
  button.disabled = state.monitor.running || state.monitor.inFlight || readyCount < 4 || tooMany;
  if (!state.monitor.running) {
    const message = tooMany
      ? `Hay ${readyCount} estaciones aptas. Reduce la selección a un máximo de 6 para limitar el consumo de datos.`
      : readyCount >= 4
        ? `${readyCount} estaciones aptas con componente vertical y horizontal. El monitor usará hasta 6.`
        : `Selecciona al menos 4 estaciones con canal vertical Z y horizontal N/E/1/2. Disponibles: ${readyCount}.`;
    setStatus("monitorStatus", message, readyCount >= 4 && !tooMany ? "success" : "");
  }
}

function setMonitorUi(running) {
  const badge = $("monitorBadge");
  badge.textContent = running ? "EN CURSO" : "DETENIDO";
  badge.className = `monitor-badge ${running ? "running" : "idle"}`;
  const readyCount = monitorSelectedStations().filter(s => s.monitorReady).length;
  $("startMonitorButton").disabled = running || state.monitor.inFlight || readyCount < 4 || readyCount > 6;
  $("stopMonitorButton").disabled = !running;
  $("monitorInterval").disabled = running;
}

function startMonitor() {
  if (state.monitor.inFlight) {
    toast("El ciclo anterior todavía está terminando. Espera unos segundos y vuelve a iniciar.");
    return;
  }
  const stations = monitorSelectedStations().filter((station) => station.monitorReady);
  if (stations.length < 4) {
    toast("El monitoreo automático necesita al menos 4 estaciones con componente Z y horizontal.");
    return;
  }
  if (stations.length > 6) {
    toast("Para mantener bajo el consumo de datos, selecciona como máximo 6 estaciones para el monitor.");
    return;
  }
  state.monitor.running = true;
  state.monitor.startedAt = new Date().toISOString();
  state.monitor.cycles = 0;
  state.monitor.failedCycles = 0;
  state.monitor.picks = [];
  state.monitor.events = [];
  state.monitor.attemptedBundles.clear();
  state.monitor.lastStationRows = [];
  clearTimeout(state.monitor.timer);
  $("monitorLastRun").textContent = "Última consulta: —";
  renderMonitorHistory();
  renderMonitorStationStatus();
  updateMonitorMetrics();
  setMonitorUi(true);
  setStatus("monitorStatus", `Monitoreo iniciado con ${stations.length} estaciones. Primera consulta en curso; mantén esta pestaña abierta.`, "success");
  runMonitorCycle();
}

function stopMonitor() {
  state.monitor.running = false;
  clearTimeout(state.monitor.timer);
  state.monitor.timer = null;
  setMonitorUi(false);
  setStatus("monitorStatus", `Monitoreo detenido. Se completaron ${state.monitor.cycles} ciclos y se conservaron ${state.monitor.picks.length} picks candidatos en esta sesión.`, "");
}

function mergeMonitorPicks(incoming) {
  let added = 0;
  for (const pick of incoming || []) {
    const when = new Date(pick.time).getTime();
    if (!Number.isFinite(when)) continue;
    const duplicate = state.monitor.picks.find((existing) =>
      existing.network === pick.network && existing.station === pick.station &&
      existing.phase === pick.phase && Math.abs(new Date(existing.time).getTime() - when) <= 4_000
    );
    if (duplicate) {
      if (Number(pick.score || 0) > Number(duplicate.score || 0)) Object.assign(duplicate, pick);
      continue;
    }
    state.monitor.picks.push({ ...pick, confirmed: false });
    added++;
  }
  const cutoff = Date.now() - 8 * 60 * 1000;
  state.monitor.picks = state.monitor.picks
    .filter((pick) => new Date(pick.time).getTime() >= cutoff)
    .sort((a, b) => new Date(a.time) - new Date(b.time));
  return added;
}

function monitorBundleCandidates() {
  const recent = state.monitor.picks.filter((pick) => Date.now() - new Date(pick.time).getTime() <= 5 * 60 * 1000);
  const bundles = [];
  const pPicks = recent.filter((pick) => pick.phase === "P");
  for (const anchor of pPicks) {
    const anchorTime = new Date(anchor.time).getTime();
    const bundleWindow = recent.filter((pick) => {
      const t = new Date(pick.time).getTime();
      return t >= anchorTime - 25_000 && t <= anchorTime + 155_000;
    });
    const byStation = new Map();
    for (const pick of bundleWindow) {
      const key = `${pick.network}.${pick.station}`;
      if (!byStation.has(key)) byStation.set(key, { P: [], S: [] });
      byStation.get(key)[pick.phase].push(pick);
    }
    const chosen = [];
    for (const phases of byStation.values()) {
      const pList = phases.P.sort((a, b) =>
        Math.abs(new Date(a.time).getTime() - anchorTime) - Math.abs(new Date(b.time).getTime() - anchorTime));
      const pPick = pList[0];
      if (pPick) chosen.push(pPick);
      if (pPick) {
        const pTime = new Date(pPick.time).getTime();
        const sPick = phases.S
          .filter((candidate) => {
            const delta = (new Date(candidate.time).getTime() - pTime) / 1000;
            return delta >= 0.8 && delta <= 180;
          })
          .sort((a, b) => Number(b.score || 0) - Number(a.score || 0))[0];
        if (sPick) chosen.push(sPick);
      }
    }
    const picks = chosen;
    const pStations = new Set(picks.filter(p => p.phase === "P").map(p => `${p.network}.${p.station}`));
    const sStations = new Set(picks.filter(p => p.phase === "S").map(p => `${p.network}.${p.station}`));
    if (pStations.size < 4 || sStations.size < 1 || new Set(picks.map(p => `${p.network}.${p.station}`)).size < 4) continue;
    const signature = picks.map(p => `${p.network}.${p.station}.${p.phase}:${Math.round(new Date(p.time).getTime()/5000)}`).sort().join("|");
    if (!state.monitor.attemptedBundles.has(signature)) {
      bundles.push({ picks, signature, score: pStations.size * 3 + sStations.size + picks.length / 100 });
    }
  }
  return bundles.sort((a, b) => b.score - a.score);
}

async function tryAutomaticLocation() {
  const candidates = monitorBundleCandidates();
  if (!candidates.length) return;
  // One inversion attempt per cycle avoids overloading the free instance.
  const bundle = candidates[0];
  state.monitor.attemptedBundles.add(bundle.signature);
  const response = await fetch(`${API}/api/monitor/locate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ picks: bundle.picks, model: $("velocityModel").value }),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || "No se pudo intentar la localización automática.");
  const event = {
    id: `EV-${Date.now()}-${state.monitor.events.length + 1}`,
    detectedAt: new Date().toISOString(),
    status: data.eligibleForReview ? "preliminar" : "revision",
    solution: data,
    picks: bundle.picks,
    stationCount: data.usedStations,
  };
  state.monitor.events.unshift(event);
  state.monitor.events = state.monitor.events.slice(0, 30);
  renderMonitorHistory();
  updateMonitorMetrics();
  if (data.eligibleForReview) {
    state.solution = data;
    renderSolution(data, { scroll: false });
    renderMap();
    toast("Se obtuvo una solución hipocentral automática preliminar. Requiere revisión.");
  } else {
    toast("Hay un candidato de evento, pero la solución no superó los controles mínimos de calidad.");
  }
}

async function runMonitorCycle() {
  if (!state.monitor.running || state.monitor.inFlight) return;
  const cycleStartedAt = Date.now();
  state.monitor.inFlight = true;
  const stations = monitorSelectedStations().filter((station) => station.monitorReady).slice(0, 6)
    .map(({ monitorReady, ...station }) => station);
  if (stations.length < 4 || stations.length > 6) {
    state.monitor.inFlight = false;
    stopMonitor();
    setStatus("monitorStatus", "Monitoreo detenido: se requieren entre 4 y 6 estaciones aptas.", "error");
    return;
  }
  const intervalSeconds = Number($("monitorInterval").value || 120);
  const end = new Date(Date.now() - 20_000);
  const start = new Date(end.getTime() - 120_000);
  const startIso = start.toISOString();
  const endIso = end.toISOString();
  setStatus("monitorStatus", `Ciclo ${state.monitor.cycles + 1}: consultando ${stations.length} estaciones · ${fmtTime(startIso)} a ${fmtTime(endIso)}.`, "");
  try {
    const response = await fetch(`${API}/api/monitor/cycle`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        start: startIso, end: endIso, stations,
        filterLow: Number($("filterLow").value),
        filterHigh: Number($("filterHigh").value),
      }),
      cache: "no-store",
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "Falló el ciclo de monitoreo.");
    state.monitor.cycles++;
    state.monitor.lastStationRows = data.stations || [];
    const added = mergeMonitorPicks(data.picks || []);
    const errors = Number(data.stationsWithErrors || 0);
    updateMonitorMetrics();
    renderMonitorStationStatus();
    setStatus("monitorStatus", `${data.stationsWithData}/${data.requestedStations} estaciones con datos · ${data.stationsWithCandidates} con candidatos · ${added} nuevas llegadas agregadas. ${data.warning || ""}`, errors ? "error" : "success");
    renderMonitorHistory();
    if (added > 0) {
      try { await tryAutomaticLocation(); }
      catch (error) { setStatus("monitorStatus", `Ciclo completado, pero falló la inversión automática: ${error.message}`, "error"); }
    }
  } catch (error) {
    state.monitor.failedCycles++;
    setStatus("monitorStatus", `Error de consulta: ${error.message}. Se reintentará en el siguiente ciclo.`, "error");
  } finally {
    state.monitor.inFlight = false;
    $("monitorLastRun").textContent = `Última consulta: ${new Date().toLocaleString("es-CL")} · UTC ${new Date().toISOString().slice(11,19)}`;
    if (state.monitor.running) {
      const remainingDelay = Math.max(0, intervalSeconds * 1000 - (Date.now() - cycleStartedAt));
      state.monitor.timer = setTimeout(runMonitorCycle, remainingDelay);
    } else {
      updateMonitorAvailability();
    }
  }
}

function updateMonitorMetrics() {
  $("monitorCycleCount").textContent = String(state.monitor.cycles);
  $("monitorPickCount").textContent = String(state.monitor.picks.length);
  $("monitorEventCount").textContent = String(state.monitor.events.length);
}

function renderMonitorStationStatus() {
  const rows = state.monitor.lastStationRows || [];
  $("monitorStationCount").textContent = `${rows.filter(r => r.status !== "error" && r.status !== "empty").length} con datos`;
  if (!rows.length) {
    $("monitorStationStatus").textContent = "Todavía no hay consultas.";
    return;
  }
  $("monitorStationStatus").innerHTML = rows.map((row) => {
    const status = row.status === "candidate" ? "candidato" : row.status === "quiet" ? "sin disparo" : row.status === "empty" ? "sin datos" : "error";
    const cls = row.status === "candidate" ? "candidate" : row.status === "error" || row.status === "empty" ? "problem" : "quiet";
    return `<div class="monitor-station-row"><strong>${escapeHtml(row.network)}.${escapeHtml(row.station)}</strong><span class="monitor-station-pill ${cls}">${status}</span></div>`;
  }).join("");
}

function renderMonitorHistory() {
  const host = $("monitorEventList");
  if (!state.monitor.events.length) {
    host.innerHTML = '<div class="monitor-empty">Sin soluciones candidatas todavía. El detector necesita llegadas compatibles en varias estaciones.</div>';
    return;
  }
  host.innerHTML = state.monitor.events.map((event) => {
    const solution = event.solution;
    const prelim = event.status === "preliminar";
    const statusText = prelim ? "PRELIMINAR · REVISAR" : "CALIDAD INSUFICIENTE";
    return `<article class="monitor-event-card ${prelim ? "good" : "weak"}">
      <div class="monitor-event-top"><strong>${statusText}</strong><time>${escapeHtml(new Date(event.detectedAt).toLocaleTimeString("es-CL"))}</time></div>
      <div class="monitor-event-coords">${Number(solution.latitude).toFixed(4)}° · ${Number(solution.longitude).toFixed(4)}°</div>
      <div class="monitor-event-meta">Prof. ${Number(solution.depthKm).toFixed(1)} km · ${event.stationCount} estaciones · RMS ${Number(solution.rmsSeconds).toFixed(2)} s · GAP ${Number(solution.azimuthalGapDeg).toFixed(0)}°</div>
      <div class="monitor-event-meta">Origen UTC: ${escapeHtml(fmtTime(solution.originTime))}</div>
    </article>`;
  }).join("");
}

function exportMonitorHistory() {
  const payload = {
    application: "SismoAnálisis Chile",
    version: "0.4.0",
    exportDateUTC: new Date().toISOString(),
    monitoring: {
      startedAtUTC: state.monitor.startedAt,
      runningAtExport: state.monitor.running,
      completedCycles: state.monitor.cycles,
      failedCycles: state.monitor.failedCycles,
      intervalSeconds: Number($("monitorInterval").value),
      windowSeconds: 120,
      dataDelaySeconds: 20,
      source: "CSN FDSN DataSelect",
    },
    picks: state.monitor.picks,
    events: state.monitor.events,
    latestStationStatus: state.monitor.lastStationRows,
    warning: "Candidatos experimentales STA/LTA + AIC y localizaciones preliminares no oficiales. No usar para alertas ni como catálogo definitivo.",
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `sismoanalisis-monitor-${new Date().toISOString().slice(0,10)}.json`;
  document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
}

$("searchStations").addEventListener("click", searchStations);
$("analyzeButton").addEventListener("click", analyzeSignals);
$("locateButton").addEventListener("click", calculateLocation);
$("pickP").addEventListener("click", () => selectPhase("P"));
$("pickS").addEventListener("click", () => selectPhase("S"));
$("exportButton").addEventListener("click", exportSolution);
$("startMonitorButton").addEventListener("click", startMonitor);
$("stopMonitorButton").addEventListener("click", stopMonitor);
$("exportMonitorButton").addEventListener("click", exportMonitorHistory);

setDefaultTimes();
initMap();
renderMap();
updateClock();
setInterval(updateClock, 1000);
checkHealth();
window.addEventListener("resize", () => {
  document.querySelectorAll("canvas.wave-canvas").forEach((canvas) => {
    const s = state.analyses.find(x => stationId(x) === canvas.dataset.stationId);
    const tr = s?.traces?.[Number(canvas.dataset.traceIndex)];
    if (s && tr) drawTrace(canvas, tr, s);
  });
});
