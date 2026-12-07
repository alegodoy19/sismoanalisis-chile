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
  detectionLayer: null,
  monitor: {
    running: false,
    socket: null,
    keepalive: null,
    startedAt: null,
    mode: "",
    stations: [],
    stationState: new Map(),
    picks: [],
    events: [],
    activeEventId: null,
    traces: new Map(),
    cycles: 0,
    lastReceived: null,
    mapHasFit: false,
    focusStation: null,
    lastMapRender: 0,
    minStations: 4,
    maxStations: 12,
    association: { stations: 0, minimum: 4, maximum: 12, picks: 0 },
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
    const r = await fetch(`${API}/api/ready`, { cache: "no-store" });
    if (!r.ok) throw new Error("Servidor web no disponible");
    const data = await r.json();
    badge.className = "connection-badge online";
    badge.querySelector("span").textContent = "SISTEMA DISPONIBLE";
    setStatus("stationSearchStatus", "Servidor listo. La conexión con el CSN se comprobará al iniciar el monitor.", "success");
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
  if (state.map) return;
  state.map = L.map("networkMap", {
    scrollWheelZoom: true,
    preferCanvas: true,
    zoomControl: false,
    minZoom: 3,
    maxZoom: 18,
    maxBounds: [[-58.5, -83.5], [-15.0, -63.5]],
    maxBoundsViscosity: 0.78,
  }).setView([-36.2, -71.1], 4.35);
  // Esri basemaps are served as clean raster tiles (no full-map watermark).
  // The small, persistent Leaflet attribution is retained as required by Esri.
  const esriLink = '<a href="https://www.esri.com/" target="_blank" rel="noopener">Esri</a>';
  const satellite = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    {
      maxZoom: 19,
      maxNativeZoom: 19,
      keepBuffer: 2,
      updateWhenIdle: true,
      attribution: `Imagery &copy; ${esriLink} · Source: Esri, Vantor, Earthstar Geographics, and the GIS User Community`,
    }
  );
  const topographic = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
    {
      maxZoom: 19,
      maxNativeZoom: 19,
      keepBuffer: 2,
      updateWhenIdle: true,
      attribution: `&copy; ${esriLink} · Sources: Esri, TomTom, Garmin, FAO, NOAA, USGS, OpenStreetMap contributors, and the GIS User Community`,
    }
  );
  // Satellite is the default; the user can switch to the topographic reference map.
  satellite.addTo(state.map);
  L.control.layers(
    { "Satélite": satellite, "Topográfico": topographic },
    null,
    { collapsed: false, position: "topright", sortLayers: false }
  ).addTo(state.map);
  // Keep zoom controls clear of the association overlay at the upper-left.
  L.control.zoom({ position: "bottomright" }).addTo(state.map);
  state.stationLayer = L.layerGroup().addTo(state.map);
  state.solutionLayer = L.layerGroup().addTo(state.map);
  state.detectionLayer = L.layerGroup().addTo(state.map);
  setTimeout(() => state.map?.invalidateSize(), 180);
}

