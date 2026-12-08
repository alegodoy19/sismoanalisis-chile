const API = "";
const SETTINGS_KEY = "sismoanalisis.preferences";
const HISTORY_KEY = "sismoanalisis.event-history";
const THEME_KEY = "sismoanalisis.theme";
const DEBUG_MODE_KEY = "sismoanalisis.debug-mode";
const DEFAULT_SETTINGS = {
  region: { minlatitude: -60, maxlatitude: -15, minlongitude: -115, maxlongitude: -65 },
  seedlinkEnabled: true,
  maxSeedLinkStations: 32,
  maxFdsnStations: 24,
  fdsnPollIntervalSeconds: 60,
  fdsnWindowSeconds: 180,
  fdsnDelaySeconds: 60,
  filterLowHz: 0.5,
  filterHighHz: 10,
  staSeconds: 0.5,
  ltaSeconds: 8,
  triggerOn: 2.2,
  triggerOff: 1.15,
  minimumCandidateRatio: 2.2,
  associationWindowSeconds: 900,
  maximumRmsSeconds: 2.5,
  maximumAzimuthalGapDegrees: 270,
  minStations: 6,
  excludedStations: [],
  mapBaseLayer: "satellite",
  showInactiveStations: true,
  desktopNotifications: false,
  notificationMinMagnitude: 4.5,
  magnitudeSwitchThreshold: 4.5,
};
function loadSettings() {
  try {
    const raw = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}");
    const merged = { ...DEFAULT_SETTINGS, ...raw, region: { ...DEFAULT_SETTINGS.region, ...(raw.region || {}) } };
    merged.excludedStations = Array.isArray(merged.excludedStations) ? [...new Set(merged.excludedStations.map(x => String(x).trim().toUpperCase()).filter(Boolean))] : [];
    // Acquisition ceilings are platform-controlled; the app samples all available stations up to these limits.
    merged.maxSeedLinkStations = 32;
    merged.maxFdsnStations = 24;
    // The former default (90 s window / 18 s archive lag) queried too close to
    // the live edge. FDSN DataSelect serves archived MiniSEED, which may lag the
    // public SeedLink feed. Migrate only the untouched former defaults.
    if (raw.fdsnArchiveLagMigrated !== true) {
      if (Number(raw.fdsnWindowSeconds) === 90 && Number(raw.fdsnDelaySeconds) === 18) {
        merged.fdsnWindowSeconds = DEFAULT_SETTINGS.fdsnWindowSeconds;
        merged.fdsnDelaySeconds = DEFAULT_SETTINGS.fdsnDelaySeconds;
      } else if (Number(raw.fdsnDelaySeconds) === 18) {
        merged.fdsnDelaySeconds = DEFAULT_SETTINGS.fdsnDelaySeconds;
      }
    }
    merged.fdsnDelaySeconds = Number(merged.fdsnDelaySeconds);
    if (!Number.isInteger(merged.fdsnDelaySeconds) || merged.fdsnDelaySeconds < 30 || merged.fdsnDelaySeconds > 300) {
      merged.fdsnDelaySeconds = DEFAULT_SETTINGS.fdsnDelaySeconds;
    }
    merged.fdsnArchiveLagMigrated = true;
    merged.minStations = Number(merged.minStations);
    if (!Number.isInteger(merged.minStations) || merged.minStations < 2 || merged.minStations > 20) merged.minStations = DEFAULT_SETTINGS.minStations;
    // Migrate untouched legacy detector defaults to the more responsive, network-screened settings.
    if (Number(raw.triggerOn) === 3.5 && Number(raw.triggerOff) === 1.4 && Number(raw.minimumCandidateRatio) === 4) {
      merged.triggerOn = DEFAULT_SETTINGS.triggerOn;
      merged.triggerOff = DEFAULT_SETTINGS.triggerOff;
      merged.minimumCandidateRatio = DEFAULT_SETTINGS.minimumCandidateRatio;
    }
    // One-time sensitivity migration for preferences saved by the earlier
    // default detector; network spatial/temporal association remains the
    // false-positive control, so a single noisy channel cannot create an event.
    if (raw.detectorSensitivityMigrated !== true && Number(raw.triggerOn) === 3.0 && Number(raw.triggerOff) === 1.2 && Number(raw.minimumCandidateRatio) === 3.2) {
      merged.triggerOn = DEFAULT_SETTINGS.triggerOn;
      merged.triggerOff = DEFAULT_SETTINGS.triggerOff;
      merged.minimumCandidateRatio = DEFAULT_SETTINGS.minimumCandidateRatio;
    }
    merged.detectorSensitivityMigrated = true;
    if (raw.detectorSensitivityMigratedToEventMode !== true &&
        Number(raw.triggerOn) === 2.8 && Number(raw.triggerOff) === 1.1 && Number(raw.minimumCandidateRatio) === 2.8) {
      merged.triggerOn = DEFAULT_SETTINGS.triggerOn;
      merged.triggerOff = DEFAULT_SETTINGS.triggerOff;
      merged.minimumCandidateRatio = DEFAULT_SETTINGS.minimumCandidateRatio;
    }
    merged.detectorSensitivityMigratedToEventMode = true;
    // A country-wide network needs a longer P-arrival association window:
    // first arrivals can differ by several minutes between northern and
    // southern Chile. Preserve explicit custom values.
    if (raw.associationWindowMigrated !== true && Number(raw.associationWindowSeconds) === 180) {
      merged.associationWindowSeconds = DEFAULT_SETTINGS.associationWindowSeconds;
    }
    merged.associationWindowMigrated = true;
    if (raw.nationalAssociationWindowMigrated !== true && Number(raw.associationWindowSeconds) === 600) {
      merged.associationWindowSeconds = DEFAULT_SETTINGS.associationWindowSeconds;
    }
    merged.nationalAssociationWindowMigrated = true;
    // One-time migration of the former permissive threshold. The automatic
    // national monitor now requires a multi-station physical origin hypothesis.
    // The automatic national monitor now uses physically coherent origin-time
    // association. Values below five are migrated to six; valid custom values
    // from five upwards are preserved.
    if (merged.minStations < 5) merged.minStations = 6;
    merged.minimumStationsFloorMigrated = true;
    merged.physicalPAssociationMigrated = true;
    // Legacy user-defined maxStations is intentionally ignored: the engine now
    // consumes all stations discovered for the session up to its resource cap.
    if (!["satellite", "topographic"].includes(merged.mapBaseLayer)) merged.mapBaseLayer = "satellite";
    return validateClientSettings(merged);
  } catch (_) {
    return { ...DEFAULT_SETTINGS, region: { ...DEFAULT_SETTINGS.region }, excludedStations: [] };
  }
}
function saveSettingsToStorage(settings) {
  try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); }
  catch (_) { toast("No se pudieron guardar las preferencias en este navegador."); }
}
const state = {
  debugMode: false,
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
  mapLayers: null,
  settings: loadSettings(),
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
    lastStationTrigger: null,
    traces: new Map(),
    cycles: 0,
    lastReceived: null,
    mapHasFit: false,
    focusStation: null,
    lastMapRender: 0,
    minStations: 6,
    maxStations: 64,
    association: { stations: 0, minimum: 6, maximum: 64, picks: 0, rawStations: 0, message: "" },
    excludedStations: new Set(loadSettings().excludedStations),
    debugLog: [],
    lastReportedProcessingError: "",
    lastReportedUnmappedTrace: "",
  },
};