function renderMap(forceFit = false) {
  const host = $("networkMap");
  if (!host) return;
  if (!window.L) {
    host.innerHTML = '<div class="map-fallback">La cartografía no está disponible. La consulta y el análisis siguen disponibles.</div>';
    return;
  }
  initMap();
  if (!state.map) return;
  state.stationLayer.clearLayers();
  state.solutionLayer.clearLayers();
  const sourceStations = state.monitor.stations.length ? state.monitor.stations : (state.stations.length ? state.stations : state.analyses);
  const bounds = [];
  const now = Date.now();
  sourceStations.forEach((station) => {
    const lat = Number(station.latitude), lon = Number(station.longitude);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
    const id = stationId(station);
    const live = state.monitor.stationState.get(id);
    const receivedAt = live?.lastTrace ? new Date(live.lastTrace).getTime() : 0;
    const receiving = receivedAt && now - receivedAt < 120000;
    const reportedActive = station.status === "activo" && Number(station.latencySeconds) <= 180;
    const color = receiving ? "#28c78b" : reportedActive ? "#f4bc52" : "#7f909d";
    const marker = L.circleMarker([lat, lon], {
      radius: receiving ? 6 : reportedActive ? 5 : 3.5,
      color: color,
      fillColor: color,
      fillOpacity: receiving ? 0.95 : reportedActive ? 0.78 : 0.55,
      weight: receiving ? 2 : 1,
    }).bindPopup(`<div class="map-popup"><strong>${escapeHtml(id)}</strong><br>${lat.toFixed(3)}°, ${lon.toFixed(3)}°<br>${receiving ? `Recibiendo ${escapeHtml(live.channel || "datos")}` : reportedActive ? `Reportada activa · ${Math.round(station.latencySeconds)} s` : "Sin recepción reciente"}<br><span>${(station.channels || []).map(c => escapeHtml(c.channel)).join(" · ")}</span></div>`);
    marker.on("click", () => {
      state.monitor.focusStation = id;
      renderMonitorTraces();
      showStationInspector(id);
    });
    marker.addTo(state.stationLayer);
    bounds.push([lat, lon]);
  });

  // Candidate detections are shown at their actual station coordinates.
  // A station can contribute only once per active association window.
  state.detectionLayer.clearLayers();
  const cutoff = now - 210000;
  const latestByStation = new Map();
  (state.monitor.picks || []).forEach((pick) => {
    const when = new Date(pick.time).getTime();
    if (!Number.isFinite(when) || when < cutoff) return;
    const id = `${pick.network}.${pick.station}`;
    let entry = latestByStation.get(id);
    if (!entry) {
      entry = { latitude: pick.latitude, longitude: pick.longitude, phases: new Set(), picks: [] };
      latestByStation.set(id, entry);
    }
    entry.phases.add(String(pick.phase || "?").toUpperCase());
    entry.picks.push(pick);
    if (when > new Date(entry.latest?.time || 0).getTime()) entry.latest = pick;
  });
  latestByStation.forEach((entry, id) => {
    const lat = Number(entry.latitude), lon = Number(entry.longitude);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
    const phases = [...entry.phases].sort().join(" + ");
    const latest = entry.latest || entry.picks[entry.picks.length - 1];
    const hasP = entry.phases.has("P");
    L.circleMarker([lat, lon], {
      radius: entry.phases.size > 1 ? 9 : 8, color: "#f5e5c8", weight: 2,
      fillColor: hasP ? "#e8ad58" : "#68b7d2", fillOpacity: 0.98,
    }).bindPopup(`<div class="map-popup"><strong>Detección ${escapeHtml(phases)} · ${escapeHtml(id)}</strong><br>${escapeHtml(fmtTime(latest.time))}<br>STA/LTA ${Number(latest.candidateRatio || 0).toFixed(2)}<br><span>Detección candidata; aún no es un evento localizado.</span></div>`)
      .addTo(state.detectionLayer);
  });

  // Draw recent automatically associated epicentres; a single event never hides another.
  const events = state.monitor.events || [];
  events.forEach((event, index) => {
    const sol = event.solution || {};
    const lat = Number(sol.latitude), lon = Number(sol.longitude);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
    const ageMs = Math.max(0, now - new Date(event.detectedAt || Date.now()).getTime());
    if (ageMs < 180000) {
      L.circle([lat, lon], {
        radius: 18000 + Math.min(ageMs / 1000, 180) * 120,
        color: "#e87963", weight: 1, opacity: 0.5, fillOpacity: 0.035,
      }).addTo(state.solutionLayer);
    }
    L.circleMarker([lat, lon], {
      radius: index === 0 ? 9 : 6,
      color: "#fff0df", weight: 2,
      fillColor: index === 0 ? "#ef795f" : "#c76c57",
      fillOpacity: 0.95,
    }).bindPopup(`<strong>Evento preliminar</strong><br>${lat.toFixed(4)}°, ${lon.toFixed(4)}°<br>Profundidad: ${Number(sol.depthKm).toFixed(1)} km<br>${event.stationCount || 0} estaciones · RMS ${Number(sol.rmsSeconds).toFixed(2)} s<br>${escapeHtml(magnitudeSummary(event.magnitude))}`)
      .addTo(state.solutionLayer);
    bounds.push([lat, lon]);
  });

  if (state.solution && !events.length) {
    const lat = Number(state.solution.latitude), lon = Number(state.solution.longitude);
    if (Number.isFinite(lat) && Number.isFinite(lon)) {
      L.circleMarker([lat, lon], { radius: 8, color: "#fff", weight: 2, fillColor: "#e87963", fillOpacity: 0.95 })
        .bindPopup(`<strong>Epicentro estimado</strong><br>${lat.toFixed(4)}°, ${lon.toFixed(4)}°<br>Profundidad: ${Number(state.solution.depthKm).toFixed(1)} km`)
        .addTo(state.solutionLayer);
      bounds.push([lat, lon]);
    }
  }
  if ((forceFit || !state.monitor.mapHasFit) && bounds.length) {
    state.map.fitBounds(bounds, { padding: [32, 32], maxZoom: 5.4 });
    state.monitor.mapHasFit = true;
  }
  setTimeout(() => state.map?.invalidateSize(), 60);
}

function focusMapOnEvent(eventId) {
  const event = state.monitor.events.find(row => row.id === eventId);
  if (!event || !state.map) return;
  const sol = event.solution || {};
  const lat = Number(sol.latitude), lon = Number(sol.longitude);
  if (Number.isFinite(lat) && Number.isFinite(lon)) {
    state.map.flyTo([lat, lon], 6, { duration: 0.85 });
    renderMap();
  }
}

function centerChile() {
  if (!state.map) return;
  state.map.flyTo([-36.2, -71.1], 4.35, { duration: 0.8 });
}

function toggleMapFullscreen() {
  const host = $("networkMap")?.closest(".map-stage");
  if (!host) return;
  if (!document.fullscreenElement) host.requestFullscreen?.();
  else document.exitFullscreen?.();
  setTimeout(() => state.map?.invalidateSize(), 250);
}

function exportSolution() {
  if (!state.solution) return toast("Todavía no hay una solución para exportar.");
  const payload = {
    application: "SismoAnálisis Chile",
    applicationVersion: "0.9.0",
    generatedAtUTC: new Date().toISOString(),
    source: "CSN FDSN Web Services",
    timeWindowUTC: { start: $("startTime").value, end: $("endTime").value },
    stations: state.analyses.map(s => ({ network:s.network, station:s.station, latitude:s.latitude, longitude:s.longitude, responseRemoved:s.responseRemoved, units:s.units, status:s.status })),
    picks: collectAllPicks(),
    confirmedPicksUsed: collectPicks(),
    solution: state.solution,
    velocityModel: $("velocityModel").value,
    magnitude: { ML: null, Mw: null, Mww: null, status: "Este análisis manual no ejecuta por sí solo la estimación automática de magnitud; ML/Mw requieren trazas y respuestas instrumentales, mientras Mww requiere una solución W-phase publicada por el CSN." },
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = `analisis-sismico-${new Date().toISOString().slice(0,10)}.json`;
  document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
}


function updateMonitorAvailability() {
  const startButton = $("startMonitorButton");
  if (!startButton) return;
  startButton.disabled = state.monitor.running;
  $("stopMonitorButton").disabled = !state.monitor.running;
}

function setMonitorUi(running) {
  state.monitor.running = running;
  const badge = $("monitorBadge");
  badge.textContent = running ? "CONECTANDO / ACTIVO" : "DETENIDO";
  badge.className = `monitor-badge ${running ? "running" : "idle"}`;
  $("startMonitorButton").disabled = running;
  $("stopMonitorButton").disabled = !running;
  if ($("minStationDetections")) $("minStationDetections").disabled = running;
  if ($("maxStationDetections")) $("maxStationDetections").disabled = running;
}

function monitorWsUrl() {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const params = new URLSearchParams({
    minStations: String(state.monitor.minStations),
    maxStations: String(state.monitor.maxStations),
  });
  return `${scheme}//${location.host}/ws/monitor?${params.toString()}`;
}

function validateStationThresholds() {
  const minEl = $("minStationDetections");
  const maxEl = $("maxStationDetections");
  const minValue = Number(minEl?.value || 4);
  const maxValue = Number(maxEl?.value || 12);
  if (!Number.isInteger(minValue) || !Number.isInteger(maxValue) || minValue < 3 || minValue > 20 || maxValue < minValue || maxValue > 28) {
    toast("El máximo debe ser igual o mayor que el mínimo (3 a 28 estaciones).");
    return false;
  }
  state.monitor.minStations = minValue;
  state.monitor.maxStations = maxValue;
  state.monitor.association.minimum = minValue;
  state.monitor.association.maximum = maxValue;
  updateAssociationOverlay();
  return true;
}

function updateAssociationOverlay() {
  const association = state.monitor.association || {};
  const minimum = Number(association.minimum || state.monitor.minStations || 4);
  const maximum = Number(association.maximum || state.monitor.maxStations || 12);
  const count = Math.min(Number(association.stations || 0), maximum);
  const percent = Math.max(0, Math.min(100, (count / Math.max(1, minimum)) * 100));
  const countEl = $("mapAssociationCount");
  const titleEl = $("mapAssociationTitle");
  const hintEl = $("mapAssociationHint");
  const bar = $("mapAssociationProgress");
  if (countEl) countEl.textContent = `${count} / ${minimum}`;
  if (titleEl) titleEl.textContent = count >= minimum ? "Umbral de detección alcanzado" : "Asociación en curso";
  if (hintEl) hintEl.textContent = count >= minimum
    ? `Se intentará una solución con hasta ${maximum} estaciones únicas; la calidad geométrica también debe ser suficiente.`
    : `Faltan ${Math.max(0, minimum - count)} estaciones con fase P para intentar localizar.`;
  if (bar) bar.style.width = `${percent}%`;
  const overlay = $("mapAssociationOverlay");
  if (overlay) overlay.classList.toggle("ready", count >= minimum);
}

function startMonitor() {
  if (state.monitor.running) return;
  if (!validateStationThresholds()) return;
  state.monitor.startedAt = new Date().toISOString();
  state.monitor.mode = "";
  state.monitor.stations = [];
  state.monitor.stationState.clear();
  state.monitor.picks = [];
  state.monitor.events = [];
  state.monitor.activeEventId = null;
  state.monitor.traces.clear();
  state.monitor.cycles = 0;
  state.monitor.lastReceived = null;
  state.monitor.mapHasFit = false;
  state.monitor.focusStation = null;
  state.monitor.association = { stations: 0, minimum: state.monitor.minStations, maximum: state.monitor.maxStations, picks: 0 };
  updateAssociationOverlay();
  centerChile();
  renderMap();
  renderMonitorHistory();
  renderActiveEventPanel();
  renderMonitorStationStatus();
  renderMonitorTraces();
  updateMonitorMetrics();
  setMonitorUi(true);
  $("monitorModeBadge").textContent = "CONECTANDO";
  $("monitorModeBadge").className = "monitor-mode-badge pending";
  setStatus("monitorStatus", "Conectando con el motor de adquisición. El mapa ya está disponible mientras se descubre la red…", "success");
  $("mapFeedLabel").textContent = "DESCUBRIENDO RED";

  let socket;
  try {
    socket = new WebSocket(monitorWsUrl());
  } catch (error) {
    setMonitorUi(false);
    setStatus("monitorStatus", `No se pudo abrir el canal en tiempo real: ${error.message}`, "error");
    return;
  }
  state.monitor.socket = socket;
  socket.onopen = () => {
    setStatus("monitorStatus", "Sesión conectada. El servidor está consultando el inventario y probando SeedLink.", "success");
    state.monitor.keepalive = setInterval(() => {
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "ping" }));
    }, 20000);
  };
  socket.onmessage = (event) => {
    try { handleMonitorMessage(JSON.parse(event.data)); }
    catch (error) { console.warn("Mensaje del monitor no interpretable", error); }
  };
  socket.onerror = () => {
    setStatus("monitorStatus", "Se produjo un error en la conexión en tiempo real. Revisa el despliegue y vuelve a intentar.", "error");
  };
  socket.onclose = () => {
    if (state.monitor.keepalive) clearInterval(state.monitor.keepalive);
    state.monitor.keepalive = null;
    state.monitor.socket = null;
    if (state.monitor.running) {
      setMonitorUi(false);
      setStatus("monitorStatus", "La conexión se cerró. El monitor se detuvo; puedes volver a iniciarlo.", "error");
    }
  };
}