const $ = (id) => document.getElementById(id);
const stationId = (s) => `${s.network}.${s.station}`;
function applyDebugMode(enabled, persist = true) {
  state.debugMode = Boolean(enabled);
  document.body.classList.toggle("debug-mode", state.debugMode);
  const button = $("debugModeToggleButton");
  if (button) {
    button.textContent = state.debugMode ? "Ocultar diagnóstico" : "⌁ Detrás del sistema";
    button.setAttribute("aria-pressed", state.debugMode ? "true" : "false");
    button.title = state.debugMode ? "Ocultar estaciones, trazas y telemetría" : "Mostrar estaciones, trazas, fases y registro de procesamiento";
  }
  if (persist) {
    try { localStorage.setItem(DEBUG_MODE_KEY, state.debugMode ? "1" : "0"); } catch (_) {}
  }
  if (!state.debugMode) closeStationInspector();
  renderMap();
  renderMonitorHistory();
  renderActiveEventPanel();
  if (state.debugMode) {
    renderMonitorStationStatus();
    renderMonitorTraces();
    renderDebugLog();
    renderDebugRuntimeStats();
    checkSourceDiagnostics();
    checkEngineDiagnostics();
  }
}
function toggleDebugMode() {
  applyDebugMode(!state.debugMode);
}
function pushDebugMessage(level, message, at = new Date().toISOString()) {
  const clean = String(message || "").trim();
  if (!clean) return;
  state.monitor.debugLog.unshift({ level: String(level || "info"), message: clean.slice(0, 420), at });
  state.monitor.debugLog = state.monitor.debugLog.slice(0, 100);
  if (state.debugMode) renderDebugLog();
}
function renderDebugLog() {
  const host = $("debugLogList");
  if (!host) return;
  if (!state.monitor.debugLog.length) {
    host.innerHTML = '<div class="monitor-empty">Todavía no hay mensajes técnicos en esta sesión.</div>';
    return;
  }
  host.innerHTML = state.monitor.debugLog.slice(0, 60).map(row =>
    `<div class="debug-log-row ${escapeHtml(row.level)}"><time>${escapeHtml(fmtTime(row.at))}</time><strong>${escapeHtml(row.level.toUpperCase())}</strong><span>${escapeHtml(row.message)}</span></div>`
  ).join("");
}
function renderDebugRuntimeStats(data = state.monitor.telemetry || {}) {
  const host = $("debugRuntimeStats");
  if (!host) return;
  const rows = [
    ["Modo de adquisición", data.mode === "seedlink" ? "SeedLink" : data.mode === "fdsn_poll" ? "FDSN por ventanas" : "Sin adquisición"],
    ["Paquetes recibidos", Number(data.tracePackets || 0).toLocaleString("es-CL")],
    ["Paquetes sin estación asociada", Number(data.unmappedTracePackets || 0)],
    ["Estaciones recibiendo", Number(data.activeStations || 0)],
    ["Evaluaciones del detector", Number(data.detectorEvaluations || 0).toLocaleString("es-CL")],
    ["Fases candidatas", Number(data.detectedPicks || 0)],
    ["Fases S pendientes de P", Number(data.pendingSPhaseCandidates || 0)],
    ["Asociaciones", Number(data.networkCandidates || 0)],
    ["Errores de procesamiento", Number(data.processingErrors || 0)],
    ["Último dato UTC", data.lastDataUTC ? fmtTime(data.lastDataUTC) : "Sin muestras"],
  ];
  host.innerHTML = rows.map(([label, value]) => `<div class="debug-runtime-cell"><small>${escapeHtml(label)}</small><strong>${escapeHtml(value)}</strong></div>`).join("");
  if (data.lastUnmappedTrace) {
    const message = String(data.lastUnmappedTrace);
    if (message !== state.monitor.lastReportedUnmappedTrace) {
      state.monitor.lastReportedUnmappedTrace = message;
      pushDebugMessage("warning", `Paquete sin metadatos: ${message}`);
    }
  }
  if (data.lastProcessingError) {
    const error = String(data.lastProcessingError);
    if (error !== state.monitor.lastReportedProcessingError) {
      state.monitor.lastReportedProcessingError = error;
      pushDebugMessage("error", `Último error del detector: ${error}`);
    }
  }
}
async function checkEngineDiagnostics() {
  const host = $("debugEngineStatus");
  if (!host || !state.debugMode) return;
  host.textContent = "Consultando motores científicos instalados en Render…";
  try {
    const response = await fetch(`${API}/api/diagnostics/engines`, { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
    const engines = data.engines || {};
    const rows = [
      ["Asociación automática", engines.association],
      ["Señales / MiniSEED", engines.waveform],
      ["Tiempos de viaje", engines.travelTimes],
      ["Detector de fases", engines.picker],
      ["Picker neuronal", engines.mlPicker],
    ];
    host.innerHTML = `<div class="debug-source-status">${rows.map(([label, engine]) => {
      const available = Boolean(engine?.available);
      const detail = engine?.version ? `v${engine.version}` : (engine?.mode || (available ? "disponible" : "no instalado"));
      const suffix = engine?.note ? ` · ${engine.note}` : (engine?.error ? ` · ${engine.error}` : "");
      return `<span class="debug-source-pill ${available ? "ok" : "fail"}" title="${escapeHtml(label + suffix)}">${escapeHtml(label)}: ${escapeHtml(detail)}</span>`;
    }).join("")}</div><p>Ruta automática desplegada: <strong>${escapeHtml(data.pipeline || "no identificada")}</strong></p>`;
    const assoc = engines.association || {};
    if (data.pipelineReady) {
      pushDebugMessage("info", `Cadena científica lista: ObsPy ${engines.waveform?.version || ""} · PyOcto ${assoc.version || ""} · TauP disponible.`);
    } else {
      const missing = [engines.waveform, assoc, engines.travelTimes]
        .filter(engine => !engine?.available)
        .map(engine => engine?.name || "motor desconocido");
      pushDebugMessage("error", `Pipeline científico NO listo. Faltan: ${missing.join(", ") || "dependencias"}. La asociación no publicará eventos con el motor antiguo.`);
    }
    if (state.debugMode) renderDebugLog();
  } catch (error) {
    host.textContent = `No se pudo consultar el estado de los motores: ${error.message}`;
    pushDebugMessage("error", `Diagnóstico de motores: ${error.message}`);
  }
}

async function checkSourceDiagnostics() {
  const host = $("debugSourceStatus");
  if (!host || !state.debugMode) return;
  host.textContent = "Comprobando conectividad con servicios FDSN del CSN…";
  try {
    const response = await fetch(`${API}/api/health/sources`, { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
    const services = data.services || {};
    const labels = { station: "Inventario FDSN", dataselect: "Formas de onda FDSN", availability: "Disponibilidad FDSN", seedlinkCandidate: "Puerto SeedLink candidato" };
    host.innerHTML = Object.entries(labels).map(([key, label]) => {
      const item = services[key] || {};
      let value = item.ok ? "ACCESIBLE" : `ERROR ${escapeHtml(item.error || item.httpStatus || "sin respuesta")}`;
      if (key === "seedlinkCandidate") value = item.ok ? "TCP ABIERTO · FALTA VALIDAR PAQUETES" : "NO DISPONIBLE · USAR FDSN";
      return `<span class="debug-source-pill ${item.ok ? "ok" : "fail"}" title="${escapeHtml(item.note || item.message || item.error || "")}">${escapeHtml(label)}: ${value}</span>`;
    }).join("");
    pushDebugMessage(data.csnConnected ? "info" : "error", `Diagnóstico FDSN: ${Object.entries(services).map(([key, item]) => `${key}=${item.ok ? "OK" : item.error || item.httpStatus || "sin respuesta"}`).join(" · ")}`);
  } catch (error) {
    host.textContent = `No se pudo comprobar FDSN: ${error.message}`;
    pushDebugMessage("error", `Diagnóstico de fuentes: ${error.message}`);
  }
}

async function checkAcquisitionDiagnostics() {
  const host = $("debugAcquisitionStatus");
  const button = $("debugAcquisitionCheck");
  if (!host || !state.debugMode) return;
  if (button) { button.disabled = true; button.textContent = "Probando…"; }
  host.textContent = "Consultando inventario, disponibilidad y descarga MiniSEED real desde el servidor desplegado…";
  try {
    const response = await fetch(`${API}/api/diagnostics/acquisition`, { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
    const svc = data.services || {};
    const net = data.network || {};
    const avail = data.availability || {};
    const ds = data.dataSelect || {};
    const pill = (label, ok, detail) => `<span class="debug-source-pill ${ok ? "ok" : "fail"}" title="${escapeHtml(detail || "")}">${escapeHtml(label)}: ${escapeHtml(detail || (ok ? "OK" : "SIN RESPUESTA"))}</span>`;
    const svcRows = [
      pill("Inventario", !!svc.station?.ok, svc.station?.version || svc.station?.error || "no probado"),
      pill("DataSelect API", !!svc.dataselect?.ok, svc.dataselect?.version || svc.dataselect?.error || "no probado"),
      pill("Availability API", !!svc.availability?.ok, svc.availability?.version || svc.availability?.error || "no probado"),
      pill("Red", !!net.ok, `${Number(net.selected?.length || 0)} estaciones seleccionadas · ${Number(net.activeInMonitor || 0)} reportadas activas`),
      pill("Archivo", !!avail.ok && Number(avail.spanCount || 0) > 0,
        `${Number(avail.spanCount || 0)} segmentos · ${Number(avail.queriedSelections || 0)} selecciones GET · último ${avail.latestEndUTC || avail.error || "sin segmentos"}`),
      pill("MiniSEED", !!ds.ok, `${Number(ds.traceCount || 0)} trazas · ${Number(ds.sampleCount || 0).toLocaleString("es-CL")} muestras`),
      pill("SeedLink TCP", !!data.seedlink?.ok, data.seedlink?.message || data.seedlink?.error || "sin respuesta"),
    ];
    host.innerHTML = `<div class="debug-source-status">${svcRows.join("")}</div><p>${escapeHtml(ds.message || "Sin resultado de DataSelect.")}</p>`;
    pushDebugMessage(data.ok ? "info" : "error", `Prueba real de adquisición: ${ds.traceCount || 0} trazas / ${ds.sampleCount || 0} muestras; Availability=${avail.spanCount ?? "sin dato"} segmentos; SeedLink TCP=${data.seedlink?.ok ? "abierto" : "cerrado"}.`);
    (ds.errors || []).slice(0, 8).forEach(item => pushDebugMessage("error", `Adquisición ${item.station || "CSN"}: ${item.message}`));
    (avail.errors || []).slice(0, 8).forEach(item => pushDebugMessage("error", `Availability ${item.selection || "CSN"}: ${item.message}`));
    if (!data.ok && avail.spanCount > 0) {
      pushDebugMessage("warning", `El archivo reporta cobertura hasta ${avail.latestEndUTC || "una fecha no identificada"}, pero DataSelect no devolvió MiniSEED utilizable.`);
    } else if (avail.ok && Number(avail.spanCount || 0) === 0) {
      pushDebugMessage("warning", "Availability respondió correctamente, pero no encontró segmentos en las selecciones consultadas durante los últimos 30 minutos.");
    }
    renderDebugLog();
  } catch (error) {
    host.textContent = `Falló la prueba de adquisición: ${error.message}`;
    pushDebugMessage("error", `Prueba de adquisición: ${error.message}`);
    renderDebugLog();
  } finally {
    if (button) { button.disabled = false; button.textContent = "Probar muestras reales"; }
  }
}
function applyTheme(theme, persist = true) {
  const selected = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = selected;
  document.body.dataset.theme = selected;
  const button = $("themeToggleButton");
  if (button) {
    button.textContent = selected === "dark" ? "☀ Modo claro" : "☾ Modo oscuro";
    button.setAttribute("aria-label", selected === "dark" ? "Cambiar a modo claro" : "Cambiar a modo oscuro");
    button.title = button.getAttribute("aria-label");
  }
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", selected === "dark" ? "#101a24" : "#f4f7f8");
  if (persist) { try { localStorage.setItem(THEME_KEY, selected); } catch (_) {} }
}
function toggleTheme() {
  applyTheme(document.body.dataset.theme === "dark" ? "light" : "dark");
}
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
  const byStation = new Map();
  for (const pick of picks) {
    const id = `${pick.network}.${pick.station}`;
    if (!byStation.has(id)) byStation.set(id, new Set());
    byStation.get(id).add(String(pick.phase).toUpperCase());
  }
  const twoStationReady = byStation.size === 2 && [...byStation.values()].every(phases => phases.has("P")) && picks.some(p => String(p.phase).toUpperCase() === "S");
  const networkReady = byStation.size >= 3 && picks.filter(p => String(p.phase).toUpperCase() === "P").length >= 3 && picks.some(p => String(p.phase).toUpperCase() === "S");
  $("locateButton").disabled = !(twoStationReady || networkReady);
}

function selectPhase(phase) {
  state.activePhase = phase;
  $("pickP").classList.toggle("active-p", phase === "P");
  $("pickS").classList.toggle("active-s", phase === "S");
}

async function calculateLocation() {
  const picks = collectPicks();
  const manualStations = new Map();
  for (const pick of picks) {
    const id = `${pick.network}.${pick.station}`;
    if (!manualStations.has(id)) manualStations.set(id, new Set());
    manualStations.get(id).add(String(pick.phase).toUpperCase());
  }
  const twoStationReady = manualStations.size === 2 && [...manualStations.values()].every(phases => phases.has("P")) && picks.some(p => String(p.phase).toUpperCase() === "S");
  const networkReady = manualStations.size >= 3 && picks.filter(p => String(p.phase).toUpperCase() === "P").length >= 3 && picks.some(p => String(p.phase).toUpperCase() === "S");
  if (!twoStationReady && !networkReady) return toast("Se requieren fases P en ambas estaciones y al menos una S; con tres o más estaciones se requieren tres P y una S.");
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
  // Restore the user's saved basemap preference after each page load.
  state.mapLayers = { satellite, topographic };
  (state.settings.mapBaseLayer === "topographic" ? topographic : satellite).addTo(state.map);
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
  if (state.debugMode) sourceStations.forEach((station) => {
    const lat = Number(station.latitude), lon = Number(station.longitude);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
    const id = stationId(station);
    const live = state.monitor.stationState.get(id);
    const receivedAt = live?.lastTrace ? new Date(live.lastTrace).getTime() : 0;
    const excluded = state.monitor.excludedStations.has(id);
    const receiving = !excluded && receivedAt && now - receivedAt < 120000;
    const reportedActive = !excluded && station.status === "activo" && Number(station.latencySeconds) <= 180;
    if (!excluded && !state.settings.showInactiveStations && !receiving && !reportedActive) return;
    const color = excluded ? "#697681" : receiving ? "#28c78b" : reportedActive ? "#f4bc52" : "#7f909d";
    const marker = L.circleMarker([lat, lon], {
      radius: excluded ? 3 : receiving ? 6 : reportedActive ? 5 : 3.5,
      color: color,
      fillColor: color,
      fillOpacity: excluded ? 0.35 : receiving ? 0.95 : reportedActive ? 0.78 : 0.55,
      weight: receiving ? 2 : 1,
    }).bindPopup(`<div class="map-popup"><strong>${escapeHtml(id)}</strong><br>${lat.toFixed(3)}°, ${lon.toFixed(3)}°<br>${excluded ? "Excluida para adquisición" : receiving ? `Recibiendo ${escapeHtml(live.channel || "datos")}` : reportedActive ? `Reportada activa · ${Math.round(station.latencySeconds)} s` : "Sin recepción reciente"}<br><span>${(station.channels || []).map(c => escapeHtml(c.channel)).join(" · ")}</span></div>`);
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
  (state.debugMode ? (state.monitor.picks || []) : []).forEach((pick) => {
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
    if (event.status === "network_candidate" || !event.solution) {
      (event.stationLocations || []).forEach(station => {
        const stationLat = Number(station.latitude), stationLon = Number(station.longitude);
        if (!Number.isFinite(stationLat) || !Number.isFinite(stationLon)) return;
        L.circleMarker([stationLat, stationLon], {
          radius: 12, color: "#fff2d3", weight: 2, fillColor: "#e7a94f", fillOpacity: 0.26,
        }).bindPopup(`<strong>Posible actividad · ${escapeHtml(station.network)}.${escapeHtml(station.station)}</strong><br>Fases asociadas: ${escapeHtml((station.phases || []).join(" / "))}<br>El epicentro aún no ha sido calculado.`).addTo(state.solutionLayer);
        bounds.push([stationLat, stationLon]);
      });
      return;
    }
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

  if (state.debugMode && state.solution && !events.length) {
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
    return;
  }
  const locations = (event.stationLocations || []).map(row => [Number(row.latitude), Number(row.longitude)])
    .filter(point => point.every(Number.isFinite));
  if (locations.length) {
    state.map.fitBounds(locations, { padding: [80, 80], maxZoom: 6 });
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
}

function applySettingsToForm() {
  const cfg = state.settings;
  const fields = {
    cfgMinLat: cfg.region.minlatitude, cfgMaxLat: cfg.region.maxlatitude,
    cfgMinLon: cfg.region.minlongitude, cfgMaxLon: cfg.region.maxlongitude,
    cfgSeedStations: 64, cfgFdsnStations: 48,
    cfgFdsnPoll: cfg.fdsnPollIntervalSeconds, cfgFdsnWindow: cfg.fdsnWindowSeconds,
    cfgFdsnDelay: cfg.fdsnDelaySeconds, cfgFilterLow: cfg.filterLowHz,
    cfgFilterHigh: cfg.filterHighHz, cfgSta: cfg.staSeconds, cfgLta: cfg.ltaSeconds,
    cfgTriggerOn: cfg.triggerOn, cfgTriggerOff: cfg.triggerOff,
    cfgCandidateRatio: cfg.minimumCandidateRatio, cfgAssociationWindow: cfg.associationWindowSeconds,
    cfgMaxRms: cfg.maximumRmsSeconds, cfgMaxGap: cfg.maximumAzimuthalGapDegrees,
    cfgMinStations: cfg.minStations,
    cfgMapLayer: cfg.mapBaseLayer, cfgNotifyMagnitude: cfg.notificationMinMagnitude,
    cfgMagnitudeThreshold: cfg.magnitudeSwitchThreshold,
  };
  Object.entries(fields).forEach(([id, value]) => { if ($(id)) $(id).value = String(value); });
  const magnitudeThreshold = Number(cfg.magnitudeSwitchThreshold || 4.5).toFixed(1);
  if ($("mlBranchThreshold")) $("mlBranchThreshold").textContent = `ML preliminar < ${magnitudeThreshold}`;
  if ($("mwBranchThreshold")) $("mwBranchThreshold").textContent = `ML preliminar ≥ ${magnitudeThreshold}`;
  if ($("magnitudeThresholdNote")) $("magnitudeThresholdNote").textContent = `El umbral ${magnitudeThreshold} es configurable y operativo para esta aplicación; no es un corte oficial del CSN.`;
  if ($("cfgSeedlinkEnabled")) $("cfgSeedlinkEnabled").checked = cfg.seedlinkEnabled;
  if ($("cfgShowInactive")) $("cfgShowInactive").checked = cfg.showInactiveStations;
  if ($("cfgNotifications")) $("cfgNotifications").checked = cfg.desktopNotifications;
  if ($("minStationDetections")) $("minStationDetections").value = String(cfg.minStations);
}
function readSettingsForm() {
  const number = id => Number($(id).value);
  return {
    ...state.settings,
    region: { minlatitude: number("cfgMinLat"), maxlatitude: number("cfgMaxLat"), minlongitude: number("cfgMinLon"), maxlongitude: number("cfgMaxLon") },
    maxSeedLinkStations: 32, maxFdsnStations: 24,
    fdsnPollIntervalSeconds: number("cfgFdsnPoll"), fdsnWindowSeconds: number("cfgFdsnWindow"),
    fdsnDelaySeconds: number("cfgFdsnDelay"), seedlinkEnabled: $("cfgSeedlinkEnabled").checked,
    filterLowHz: number("cfgFilterLow"), filterHighHz: number("cfgFilterHigh"),
    staSeconds: number("cfgSta"), ltaSeconds: number("cfgLta"),
    triggerOn: number("cfgTriggerOn"), triggerOff: number("cfgTriggerOff"),
    minimumCandidateRatio: number("cfgCandidateRatio"),
    associationWindowSeconds: number("cfgAssociationWindow"), maximumRmsSeconds: number("cfgMaxRms"),
    maximumAzimuthalGapDegrees: number("cfgMaxGap"), minStations: number("cfgMinStations"),
    mapBaseLayer: $("cfgMapLayer").value,
    notificationMinMagnitude: number("cfgNotifyMagnitude"),
    magnitudeSwitchThreshold: number("cfgMagnitudeThreshold"),
    showInactiveStations: $("cfgShowInactive").checked,
    desktopNotifications: $("cfgNotifications").checked,
  };
}
function validateClientSettings(cfg) {
  const numeric = [cfg.region.minlatitude,cfg.region.maxlatitude,cfg.region.minlongitude,cfg.region.maxlongitude,
    cfg.fdsnPollIntervalSeconds,cfg.fdsnWindowSeconds,cfg.fdsnDelaySeconds,
    cfg.filterLowHz,cfg.filterHighHz,cfg.staSeconds,cfg.ltaSeconds,cfg.triggerOn,cfg.triggerOff,cfg.minimumCandidateRatio,
    cfg.associationWindowSeconds,cfg.maximumRmsSeconds,cfg.maximumAzimuthalGapDegrees,cfg.minStations,cfg.notificationMinMagnitude,cfg.magnitudeSwitchThreshold];
  if (numeric.some(value => !Number.isFinite(Number(value)))) throw new Error("Completa todos los parámetros con valores numéricos válidos.");
  if (!(cfg.region.minlatitude < cfg.region.maxlatitude && cfg.region.minlongitude < cfg.region.maxlongitude && cfg.region.minlatitude >= -90 && cfg.region.maxlatitude <= 90 && cfg.region.minlongitude >= -180 && cfg.region.maxlongitude <= 180)) throw new Error("La región geográfica no es válida.");
  const integerSettings = [cfg.fdsnPollIntervalSeconds,cfg.fdsnWindowSeconds,cfg.fdsnDelaySeconds,cfg.associationWindowSeconds,cfg.minStations];
  if (integerSettings.some(value => !Number.isInteger(Number(value)))) throw new Error("Los límites de estaciones y tiempos deben ser números enteros.");

  if (cfg.fdsnPollIntervalSeconds < 30 || cfg.fdsnPollIntervalSeconds > 180 || cfg.fdsnWindowSeconds < 30 || cfg.fdsnWindowSeconds > 300 || cfg.fdsnDelaySeconds < 30 || cfg.fdsnDelaySeconds > 300) throw new Error("Revisa los intervalos FDSN; el retardo admite entre 30 y 300 segundos.");
  if (cfg.filterLowHz < 0.05 || cfg.filterLowHz > 5 || cfg.filterHighHz < 1 || cfg.filterHighHz > 20 || cfg.filterLowHz >= cfg.filterHighHz) throw new Error("El filtro debe tener frecuencias válidas y la superior mayor que la inferior.");
  if (cfg.staSeconds < 0.2 || cfg.staSeconds > 2 || cfg.ltaSeconds < 4 || cfg.ltaSeconds > 30 || cfg.ltaSeconds <= cfg.staSeconds) throw new Error("Las ventanas LTA y STA no son válidas.");
  if (cfg.triggerOn < 1.8 || cfg.triggerOn > 10 || cfg.triggerOff < 1 || cfg.triggerOff > 4 || cfg.triggerOff >= cfg.triggerOn) throw new Error("Los umbrales STA/LTA no son válidos.");
  if (cfg.minimumCandidateRatio < 1.8 || cfg.minimumCandidateRatio > 10) throw new Error("La relación STA/LTA mínima debe estar entre 1,8 y 10.");
  if (cfg.minStations < 5 || cfg.minStations > 20) throw new Error("El mínimo de estaciones debe estar entre 5 y 20.");
  if (cfg.associationWindowSeconds < 120 || cfg.associationWindowSeconds > 1500 || cfg.maximumRmsSeconds < 0.8 || cfg.maximumRmsSeconds > 4 || cfg.maximumAzimuthalGapDegrees < 120 || cfg.maximumAzimuthalGapDegrees > 300) throw new Error("La ventana de asociación debe estar entre 120 y 1500 s; revisa también los límites de calidad.");
  if (cfg.notificationMinMagnitude < 2 || cfg.notificationMinMagnitude > 9.5 || cfg.magnitudeSwitchThreshold < 3.5 || cfg.magnitudeSwitchThreshold > 6.5) throw new Error("Los umbrales de detección y magnitud están fuera de rango.");
  return cfg;
}
function openSettings() {
  applySettingsToForm();
  const dialog = $("settingsDialog");
  if (dialog && !dialog.open) dialog.showModal();
}
function saveSettings() {
  try {
    const cfg = validateClientSettings(readSettingsForm());
    state.settings = cfg;
    state.monitor.excludedStations = new Set(cfg.excludedStations || []);
    saveSettingsToStorage(cfg);
    $("minStationDetections").value = String(cfg.minStations);
    if (!state.monitor.running) {
      state.monitor.minStations = cfg.minStations;
      state.monitor.maxStations = 64;
      state.monitor.association.minimum = cfg.minStations;
      state.monitor.association.maximum = Math.max(2, state.monitor.stations.length || 64);
    }
    if (state.mapLayers && state.map) {
      const current = cfg.mapBaseLayer === "topographic" ? state.mapLayers.topographic : state.mapLayers.satellite;
      const other = cfg.mapBaseLayer === "topographic" ? state.mapLayers.satellite : state.mapLayers.topographic;
      if (state.map.hasLayer(other)) state.map.removeLayer(other);
      if (!state.map.hasLayer(current)) current.addTo(state.map);
    }
    updateAssociationOverlay();
    renderMap();
    renderMonitorStationStatus();
    $("settingsDialog").close();
    toast(state.monitor.running
      ? "Configuración guardada. Los parámetros de adquisición y detección se aplicarán al reiniciar el monitor."
      : "Configuración guardada en este navegador.");
    if (cfg.desktopNotifications && "Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }
  } catch (error) {
    toast(error.message);
  }
}
function exportSettings() {
  const blob = new Blob([JSON.stringify(state.settings, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a"); a.href = url; a.download = "configuracion-sismoanalisis.json";
  document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(url);
}
function importSettingsFile(file) {
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    try {
      const imported = JSON.parse(String(reader.result || "{}"));
      const data = validateClientSettings({ ...DEFAULT_SETTINGS, ...imported, region: { ...DEFAULT_SETTINGS.region, ...(imported.region || {}) } });
      state.settings = data; saveSettingsToStorage(data); applySettingsToForm(); toast("Configuración importada. Pulsa Guardar configuración para aplicarla.");
    } catch (error) { toast(`No se pudo importar la configuración: ${error.message}`); }
  };
  reader.readAsText(file);
}
function restoreDefaultSettings() {
  state.settings = { ...DEFAULT_SETTINGS, region: { ...DEFAULT_SETTINGS.region }, excludedStations: [] };
  applySettingsToForm(); toast("Valores predeterminados cargados. Guarda para confirmarlos.");
}
function restoreMonitorHistory() {
  try {
    const history = JSON.parse(localStorage.getItem(HISTORY_KEY) || "{}");
    state.monitor.events = Array.isArray(history.events) ? history.events.slice(0, 50) : [];
    state.monitor.picks = Array.isArray(history.picks) ? history.picks.slice(0, 300) : [];
    const now = Date.now();
    let changed = false;
    // A persisted network candidate is not an active solve. Expire old markers
    // instead of showing a stale "magnitude pending" card across browser sessions.
    for (const event of state.monitor.events) {
      if (event?.status !== "network_candidate" || event?.solution) continue;
      const detected = Date.parse(event.detectedAt || event.createdAt || "");
      if (!Number.isFinite(detected) || now - detected > 10 * 60 * 1000) {
        event.status = "candidate_expired";
        event.locationAttempt = {
          ...(event.locationAttempt || {}), status: "expired", terminal: true,
          message: "Candidata archivada: no se obtuvo localización dentro de 10 minutos. No se calculó magnitud porque no hay epicentro válido."
        };
        event.magnitude = {
          status: "not_calculated", ML: null, Mw: null, Mww: null, preferred: null,
          message: "No calculada: la candidata expiró sin una localización epicentral válida."
        };
        changed = true;
      }
    }
    state.monitor.activeEventId = state.monitor.events[0]?.id || null;
    if (changed) persistMonitorHistory();
  } catch (_) { state.monitor.events = []; state.monitor.picks = []; }
}
function persistMonitorHistory() {
  try {
    const events = state.monitor.events.slice(0, 50).map(event => ({
      ...event,
      picks: (event.picks || []).slice(0, 40),
    }));
    localStorage.setItem(HISTORY_KEY, JSON.stringify({ events, picks: state.monitor.picks.slice(0, 300) }));
  } catch (_) { /* Browser storage may be full; export remains available. */ }
}
function notifyEventMagnitude(event) {
  const magnitude = event?.magnitude;
  const preferred = magnitude?.preferred;
  const value = preferred && magnitude?.[preferred]?.value != null ? Number(magnitude[preferred].value) : null;
  if (!state.settings.desktopNotifications || value == null || value < state.settings.notificationMinMagnitude) return;
  if ("Notification" in window && Notification.permission === "granted") {
    try { new Notification(`Evento sísmico preliminar · ${preferred} ${value.toFixed(1)}`, { body: `${Number(event.solution?.latitude).toFixed(2)}°, ${Number(event.solution?.longitude).toFixed(2)}° · ${event.stationCount || 0} estaciones` }); } catch (_) {}
  }
}

function monitorWsUrl() {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const cfg = state.settings;
  const params = new URLSearchParams({
    minStations: String(state.monitor.minStations), maxStations: "32",
    minlatitude: String(cfg.region.minlatitude), maxlatitude: String(cfg.region.maxlatitude),
    minlongitude: String(cfg.region.minlongitude), maxlongitude: String(cfg.region.maxlongitude),
    seedlinkEnabled: String(cfg.seedlinkEnabled), maxSeedLinkStations: "32",
    maxFdsnStations: "24", fdsnPollIntervalSeconds: String(cfg.fdsnPollIntervalSeconds),
    fdsnWindowSeconds: String(cfg.fdsnWindowSeconds), fdsnDelaySeconds: String(cfg.fdsnDelaySeconds),
    filterLowHz: String(cfg.filterLowHz), filterHighHz: String(cfg.filterHighHz),
    staSeconds: String(cfg.staSeconds), ltaSeconds: String(cfg.ltaSeconds),
    triggerOn: String(cfg.triggerOn), triggerOff: String(cfg.triggerOff),
    minimumCandidateRatio: String(cfg.minimumCandidateRatio),
    associationWindowSeconds: String(cfg.associationWindowSeconds),
    maximumRmsSeconds: String(cfg.maximumRmsSeconds),
    maximumAzimuthalGapDegrees: String(cfg.maximumAzimuthalGapDegrees),
    magnitudeSwitchThreshold: String(cfg.magnitudeSwitchThreshold),
    excludedStations: (cfg.excludedStations || []).join(","),
  });
  return `${scheme}//${location.host}/ws/monitor?${params.toString()}`;
}

function validateStationThresholds() {
  const minEl = $("minStationDetections");
  const minValue = Number(minEl?.value || 6);
  if (!Number.isInteger(minValue) || minValue < 5 || minValue > 20) {
    toast("El mínimo debe estar entre 5 y 20 estaciones.");
    return false;
  }
  state.monitor.minStations = minValue;
  state.monitor.maxStations = 64; // server-side cap; actual maximum is set from discovered stations
  state.settings.minStations = minValue;
  saveSettingsToStorage(state.settings);
  state.monitor.association.minimum = minValue;
  state.monitor.association.maximum = Math.max(2, state.monitor.stations.length || 64);
  updateAssociationOverlay();
  return true;
}

function updateAssociationOverlay() {
  const association = state.monitor.association || {};
  const minimum = Number(association.minimum || state.monitor.minStations || 6);
  const maximum = Number(association.maximum || state.monitor.stations.length || state.monitor.maxStations || 64);
  const count = Math.min(Number(association.stations || 0), maximum);
  const percent = Math.max(0, Math.min(100, (count / Math.max(1, minimum)) * 100));
  const countEl = $("mapAssociationCount");
  const titleEl = $("mapAssociationTitle");
  const hintEl = $("mapAssociationHint");
  const bar = $("mapAssociationProgress");
  if (countEl) countEl.textContent = `${count} / ${minimum}`;
  const rawStations = Number(association.rawStations || 0);
  if (titleEl) titleEl.textContent = count >= minimum ? "Coherencia de origen encontrada" : (rawStations > 0 ? "Validando tiempos de llegada" : "Esperando señales P");
  if (hintEl) hintEl.textContent = count >= minimum
    ? `Se encontró una hipótesis con ${count} estaciones. El motor está refinando el epicentro y verificando residuales.`
    : rawStations > 0
      ? `${rawStations} estaciones han generado candidatos P, pero todavía no forman una secuencia compatible con un mismo origen. No se declara un evento.`
      : `Se necesitan al menos ${minimum} estaciones con tiempos de llegada coherentes, no solo activaciones STA/LTA.`;
  if (bar) bar.style.width = `${percent}%`;
  const overlay = $("mapAssociationOverlay");
  if (overlay) overlay.classList.toggle("ready", count >= minimum);
}

function startMonitor() {
  if (state.monitor.running) return;
  if (!validateStationThresholds()) return;
  state.monitor.startedAt = new Date().toISOString();
  state.monitor.mode = "";
  pushDebugMessage("info", "Se inició una nueva sesión de vigilancia.");
  state.monitor.stations = [];
  state.monitor.stationState.clear();
  // Keep the local event archive across monitor sessions; only live telemetry is reset.
  state.monitor.picks = state.monitor.picks.filter(p => Date.now() - new Date(p.time).getTime() < 24 * 3600 * 1000).slice(0, 300);
  state.monitor.activeEventId = state.monitor.events[0]?.id || null;
  state.monitor.traces.clear();
  state.monitor.cycles = 0;
  state.monitor.lastReceived = null;
  state.monitor.mapHasFit = false;
  state.monitor.focusStation = null;
  state.monitor.association = { stations: 0, minimum: state.monitor.minStations, maximum: Math.max(5, state.monitor.stations.length || 64), picks: 0, rawStations: 0, message: "" };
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
    pushDebugMessage("error", "Error del canal WebSocket de monitoreo.");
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
  pushDebugMessage("info", "Se detuvo la sesión de vigilancia.");
  $("monitorModeBadge").textContent = "DETENIDO";
  $("monitorModeBadge").className = "monitor-mode-badge";
  persistMonitorHistory();
  setStatus("monitorStatus", `Monitor detenido. Estaciones descubiertas: ${state.monitor.stations.length}; fases candidatas: ${state.monitor.picks.length}; eventos preliminares: ${state.monitor.events.length}.`, "");
}

function handleMonitorMessage(message) {
  const type = message.type;
  if (type === "status") {
    if (["fallback", "processing_warning", "seedlink_error", "seedlink_closed", "discovering", "subscribing", "streaming"].includes(message.status)) {
      pushDebugMessage(["fallback", "processing_warning", "seedlink_error", "seedlink_closed"].includes(message.status) ? "warning" : "info", message.message || message.status);
    }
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
      $("mapFeedLabel").textContent = live ? "SEÑAL EN VIVO" : "ARCHIVO FDSN · RETRASADO";
      setStatus("monitorStatus", message.message || "Adquisición iniciada.", live ? "success" : "");
    } else if (message.status === "fallback") {
      $("mapFeedLabel").textContent = "CAMBIANDO A ARCHIVO";
      setStatus("monitorStatus", message.message || "SeedLink no disponible; activando respaldo FDSN.", "");
    } else {
      setStatus("monitorStatus", message.message || message.status || "Estado actualizado.", "");
    }
    return;
  }
  if (type === "stations") {
    state.monitor.stations = message.stations || [];
    const automaticMaximum = Number(message.meta?.automaticEventStationMaximum || state.monitor.stations.length || 64);
    state.monitor.maxStations = Math.max(state.monitor.minStations, automaticMaximum);
    state.monitor.association.maximum = state.monitor.maxStations;
    updateAssociationOverlay();
    state.stations = state.monitor.stations.map((s) => ({
      ...s,
      channels: (s.channels || []).map((c) => ({ ...c, response: false })),
    }));
    if (state.debugMode) {
      renderStationList();
      renderMap(true);
      renderMonitorStationStatus();
    }
    const meta = message.meta || {};
    $("monitorNetworkSummary").textContent = `${meta.inventoryStations ?? state.stations.length} estaciones disponibles · ${meta.activeStationsInMonitor ?? 0} reportadas activas por CSN`;
    $("monitorStationCount").textContent = String(state.monitor.stations.length);
    setStatus("monitorStatus", `Descubrimiento completado: ${state.monitor.stations.length} estaciones aptas para adquisición en la región de Chile.`, "success");
    return;
  }
  if (type === "telemetry") {
    state.monitor.telemetry = message;
    const active = Number(message.activeStations || 0);
    const traces = Number(message.tracePackets || 0);
    const detections = Number(message.detectedPicks || 0);
    const candidates = Number(message.networkCandidates || 0);
    const inventoryCount = state.monitor.stations.length;
    $("monitorNetworkSummary").textContent = `${inventoryCount} estaciones inventariadas · ${active} recibiendo datos · ${traces.toLocaleString("es-CL")} trazas procesadas · ${detections} detecciones de fase · ${candidates} asociaciones activas`;
    if (message.lastDataUTC) $("monitorLastRun").textContent = new Date(message.lastDataUTC).toISOString().slice(11, 19);
    if (state.debugMode) {
      renderDebugRuntimeStats(message);
      const hasCandidateOrEvent = state.monitor.events.length > 0;
      if (!hasCandidateOrEvent && !state.monitor.picks.length) {
        setStatus("monitorStatus", traces
          ? `Llegan datos desde ${active} estaciones (${traces.toLocaleString("es-CL")} trazas); el detector ha evaluado ${Number(message.detectorEvaluations || 0).toLocaleString("es-CL")} ventanas y aún no asocia fases.`
          : "La sesión está abierta, pero todavía no llega ninguna traza. Revisa el modo de adquisición y los errores de fuente.",
          traces ? "success" : "error");
      } else if (!hasCandidateOrEvent && state.monitor.picks.length) {
        setStatus("monitorStatus", `${detections} detecciones de fase registradas. Se está esperando coincidencia temporal y espacial en al menos ${state.monitor.minStations} estaciones.`, "success");
      }
    }
    return;
  }
  if (type === "trace") {
    const id = `${message.network}.${message.station}`;
    state.monitor.traces.set(id, message);
    state.monitor.stationState.set(id, { lastTrace: message.end, channel: message.channel, status: "activo", ratioPeak: message.ratioPeak || 0 });
    state.monitor.lastReceived = new Date().toISOString();
    const lastRender = Date.now() - state.monitor.lastMapRender > 4000;
    if (lastRender) {
      if (state.debugMode) {
        renderMonitorStationStatus();
        renderMap();
      }
      state.monitor.lastMapRender = Date.now();
    }
    if (state.debugMode && (!state.monitor.focusStation || state.monitor.focusStation === id)) renderMonitorTraces();
    $("monitorLastRun").textContent = new Date().toISOString().slice(11,19);
    $("mapFeedLabel").textContent = state.monitor.running ? (state.monitor.mode === "seedlink" ? "SEÑAL EN VIVO" : "ARCHIVO FDSN · RETRASADO") : "MONITOR DETENIDO";
    return;
  }
  if (type === "pick") {
    const pick = message.pick;
    if (!pick) return;
    const when = new Date(pick.time).getTime();
    const duplicate = state.monitor.picks.some((old) => old.network === pick.network && old.station === pick.station && old.phase === pick.phase && Math.abs(new Date(old.time).getTime() - when) <= 5000);
    if (!duplicate) state.monitor.picks.unshift({ ...pick, confirmed: false, receivedAt: new Date().toISOString() });
    state.monitor.picks = state.monitor.picks.slice(0, 300);
    if (!duplicate) {
      state.monitor.lastStationTrigger = { ...pick, receivedAt: new Date().toISOString() };
      pushDebugMessage("pick", `Fase ${pick.phase} en ${pick.network}.${pick.station} · ${fmtTime(pick.time)} · relación STA/LTA ${Number(pick.candidateRatio || 0).toFixed(2)}.`);
    }
    persistMonitorHistory();
    updateMonitorMetrics();
    if (state.debugMode) {
      setStatus("monitorStatus", `Detección ${pick.phase} en ${pick.network}.${pick.station} · ${fmtTime(pick.time)}. Evaluando coherencia con otras estaciones.`, "success");
      renderMonitorStationStatus();
      renderMap();
      renderMonitorHistory();
    }
    return;
  }
  if (type === "candidate") {
    const candidate = message.candidate;
    if (!candidate?.id) return;
    const existingIndex = state.monitor.events.findIndex(row => row.id === candidate.id);
    const isNewCandidate = existingIndex < 0;
    if (existingIndex >= 0) state.monitor.events[existingIndex] = candidate;
    else state.monitor.events.unshift(candidate);
    state.monitor.events = state.monitor.events.slice(0, 50);
    state.monitor.activeEventId = candidate.id;
    persistMonitorHistory();
    renderMonitorHistory();
    renderActiveEventPanel();
    updateMonitorMetrics();
    renderMap();
    const count = Number(candidate.stationCount || 0);
    const pCount = Number(candidate.pCount || count);
    const attemptMessage = candidate.locationAttempt?.message || (count >= 3
      ? "Intentando epicentro preliminar con profundidad fijada a 10 km; la profundidad real requiere fases S observadas."
      : "Esperando más estaciones con llegadas P compatibles.");
    pushDebugMessage("event", `Posible actividad asociada: ${count} estaciones · ${pCount} fases P · ${attemptMessage} · ID ${candidate.id}.`);
    setStatus("monitorStatus", `POSIBLE ACTIVIDAD SÍSMICA: ${count} estaciones con fase P compatible. ${attemptMessage}`, "success");
    if (isNewCandidate) toast(`Posible sismo: detecciones compatibles en ${count} estaciones.`);
    return;
  }
  if (type === "event") {
    if (!message.event) return;
    const sameEvent = state.monitor.events.findIndex(old => old.id === message.event.id);
    const isNewEvent = sameEvent < 0;
    if (sameEvent >= 0) state.monitor.events[sameEvent] = message.event;
    else state.monitor.events.unshift(message.event);
    state.monitor.events = state.monitor.events.slice(0, 50);
    state.monitor.activeEventId = message.event.id;
    persistMonitorHistory();
    state.solution = message.event.solution;
    renderMonitorHistory();
    renderActiveEventPanel();
    updateMonitorMetrics();
    renderMap();
    const rms = Number(message.event.solution?.rmsSeconds);
    setStatus("monitorStatus", `Epicentro preliminar: ${Number(message.event.solution?.latitude).toFixed(3)}°, ${Number(message.event.solution?.longitude).toFixed(3)}° · ${message.event.stationCount} estaciones · RMS ${Number.isFinite(rms) ? `${rms.toFixed(2)} s` : "pendiente"}.`, "success");
    if (isNewEvent) toast("Se generó una localización preliminar experimental.");
    pushDebugMessage("event", `Localización preliminar ${message.event.id}: ${Number(message.event.solution?.latitude).toFixed(3)}°, ${Number(message.event.solution?.longitude).toFixed(3)}°; profundidad ${Number(message.event.solution?.depthKm).toFixed(1)} km (fijada si es P-only).`);
    return;
  }
  if (type === "magnitude") {
    const event = state.monitor.events.find(row => row.id === message.eventId);
    if (event) {
      event.magnitude = message.magnitude || {};
      persistMonitorHistory();
      notifyEventMagnitude(event);
      if (state.monitor.activeEventId === event.id || !state.monitor.activeEventId) {
        state.monitor.activeEventId = event.id;
      }
      renderMonitorHistory();
      renderActiveEventPanel();
      renderMap();
      const preferred = event.magnitude?.preferred;
      pushDebugMessage(event.magnitude?.status === "error" ? "error" : "magnitude", event.magnitude?.message || "Evaluación de magnitud recibida.");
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
    $("monitorLastRun").textContent = new Date().toISOString().slice(11,19);
    if (message.status !== "ok" && message.message) {
      pushDebugMessage(message.status === "error" ? "error" : "warning", message.message);
      if (state.debugMode) setStatus("monitorStatus", message.message, message.status === "error" ? "error" : "");
    }
    (message.batchErrors || []).forEach(row => pushDebugMessage("error", `Lote FDSN (${(row.stations || []).join(", ")}): ${row.message}`));
    if (state.debugMode) renderDebugLog();
    return;
  }
  if (type === "association") {
    state.monitor.association = {
      stations: Number(message.stations || 0),
      minimum: Number(message.minimum || state.monitor.minStations),
      maximum: Number(message.maximum || state.monitor.maxStations),
      picks: Number(message.picks || 0),
      rawStations: Number(message.rawStations || 0),
      candidateStations: Number(message.candidateStations || message.rawStations || 0),
      message: String(message.message || ""),
    };
    updateAssociationOverlay();
    if (["localizando", "sin_solucion", "debil"].includes(message.status)) {
      const level = message.status === "localizando" ? "info" : "warning";
      pushDebugMessage(level, message.message || `Estado de localización: ${message.status}.`);
      if (state.debugMode) renderDebugLog();
      const engineLabel = String(message.engine || "").toLowerCase() === "pyocto" ? "PyOcto" : "motor de asociación";
      setStatus("monitorStatus", message.message || `La asociación está en evaluación con ${engineLabel}.`, message.status === "localizando" ? "success" : "");
    }
    return;
  }
  if (type === "error") {
    pushDebugMessage("error", message.message || "Error del monitor.");
    if (state.debugMode) renderDebugLog();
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
    host.innerHTML = '<div class="monitor-empty">Esperando el descubrimiento automático de estaciones.</div>';
    if ($("stationManagerShown")) $("stationManagerShown").textContent = "0 visibles";
    return;
  }
  const query = ($("monitorStationSearch")?.value || "").trim().toLowerCase();
  const filter = $("monitorStationFilter")?.value || "all";
  const sorted = [...rows].sort((a, b) => {
    const aa = state.monitor.stationState.has(stationId(a)) ? 0 : a.status === "activo" ? 1 : 2;
    const bb = state.monitor.stationState.has(stationId(b)) ? 0 : b.status === "activo" ? 1 : 2;
    return aa - bb || String(a.network).localeCompare(String(b.network)) || String(a.station).localeCompare(String(b.station));
  });
  const filtered = sorted.filter(row => {
    const id = stationId(row);
    const live = state.monitor.stationState.get(id);
    const age = live?.lastTrace ? Date.now() - new Date(live.lastTrace).getTime() : Infinity;
    const receiving = age < 120000;
    const reported = row.status === "activo";
    const excluded = state.monitor.excludedStations.has(id);
    const matchesText = !query || `${id} ${row.network} ${row.station}`.toLowerCase().includes(query);
    const matchesFilter = filter === "all" || (filter === "excluded" && excluded) || (filter === "receiving" && receiving && !excluded) || (filter === "reported" && reported && !receiving && !excluded) || (filter === "quiet" && !receiving && !reported && !excluded);
    return matchesText && matchesFilter;
  });
  if ($("stationManagerShown")) $("stationManagerShown").textContent = `${filtered.length} visibles de ${rows.length}`;
  if ($("stationManagerExcluded")) $("stationManagerExcluded").textContent = `${state.monitor.excludedStations.size} excluidas`;
  host.innerHTML = filtered.slice(0, 150).map(row => {
    const id = stationId(row);
    const live = state.monitor.stationState.get(id);
    const liveAge = live?.lastTrace ? Date.now() - new Date(live.lastTrace).getTime() : Infinity;
    const receiving = liveAge < 120000;
    const excluded = state.monitor.excludedStations.has(id);
    const reported = row.status === "activo";
    const status = excluded ? "EXCLUIDA" : receiving ? `RECIBIENDO · ${escapeHtml(live.channel)}` : reported ? `CSN · ${Math.round(row.latencySeconds || 0)} s` : "SIN RECEPCIÓN";
    const cls = excluded ? "excluded" : receiving ? "candidate" : reported ? "quiet" : "problem";
    const latency = live?.lastTrace ? `${Math.max(0, liveAge / 1000).toFixed(1)} s` : row.latencySeconds == null ? "latencia —" : `${Math.round(row.latencySeconds)} s · CSN`;
    return `<div class="monitor-station-row ${excluded ? "station-excluded" : ""}">
      <button type="button" class="station-row-main" data-inspect-station="${escapeHtml(id)}"><span><strong>${escapeHtml(id)}</strong><small>${Number(row.latitude).toFixed(2)}°, ${Number(row.longitude).toFixed(2)}° · ${latency}</small></span><span class="monitor-station-pill ${cls}">${status}</span></button>
      <button type="button" class="station-row-toggle" data-toggle-station="${escapeHtml(id)}" aria-label="${excluded ? "Reincorporar" : "Excluir"} ${escapeHtml(id)}">${excluded ? "＋" : "−"}</button>
    </div>`;
  }).join("") || '<div class="monitor-empty">No hay estaciones que coincidan con el filtro actual.</div>';
  host.querySelectorAll("[data-inspect-station]").forEach(button => button.addEventListener("click", () => {
    const id = button.dataset.inspectStation;
    const row = state.monitor.stations.find(item => stationId(item) === id);
    if (row && state.map) state.map.flyTo([row.latitude, row.longitude], Math.max(state.map.getZoom(), 6), { duration: 0.55 });
    showStationInspector(id);
  }));
  host.querySelectorAll("[data-toggle-station]").forEach(button => button.addEventListener("click", () => toggleStationExclusion(button.dataset.toggleStation)));
}
function toggleStationExclusion(id) {
  if (state.monitor.excludedStations.has(id)) state.monitor.excludedStations.delete(id);
  else state.monitor.excludedStations.add(id);
  state.settings.excludedStations = [...state.monitor.excludedStations].sort();
  saveSettingsToStorage(state.settings);
  renderMonitorStationStatus();
  renderMap();
  if (!$("stationInspector").classList.contains("hidden") && $("stationInspectorCode").textContent === id) showStationInspector(id);
  toast(state.monitor.running ? "Preferencia guardada; la exclusión se aplicará al reiniciar el monitor." : "Estado de inclusión de estación actualizado.");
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
    return `<article class="monitor-trace-row" data-trace-station="${escapeHtml(id)}" role="button" tabindex="0" aria-label="Abrir inspector de estación ${escapeHtml(id)}"><div class="monitor-trace-title"><strong>${escapeHtml(id)}</strong><span>${escapeHtml(trace.channel)} · ${Number(trace.sampleRate).toFixed(0)} Hz</span></div><svg viewBox="0 0 240 40" preserveAspectRatio="none" aria-label="Traza reciente ${escapeHtml(id)}"><line x1="0" y1="20" x2="240" y2="20"></line><polyline class="${channelClass}" points="${points}"></polyline></svg><div class="monitor-trace-foot"><span>Pico: ${Number(trace.peak).toExponential(2)} cuentas</span><span>${escapeHtml(fmtTime(trace.end))}</span></div></article>`;
  }).join("");
  host.querySelectorAll("[data-trace-station]").forEach(row => {
    const open = () => showStationInspector(row.dataset.traceStation);
    row.addEventListener("click", open);
    row.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
    });
  });
}

function renderMonitorHistory() {
  const host = $("monitorEventList");
  if (!state.monitor.events.length) {
    host.innerHTML = '<div class="monitor-empty event-empty-state"><span class="event-empty-symbol">⌁</span><strong>Sin eventos candidatos todavía</strong><span>La vigilancia continúa; un evento aparecerá cuando varias estaciones registren señales compatibles.</span></div>';
    return;
  }
  host.innerHTML = state.monitor.events.map((event, index) => {
    const solution = event.solution || {};
    if (event.status === "network_candidate" || !event.solution) {
      const stations = (event.stationLocations || []).map(row => `${row.network}.${row.station}`).join(" · ");
      const terminal = ["location_failed", "candidate_expired"].includes(event.status)
        || event.locationAttempt?.terminal === true;
      const magLine = terminal
        ? "Magnitud no calculada · localización no resuelta"
        : (event.magnitude?.status === "processing" ? "Magnitud en cálculo" : "Sin magnitud · esperando epicentro preliminar");
      const headline = terminal ? "CANDIDATA SIN LOCALIZACIÓN" : "POSIBLE ACTIVIDAD SÍSMICA · EN EVALUACIÓN";
      return `<button type="button" class="monitor-event-card candidate ${index === 0 ? "good" : ""}" data-event-id="${escapeHtml(event.id)}">
        <span class="monitor-event-top"><strong>${headline}</strong><time>${escapeHtml(fmtTime(event.detectedAt))}</time></span>
        <span class="monitor-event-coords">${Number(event.stationCount || 0)} estaciones asociadas</span>
        <span class="monitor-event-meta">${Number(event.pCount || 0)} fases P · ${Number(event.sCount || 0)} fases S · mínimo ${Number(event.minimumStations || state.monitor.minStations)}</span>
        <span class="monitor-event-magnitude">${magLine}</span>
        <span class="monitor-event-meta">${escapeHtml(event.magnitude?.message || event.locationAttempt?.message || event.reviewStatus || "Esperando fases adicionales")}</span>
        <span class="monitor-event-meta">${escapeHtml(stations)} · Ver estaciones en mapa ↗</span>
      </button>`;
    }
    return `<button type="button" class="monitor-event-card ${index === 0 ? "good" : ""}" data-event-id="${escapeHtml(event.id)}">
      <span class="monitor-event-top"><strong>LOCALIZACIÓN PRELIMINAR · REVISAR</strong><time>${escapeHtml(fmtTime(event.detectedAt))}</time></span>
      <span class="monitor-event-coords">${Number(solution.latitude).toFixed(3)}° · ${Number(solution.longitude).toFixed(3)}°</span>
      <span class="monitor-event-meta">Prof. ${Number(solution.depthKm).toFixed(1)} km · ${event.stationCount} estaciones · RMS ${Number(solution.rmsSeconds).toFixed(2)} s</span>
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
  if (magnitude.status === "not_calculated") return "Magnitud no calculada · falta localización válida";
  return magnitude.status === "processing" ? "Magnitudes en cálculo" : "Magnitud no disponible · datos insuficientes";
}

function renderActiveEventPanel() {
  const panel = $("activeEventPanel");
  if (!panel) return;
  const event = state.monitor.events.find(row => row.id === state.monitor.activeEventId) || state.monitor.events[0];
  if (!event) {
    panel.classList.add("hidden");
    panel.classList.remove("candidate-active");
    return;
  }
  panel.classList.remove("hidden");
  const sol = event.solution || {};
  const magnitude = event.magnitude || {};
  if (event.status === "network_candidate" || !event.solution) {
    panel.classList.add("candidate-active");
    const locationTerminal = ["location_failed", "candidate_expired"].includes(event.status)
      || event.locationAttempt?.terminal === true;
    const stationCount = Number(event.stationCount || 0);
    const stationNames = (event.stationLocations || []).map(row => `${row.network}.${row.station}`).join(" · ");
    $("activeEventStatus").textContent = locationTerminal ? "CANDIDATA · LOCALIZACIÓN NO RESUELTA" : "POSIBLE ACTIVIDAD SÍSMICA · ASOCIACIÓN P";
    $("activeEventTime").textContent = fmtTime(event.firstArrival || event.detectedAt);
    $("activeEventTitle").textContent = locationTerminal ? "Candidata sin epicentro calculado" : "Detección de red en evaluación";
    $("activeEventCoordinates").textContent = `${stationCount} estaciones con llegadas compatibles · ${stationNames || event.id}`;
    $("activeEventMagnitude").textContent = "—";
    $("activeEventMagnitudeType").textContent = locationTerminal ? "NO CALCULADA" : "SIN EPICENTRO";
    $("activeEventDepth").textContent = "—";
    $("activeEventStations").textContent = String(stationCount);
    $("activeEventRms").textContent = "—";
    $("activeEventML").textContent = "—";
    $("activeEventMw").textContent = "—";
    $("activeEventMww").textContent = "—";
    $("activeEventMwwSource").classList.add("hidden");
    $("activeEventMwwSource").removeAttribute("href");
    const diagnosticHost = $("activeEventDiagnosticRows");
    if (diagnosticHost) diagnosticHost.innerHTML = (event.stationLocations || []).map(row =>
      `<div class="active-event-diagnostic-row"><strong>${escapeHtml(row.network)}.${escapeHtml(row.station)}</strong><span>Fases: ${escapeHtml((row.phases || []).join(" / "))}</span><small>${Number(row.latitude).toFixed(3)}°, ${Number(row.longitude).toFixed(3)}°</small></div>`
    ).join("") || "Esperando estaciones asociadas.";
    const attempt = event.magnitude?.message || event.locationAttempt?.message || (Number(event.stationCount || 0) >= 5
      ? "La asociación de red está validada. Se está intentando una solución horizontal preliminar; la profundidad seguirá fijada a 10 km hasta disponer de fases S en tres estaciones independientes."
      : "El sistema está validando la coherencia espacio-temporal de las llegadas P. Todavía no existe una solución sísmica.");
    $("activeEventMagState").textContent = locationTerminal
      ? `${attempt} No se asignará una magnitud sin una ubicación epicentral válida.`
      : `${attempt} Esta alerta indica actividad candidata, no un terremoto confirmado.`;
    $("activeEventCenter").disabled = false;
    $("activeEventCenter").onclick = () => focusMapOnEvent(event.id);
    return;
  }
  panel.classList.remove("candidate-active");
  const preferred = magnitude.preferred;
  const preferredValue = preferred && magnitude[preferred]?.value != null ? Number(magnitude[preferred].value).toFixed(2) : "—";
  const eventStationCount = Number(sol.usedStations || event.stationCount || 0);
  $("activeEventStatus").textContent = eventStationCount <= 2
    ? (sol.depthConstrained ? "LOCALIZACIÓN CON DOS ESTACIONES · PROFUNDIDAD FIJADA" : "LOCALIZACIÓN CON DOS ESTACIONES · PROFUNDIDAD ESTIMADA · BAJA CONFIANZA")
    : (sol.depthConstrained ? "LOCALIZACIÓN HORIZONTAL · PROFUNDIDAD FIJADA" : "LOCALIZACIÓN PRELIMINAR · REVISAR");
  $("activeEventTime").textContent = fmtTime(sol.originTime || event.detectedAt);
  $("activeEventTitle").textContent = "Epicentro preliminar";
  $("activeEventCoordinates").textContent = `${Number(sol.latitude).toFixed(3)}° · ${Number(sol.longitude).toFixed(3)}° · ${event.id}`;
  $("activeEventMagnitude").textContent = preferredValue;
  $("activeEventMagnitudeType").textContent = preferred || (magnitude.status === "processing" ? "CALCULANDO" : "MAGNITUD");
  $("activeEventDepth").textContent = Number.isFinite(Number(sol.depthKm))
    ? `${Number(sol.depthKm).toFixed(1)} km${sol.depthConstrained ? " · fijada" : ""}` : "—";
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
  const diag = magnitude.diagnostics || {};
  const diagnosticLine = diag.eventStations != null
    ? ` Datos: ${diag.stationsWithWaveformBuffers || 0}/${diag.eventStations} estaciones con trazas · ${diag.velocityCorrectedChannels || 0} canales VEL · ${diag.displacementCorrectedChannels || 0} canales DISP · ${magnitude.stationsWithWoodAndersonAmplitude || 0} estaciones con amplitud WA.`
    : "";
  const refinementNote = event.locationRefinement?.message ? ` ${event.locationRefinement.message}` : "";
  const weakLocationNote = sol.depthConstrained
    ? " Profundidad fijada a 10 km por falta de fases suficientes; no es una profundidad medida."
    : (eventStationCount <= 2 ? " Profundidad estimada con dos estaciones P/S; solución de muy baja confianza." : "");
  $("activeEventMagState").textContent = (magnitude.message || magnitude.ML?.message || "Magnitudes en evaluación.") + diagnosticLine + weakLocationNote + refinementNote;
  const diagnosticHost = $("activeEventDiagnosticRows");
  if (diagnosticHost) {
    const rows = Array.isArray(magnitude.stationDetails) ? magnitude.stationDetails : [];
    diagnosticHost.innerHTML = rows.length ? rows.map(row => {
      const station = `${row.network || ""}.${row.station || ""}`;
      const status = row.status || "sin diagnóstico";
      const channels = `${Number(row.channelsVelocityCorrected || 0)} VEL · ${Number(row.channelsDisplacementCorrected || 0)} DISP / ${Number(row.channelsAvailable || 0)} canales`;
      const wa = `${Number(row.woodAndersonHorizontalAmplitudes || 0)} amplitudes WA`;
      const failures = (row.responseFailures || []).slice(0, 2).map(item => item.reason || item.channel || "fallo de respuesta").join(" · ");
      const metadataFailure = row.stationXMLRequest || "";
      const detail = [metadataFailure, failures, row.message].filter(Boolean).slice(0, 2).join(" · ");
      return `<div class="active-event-diagnostic-row"><strong>${escapeHtml(station)}</strong><span>${escapeHtml(status)} · ${escapeHtml(channels)} · ${escapeHtml(wa)}</span><small>${escapeHtml(detail || "Sin errores registrados.")}</small></div>`;
    }).join("") : "<span>El motor aún no ha generado un diagnóstico de respuesta instrumental.</span>";
  }
  $("activeEventCenter").disabled = false;
  $("activeEventCenter").onclick = () => focusMapOnEvent(event.id);
}

function showStationInspector(id) {
  if (!state.debugMode) return;
  const panel = $("stationInspector");
  const station = state.monitor.stations.find(row => stationId(row) === id);
  if (!panel || !station) return;
  const live = state.monitor.stationState.get(id);
  const trace = state.monitor.traces.get(id);
  const excluded = state.monitor.excludedStations.has(id);
  $("stationInspectorCode").textContent = id;
  $("stationInspectorStatus").textContent = excluded ? "EXCLUIDA" : live ? "RECIBIENDO" : station.status === "activo" ? "ACTIVA REPORTADA" : "SIN RECEPCIÓN";
  $("stationInspectorCoordinates").textContent = `${Number(station.latitude).toFixed(4)}° · ${Number(station.longitude).toFixed(4)}° · ${Number(station.elevation || 0).toFixed(0)} m s.n.m.`;
  $("stationInspectorChannel").textContent = trace?.channel || live?.channel || "—";
  const age = live?.lastTrace ? Math.max(0, (Date.now() - new Date(live.lastTrace).getTime()) / 1000) : null;
  $("stationInspectorLatency").textContent = age == null ? (station.latencySeconds == null ? "—" : `${Math.round(station.latencySeconds)} s · CSN`) : `${age.toFixed(1)} s`;
  $("stationInspectorWaveMeta").textContent = trace ? `${Number(trace.sampleRate).toFixed(0)} Hz · ${fmtTime(trace.end)}` : "Esperando señal";
  $("stationInspectorFilterMeta").textContent = `${Number(state.settings.filterLowHz).toFixed(2)}–${Number(state.settings.filterHighHz).toFixed(1)} Hz`;
  const setPolyline = (id, source, maxScale, color) => {
    const values = source || [];
    const maximum = Math.max(maxScale || 1e-12, ...values.map(v => Math.abs(Number(v) || 0)));
    const points = values.length ? values.map((v, i) => `${(i / Math.max(1, values.length - 1) * 260).toFixed(1)},${(27 - (Number(v) / maximum) * 22).toFixed(1)}`).join(" ") : "0,27 260,27";
    $(id).setAttribute("points", points);
    $(id).setAttribute("stroke", values.length ? color : "#94a3b8");
  };
  setPolyline("stationInspectorWave", trace?.samples, 1e-12, "#a73a00");
  setPolyline("stationInspectorFilteredWave", trace?.filteredSamples || trace?.samples, 1e-12, "#087f83");
  const ratios = trace?.ratioSamples || [];
  const ratioMax = Math.max(5, Number(trace?.triggerOn || state.settings.triggerOn) * 1.5, ...ratios.map(v => Number(v) || 0));
  const ratioPoints = ratios.length ? ratios.map((v, i) => `${(i / Math.max(1, ratios.length - 1) * 260).toFixed(1)},${(48 - Math.min(1, Number(v) / ratioMax) * 43).toFixed(1)}`).join(" ") : "0,48 260,48";
  $("stationInspectorRatioWave").setAttribute("points", ratioPoints);
  $("stationInspectorRatioMeta").textContent = `Pico ${Number(trace?.ratioPeak || 0).toFixed(2)} · umbral ${Number(trace?.triggerOn || state.settings.triggerOn).toFixed(1)}`;
  const lastPick = state.monitor.picks.filter(p => `${p.network}.${p.station}` === id).sort((a,b) => new Date(b.time)-new Date(a.time))[0];
  $("stationInspectorLastPick").textContent = lastPick ? `Última detección: fase ${lastPick.phase} · ${fmtTime(lastPick.time)} · STA/LTA ${Number(lastPick.candidateRatio || 0).toFixed(2)}` : "Sin detecciones recientes";
  $("stationInspectorToggleEnabled").textContent = excluded ? "Reincorporar estación" : "Excluir estación";
  panel.classList.remove("hidden");
}


function closeStationInspector() {
  $("stationInspector")?.classList.add("hidden");
}

function exportMonitorHistory() {
  const payload = {
    application: "SismoAnálisis Chile",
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
    magnitudeMethods: { ML: "Wood-Anderson 0.8 s; amplitudes P/S; <600 km; corrección de atenuación provisional no calibrada en Chile", Mw: "Ajuste espectral Brune omega-square experimental; no es W-phase", Mww: "Solución W-phase publicada en el catálogo de tensores de momento del CSN; emparejada por origen y ubicación, no calculada por esta app", mwwMatchTolerance: { timeSeconds: 120, distanceKm: 100 }, switchThreshold: state.settings.magnitudeSwitchThreshold, thresholdNote: `El umbral ${Number(state.settings.magnitudeSwitchThreshold).toFixed(1)} es operativo y configurable; no está fijado por el artículo del CSN.` },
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
  if (state.monitor.running) return toast("Detén el monitor para cambiar el mínimo de estaciones.");
  validateStationThresholds();
});

$("settingsButton").addEventListener("click", openSettings);
$("themeToggleButton")?.addEventListener("click", toggleTheme);
$("debugModeToggleButton")?.addEventListener("click", toggleDebugMode);
$("debugLogClear")?.addEventListener("click", () => { state.monitor.debugLog = []; renderDebugLog(); });
$("debugSourceCheck")?.addEventListener("click", () => { checkSourceDiagnostics(); checkEngineDiagnostics(); });
$("debugAcquisitionCheck")?.addEventListener("click", checkAcquisitionDiagnostics);
$("settingsClose").addEventListener("click", () => $("settingsDialog").close());
$("settingsCancel").addEventListener("click", () => $("settingsDialog").close());
$("settingsSave").addEventListener("click", saveSettings);
$("settingsExport").addEventListener("click", exportSettings);
$("settingsImportButton").addEventListener("click", () => $("settingsImportFile").click());
$("settingsImportFile").addEventListener("change", event => importSettingsFile(event.target.files?.[0]));
$("settingsReset").addEventListener("click", restoreDefaultSettings);
$("monitorStationSearch").addEventListener("input", renderMonitorStationStatus);
$("monitorStationFilter").addEventListener("change", renderMonitorStationStatus);
$("stationInspectorToggleEnabled").addEventListener("click", () => toggleStationExclusion($("stationInspectorCode").textContent));
restoreMonitorHistory();
applyTheme((() => { try { return localStorage.getItem(THEME_KEY) || "light"; } catch (_) { return "light"; } })(), false);
applyDebugMode((() => { try { return localStorage.getItem(DEBUG_MODE_KEY) === "1"; } catch (_) { return false; } })(), false);
applySettingsToForm();
state.monitor.minStations = Math.max(5, state.settings.minStations);
state.monitor.maxStations = 64;
state.monitor.association.minimum = state.monitor.minStations;
state.monitor.association.maximum = 64;
state.monitor.excludedStations = new Set(state.settings.excludedStations || []);
setDefaultTimes();
updateMonitorAvailability();
validateStationThresholds();
renderMonitorHistory();
renderActiveEventPanel();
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