function stopMonitor() {
  const socket = state.monitor.socket;
  if (state.monitor.keepalive) clearInterval(state.monitor.keepalive);
  state.monitor.keepalive = null;
  if (socket && socket.readyState === WebSocket.OPEN) {
    try { socket.send(JSON.stringify({ type: "stop" })); } catch (_) {}
    socket.close(1000, "Monitor detenido por el usuario");
  }
  state.monitor.socket = null;
  setMonitorUi(false);
  $("monitorModeBadge").textContent = "DETENIDO";
  $("monitorModeBadge").className = "monitor-mode-badge";
  setStatus("monitorStatus", `Monitor detenido. Estaciones descubiertas: ${state.monitor.stations.length}; fases candidatas: ${state.monitor.picks.length}; eventos preliminares: ${state.monitor.events.length}.`, "");
}

function handleMonitorMessage(message) {
  const type = message.type;
  if (type === "status") {
    if (message.status === "connected") {
      state.monitor.association.minimum = message.minimumStations || state.monitor.minStations;
      state.monitor.association.maximum = message.maximumStations || state.monitor.maxStations;
      updateAssociationOverlay();
      setStatus("monitorStatus", message.message || "Sesión de monitoreo conectada.", "success");
    } else if (message.status === "discovering" || message.status === "subscribing") {
      setStatus("monitorStatus", message.message || "Descubriendo estaciones…");
      $("mapFeedLabel").textContent = message.status === "subscribing" ? "CONECTANDO ESTACIONES" : "DESCUBRIENDO RED";
    } else if (message.status === "streaming") {
      state.monitor.mode = message.mode || "";
      const live = state.monitor.mode === "seedlink";
      $("monitorModeBadge").textContent = live ? "SEEDLINK · FLUJO CONTINUO" : "FDSN · VENTANAS AUTOMÁTICAS";
      $("monitorModeBadge").className = `monitor-mode-badge ${live ? "live" : "fallback"}`;
      $("monitorServerLabel").textContent = message.server ? `Fuente: ${message.server}` : "Fuente: CSN";
      $("mapFeedLabel").textContent = live ? "SEEDLINK · FLUJO EN VIVO" : "FDSN · ACTUALIZACIÓN PERIÓDICA";
      setStatus("monitorStatus", message.message || "Adquisición iniciada.", live ? "success" : "");
    } else if (message.status === "fallback") {
      setStatus("monitorStatus", message.message || "SeedLink no disponible; activando respaldo FDSN.", "error");
    } else {
      setStatus("monitorStatus", message.message || message.status || "Estado actualizado.", "");
    }
    return;
  }
  if (type === "stations") {
    state.monitor.stations = message.stations || [];
    state.stations = state.monitor.stations.map((s) => ({
      ...s,
      channels: (s.channels || []).map((c) => ({ ...c, response: false })),
    }));
    renderStationList();
    renderMap(true);
    renderMonitorStationStatus();
    const meta = message.meta || {};
    $("monitorNetworkSummary").textContent = `${meta.inventoryStations ?? state.stations.length} estaciones disponibles · ${meta.activeStationsInMonitor ?? 0} reportadas activas por CSN`;
    $("monitorStationCount").textContent = String(state.monitor.stations.length);
    setStatus("monitorStatus", `Descubrimiento completado: ${state.monitor.stations.length} estaciones aptas para adquisición en la región de Chile.`, "success");
    return;
  }
  if (type === "trace") {
    const id = `${message.network}.${message.station}`;
    state.monitor.traces.set(id, message);
    state.monitor.stationState.set(id, { lastTrace: message.end, channel: message.channel, status: "activo" });
    state.monitor.lastReceived = new Date().toISOString();
    const lastRender = Date.now() - state.monitor.lastMapRender > 4000;
    if (lastRender) {
      renderMonitorStationStatus();
      renderMap();
      state.monitor.lastMapRender = Date.now();
    }
    if (!state.monitor.focusStation || state.monitor.focusStation === id) renderMonitorTraces();
    $("monitorLastRun").textContent = new Date().toISOString().slice(11,19);
    $("mapFeedLabel").textContent = state.monitor.mode === "seedlink" ? "SEÑAL EN VIVO" : "ACTUALIZACIÓN PERIÓDICA";
    return;
  }
  if (type === "pick") {
    const pick = message.pick;
    if (!pick) return;
    const when = new Date(pick.time).getTime();
    const duplicate = state.monitor.picks.some((old) => old.network === pick.network && old.station === pick.station && old.phase === pick.phase && Math.abs(new Date(old.time).getTime() - when) <= 5000);
    if (!duplicate) state.monitor.picks.unshift({ ...pick, confirmed: false });
    state.monitor.picks = state.monitor.picks.slice(0, 300);
    updateMonitorMetrics();
    setStatus("monitorStatus", `Candidato ${pick.phase} en ${pick.network}.${pick.station} · ${fmtTime(pick.time)}. Esperando asociación con otras estaciones.`, "success");
    renderMonitorStationStatus();
    return;
  }
  if (type === "event") {
    if (!message.event) return;
    const sameEvent = state.monitor.events.findIndex(old => old.id === message.event.id);
    if (sameEvent >= 0) state.monitor.events[sameEvent] = message.event;
    else state.monitor.events.unshift(message.event);
    state.monitor.events = state.monitor.events.slice(0, 50);
    state.monitor.activeEventId = message.event.id;
    state.solution = message.event.solution;
    renderMonitorHistory();
    renderActiveEventPanel();
    updateMonitorMetrics();
    renderMap();
    setStatus("monitorStatus", `Evento preliminar asociado: ${message.event.stationCount} estaciones · RMS ${Number(message.event.solution.rmsSeconds).toFixed(2)} s. Magnitud en evaluación.`, "success");
    toast("Se generó una localización preliminar experimental.");
    return;
  }
  if (type === "magnitude") {
    const event = state.monitor.events.find(row => row.id === message.eventId);
    if (event) {
      event.magnitude = message.magnitude || {};
      if (state.monitor.activeEventId === event.id || !state.monitor.activeEventId) {
        state.monitor.activeEventId = event.id;
      }
      renderMonitorHistory();
      renderActiveEventPanel();
      renderMap();
      const preferred = event.magnitude?.preferred;
      const value = preferred && event.magnitude?.[preferred]?.value != null
        ? `${preferred} ${Number(event.magnitude[preferred].value).toFixed(2)}`
        : "magnitud no disponible";
      setStatus("monitorStatus", `Evaluación de magnitud terminada: ${value}. ${event.magnitude.message || ""}`, event.magnitude.status === "error" ? "error" : "success");
    }
    return;
  }
  if (type === "cycle") {
    state.monitor.cycles++;
    updateMonitorMetrics();
    if (message.status === "ok") {
      $("monitorLastRun").textContent = new Date().toISOString().slice(11,19);
    } else if (message.message) {
      setStatus("monitorStatus", message.message, message.status === "error" ? "error" : "");
    }
    return;
  }
  if (type === "association") {
    state.monitor.association = {
      stations: Number(message.stations || 0),
      minimum: Number(message.minimum || state.monitor.minStations),
      maximum: Number(message.maximum || state.monitor.maxStations),
      picks: Number(message.picks || 0),
    };
    updateAssociationOverlay();
    if (message.status === "debil") {
      setStatus("monitorStatus", `${message.message} (${message.stations} estaciones, ${message.picks} llegadas).`, "");
    }
    return;
  }
  if (type === "error") {
    setStatus("monitorStatus", message.message || "Error del monitor.", "error");
    $("monitorModeBadge").textContent = "ERROR";
    $("monitorModeBadge").className = "monitor-mode-badge error";
    // A discovery/initialization error means no acquisition worker is running.
    // Close the session instead of leaving a misleading active badge/keepalive.
    const socket = state.monitor.socket;
    setMonitorUi(false);
    if (socket && socket.readyState === WebSocket.OPEN) socket.close(1011, "Monitor initialization error");
    return;
  }
}

function updateMonitorMetrics() {
  $("monitorStationCount").textContent = state.monitor.stations.length ? String(state.monitor.stations.length) : "—";
  const now = Date.now();
  const pStations = new Set(state.monitor.picks.filter(p => p.phase === "P" && now - new Date(p.time).getTime() <= 210000).map(p => `${p.network}.${p.station}`));
  $("monitorPickCount").textContent = String(pStations.size);
  $("monitorEventCount").textContent = String(state.monitor.events.length);
  const stationCounter = $("stationStatusCount");
  if (stationCounter) stationCounter.textContent = String(state.monitor.stations.length);
}

function renderMonitorStationStatus() {
  const host = $("monitorStationStatus");
  const rows = state.monitor.stations || [];
  if (!rows.length) {
    host.innerHTML = '<div class="monitor-empty">Las estaciones descubiertas aparecerán al iniciar el monitor.</div>';
    return;
  }
  const sorted = [...rows].sort((a, b) => {
    const aa = state.monitor.stationState.has(`${a.network}.${a.station}`) ? 0 : a.status === "activo" ? 1 : 2;
    const bb = state.monitor.stationState.has(`${b.network}.${b.station}`) ? 0 : b.status === "activo" ? 1 : 2;
    return aa - bb || String(a.network).localeCompare(String(b.network)) || String(a.station).localeCompare(String(b.station));
  });
  host.innerHTML = sorted.slice(0, 45).map((row) => {
    const id = `${row.network}.${row.station}`;
    const live = state.monitor.stationState.get(id);
    const liveAge = live?.lastTrace ? Date.now() - new Date(live.lastTrace).getTime() : Infinity;
    const active = Boolean(live && liveAge < 120000);
    const stale = !active && row.status === "activo";
    const status = active ? `RECIBIENDO · ${escapeHtml(live.channel)}` : stale ? `CSN · ${Math.round(row.latencySeconds)} s` : "ESPERANDO DATOS";
    const cls = active ? "candidate" : stale ? "quiet" : "problem";
    const latency = row.latencySeconds == null ? "latencia —" : `latencia ${Math.round(row.latencySeconds)} s`;
    return `<div class="monitor-station-row"><span><strong>${escapeHtml(id)}</strong><small>${Number(row.latitude).toFixed(2)}°, ${Number(row.longitude).toFixed(2)}° · ${latency}</small></span><span class="monitor-station-pill ${cls}">${status}</span></div>`;
  }).join("");
}

function renderMonitorTraces() {
  const host = $("monitorLiveTraces");
  let entries = [...state.monitor.traces.entries()];
  if (state.monitor.focusStation) entries = entries.filter(([id]) => id === state.monitor.focusStation);
  const rows = entries.sort((a, b) => new Date(b[1].end).getTime() - new Date(a[1].end).getTime()).slice(0, 8);
  if (!rows.length) {
    host.innerHTML = '<div class="monitor-empty">Esperando paquetes MiniSEED de las estaciones…</div>';
    return;
  }
  host.innerHTML = rows.map(([id, trace]) => {
    const samples = trace.samples || [];
    const max = Math.max(1e-12, ...samples.map(v => Math.abs(Number(v) || 0)));
    const points = samples.map((v, i) => `${(i / Math.max(1, samples.length - 1) * 240).toFixed(1)},${(20 - (Number(v) / max) * 17).toFixed(1)}`).join(" ");
    const channelClass = String(trace.channel).endsWith("Z") ? "z" : "h";
    return `<article class="monitor-trace-row"><div class="monitor-trace-title"><strong>${escapeHtml(id)}</strong><span>${escapeHtml(trace.channel)} · ${Number(trace.sampleRate).toFixed(0)} Hz</span></div><svg viewBox="0 0 240 40" preserveAspectRatio="none" aria-label="Traza reciente ${escapeHtml(id)}"><line x1="0" y1="20" x2="240" y2="20"></line><polyline class="${channelClass}" points="${points}"></polyline></svg><div class="monitor-trace-foot"><span>Pico: ${Number(trace.peak).toExponential(2)} cuentas</span><span>${escapeHtml(fmtTime(trace.end))}</span></div></article>`;
  }).join("");
}

function renderMonitorHistory() {
  const host = $("monitorEventList");
  if (!state.monitor.events.length) {
    host.innerHTML = '<div class="monitor-empty">Aún no hay soluciones preliminares. Las detecciones individuales no se mostrarán como terremotos sin asociación de varias estaciones.</div>';
    return;
  }
  host.innerHTML = state.monitor.events.map((event, index) => {
    const solution = event.solution || {};
    return `<button type="button" class="monitor-event-card ${index === 0 ? "good" : ""}" data-event-id="${escapeHtml(event.id)}">
      <span class="monitor-event-top"><strong>LOCALIZACIÓN PRELIMINAR · REVISAR</strong><time>${escapeHtml(fmtTime(event.detectedAt))}</time></span>
      <span class="monitor-event-coords">${Number(solution.latitude).toFixed(3)}° · ${Number(solution.longitude).toFixed(3)}°</span>
      <span class="monitor-event-meta">Prof. ${Number(solution.depthKm).toFixed(1)} km · ${event.stationCount} estaciones (umbral ${event.minimumStations || state.monitor.minStations}–${event.maximumStations || state.monitor.maxStations}) · RMS ${Number(solution.rmsSeconds).toFixed(2)} s</span>
      <span class="monitor-event-meta">Origen UTC: ${escapeHtml(fmtTime(solution.originTime))}</span>
      <span class="monitor-event-magnitude">${escapeHtml(magnitudeSummary(event.magnitude))}</span>
      <span class="monitor-event-meta">${escapeHtml(event.reviewStatus || "Candidato experimental")} · Ver en mapa ↗</span>
    </button>`;
  }).join("");
  host.querySelectorAll("[data-event-id]").forEach(button => {
    button.addEventListener("click", () => {
      state.monitor.activeEventId = button.dataset.eventId;
      focusMapOnEvent(button.dataset.eventId);
      renderActiveEventPanel();
    });
  });
  renderActiveEventPanel();
}

function magnitudeSummary(magnitude) {
  if (!magnitude) return "Magnitudes: pendientes";
  const ml = magnitude.ML?.value;
  const mw = magnitude.Mw?.value;
  const mww = magnitude.Mww?.value;
  const parts = [];
  if (ml != null) parts.push(`ML ${Number(ml).toFixed(2)}`);
  if (mw != null) parts.push(`Mw ${Number(mw).toFixed(2)}`);
  if (mww != null) parts.push(`Mww ${Number(mww).toFixed(2)}`);
  if (parts.length) return parts.join(" · ");
  return magnitude.status === "processing" ? "Magnitudes en cálculo" : "Magnitud no disponible · datos insuficientes";
}

function renderActiveEventPanel() {
  const panel = $("activeEventPanel");
  if (!panel) return;
  const event = state.monitor.events.find(row => row.id === state.monitor.activeEventId) || state.monitor.events[0];
  if (!event) {
    $("activeEventStatus").textContent = state.monitor.running ? "MONITOR EN ESCUCHA" : "SIN EVENTO ASOCIADO";
    $("activeEventTime").textContent = "—";
    $("activeEventTitle").textContent = "Esperando una localización preliminar";
    $("activeEventCoordinates").textContent = "Las detecciones aparecerán en sus estaciones reales del mapa.";
    $("activeEventMagnitude").textContent = "—";
    $("activeEventMagnitudeType").textContent = "MAGNITUD";
    $("activeEventDepth").textContent = "—";
    $("activeEventStations").textContent = "0";
    $("activeEventRms").textContent = "—";
    $("activeEventML").textContent = "—";
    $("activeEventMw").textContent = "—";
    $("activeEventMww").textContent = "—";
    $("activeEventMwwSource").classList.add("hidden");
    $("activeEventMwwSource").removeAttribute("href");
    $("activeEventMagState").textContent = "Se requiere respuesta instrumental válida y suficientes estaciones.";
    $("activeEventCenter").disabled = true;
    return;
  }
  const sol = event.solution || {};
  const magnitude = event.magnitude || {};
  const preferred = magnitude.preferred;
  const preferredValue = preferred && magnitude[preferred]?.value != null ? Number(magnitude[preferred].value).toFixed(2) : "—";
  $("activeEventStatus").textContent = "LOCALIZACIÓN PRELIMINAR · REVISAR";
  $("activeEventTime").textContent = fmtTime(sol.originTime || event.detectedAt);
  $("activeEventTitle").textContent = "Epicentro preliminar";
  $("activeEventCoordinates").textContent = `${Number(sol.latitude).toFixed(3)}° · ${Number(sol.longitude).toFixed(3)}° · ${event.id}`;
  $("activeEventMagnitude").textContent = preferredValue;
  $("activeEventMagnitudeType").textContent = preferred || (magnitude.status === "processing" ? "CALCULANDO" : "MAGNITUD");
  $("activeEventDepth").textContent = Number.isFinite(Number(sol.depthKm)) ? `${Number(sol.depthKm).toFixed(1)} km` : "—";
  $("activeEventStations").textContent = String(event.stationCount || 0);
  $("activeEventRms").textContent = Number.isFinite(Number(sol.rmsSeconds)) ? `${Number(sol.rmsSeconds).toFixed(2)} s` : "—";
  $("activeEventML").textContent = magnitude.ML?.value == null ? "—" : Number(magnitude.ML.value).toFixed(2);
  $("activeEventMw").textContent = magnitude.Mw?.value == null ? "—" : Number(magnitude.Mw.value).toFixed(2);
  $("activeEventMww").textContent = magnitude.Mww?.value == null ? "—" : Number(magnitude.Mww.value).toFixed(2);
  const mwwSource = $("activeEventMwwSource");
  if (magnitude.Mww?.value != null && magnitude.Mww?.detailUrl) {
    mwwSource.href = magnitude.Mww.detailUrl;
    mwwSource.classList.remove("hidden");
  } else {
    mwwSource.classList.add("hidden");
    mwwSource.removeAttribute("href");
  }
  $("activeEventMagState").textContent = magnitude.message || magnitude.ML?.message || "Magnitudes en evaluación.";
  $("activeEventCenter").disabled = false;
  $("activeEventCenter").onclick = () => focusMapOnEvent(event.id);
}

function showStationInspector(id) {
  const panel = $("stationInspector");
  const station = state.monitor.stations.find(row => stationId(row) === id);
  if (!panel || !station) return;
  const live = state.monitor.stationState.get(id);
  const trace = state.monitor.traces.get(id);
  $("stationInspectorCode").textContent = id;
  $("stationInspectorStatus").textContent = live ? "RECIBIENDO" : station.status === "activo" ? "ACTIVA REPORTADA" : "SIN RECEPCIÓN";
  $("stationInspectorCoordinates").textContent = `${Number(station.latitude).toFixed(4)}° · ${Number(station.longitude).toFixed(4)}° · ${Number(station.elevation || 0).toFixed(0)} m s.n.m.`;
  $("stationInspectorChannel").textContent = trace?.channel || live?.channel || "—";
  const age = live?.lastTrace ? Math.max(0, (Date.now() - new Date(live.lastTrace).getTime()) / 1000) : null;
  $("stationInspectorLatency").textContent = age == null ? (station.latencySeconds == null ? "—" : `${Math.round(station.latencySeconds)} s · CSN`) : `${age.toFixed(1)} s`;
  $("stationInspectorWaveMeta").textContent = trace ? `${Number(trace.sampleRate).toFixed(0)} Hz · ${fmtTime(trace.end)}` : "Esperando señal";
  const samples = trace?.samples || [];
  const max = Math.max(1e-12, ...samples.map(v => Math.abs(Number(v) || 0)));
  const points = samples.length ? samples.map((v, i) => `${(i / Math.max(1, samples.length - 1) * 260).toFixed(1)},${(27 - (Number(v) / max) * 22).toFixed(1)}`).join(" ") : "0,27 260,27";
  $("stationInspectorWave").setAttribute("points", points);
  $("stationInspectorWave").setAttribute("stroke", trace ? "#a73a00" : "#94a3b8");
  panel.classList.remove("hidden");
}

function closeStationInspector() {
  $("stationInspector")?.classList.add("hidden");
}

function exportMonitorHistory() {
  const payload = {
    application: "SismoAnálisis Chile",
    version: "0.9.0",
    exportDateUTC: new Date().toISOString(),
    monitoring: {
      startedAtUTC: state.monitor.startedAt,
      runningAtExport: state.monitor.running,
      sourceMode: state.monitor.mode || "not-established",
      discoveredStations: state.monitor.stations,
      liveStationState: [...state.monitor.stationState.entries()],
      latestWaveforms: [...state.monitor.traces.entries()],
    },
    picks: state.monitor.picks,
    events: state.monitor.events,
    magnitudeMethods: { ML: "Wood-Anderson 0.8 s; amplitudes P/S; <600 km; corrección de atenuación provisional no calibrada en Chile", Mw: "Ajuste espectral Brune omega-square experimental; no es W-phase", Mww: "Solución W-phase publicada en el catálogo de tensores de momento del CSN; emparejada por origen y ubicación, no calculada por esta app", mwwMatchTolerance: { timeSeconds: 120, distanceKm: 100 }, switchThreshold: 4.5, thresholdNote: "El umbral 4.5 es operativo y no está fijado por el artículo del CSN." },
    warning: "Detecciones, magnitudes y localizaciones automáticas experimentales. No usar como alerta temprana ni como catálogo oficial. El respaldo FDSN es por ventanas y no es transmisión continua.",
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = `sismoanalisis-monitor-${new Date().toISOString().slice(0,10)}.json`;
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
$("mapHomeButton").addEventListener("click", centerChile);
$("mapFullscreenButton").addEventListener("click", toggleMapFullscreen);
$("stationInspectorClose").addEventListener("click", closeStationInspector);
$("stationInspectorShowTraces").addEventListener("click", () => {
  $("stationInspector").classList.add("hidden");
  $("monitorLiveTraces").scrollIntoView({ behavior: "smooth", block: "center" });
});
$("traceAllButton").addEventListener("click", () => { state.monitor.focusStation = null; renderMonitorTraces(); });
$("minStationDetections").addEventListener("change", () => {
  if (state.monitor.running) return toast("Detén el monitor para cambiar los umbrales de localización.");
  if (Number($("minStationDetections").value) > Number($("maxStationDetections").value)) {
    $("maxStationDetections").value = String(Math.max(6, Number($("minStationDetections").value)));
  }
  validateStationThresholds();
});
$("maxStationDetections").addEventListener("change", () => {
  if (state.monitor.running) return toast("Detén el monitor para cambiar los umbrales de localización.");
  if (Number($("maxStationDetections").value) < Number($("minStationDetections").value)) {
    $("minStationDetections").value = $("maxStationDetections").value;
  }
  validateStationThresholds();
});

setDefaultTimes();
updateMonitorAvailability();
validateStationThresholds();
initMap();
renderMap();
renderActiveEventPanel();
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
