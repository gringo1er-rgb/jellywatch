const state = {
  authenticated: false,
  currentTab: "live",
  historyMode: "playbacks",
  pollTimer: null,
  map: null,
  mapLayer: null,
  tileLayer: null,
  mapStyle: "dark",
  lastSessions: [],
  showIdleSessions: localStorage.getItem("jellywatch_show_idle") !== "false",
  showHistoryPins: localStorage.getItem("jellywatch_show_history_pins") === "true",
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function escJs(str) {
  return esc(String(str ?? "").replace(/\\/g, "\\\\").replace(/'/g, "\\'"));
}

function fmtDate(iso) {
  if (!iso) return "--";
  try {
    return new Intl.DateTimeFormat("fr-FR", {
      dateStyle: "short",
      timeStyle: "medium",
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

function fmtDuration(seconds) {
  const s = Math.max(0, Number(seconds || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m > 0) return `${m}m ${String(sec).padStart(2, "0")}s`;
  return `${sec}s`;
}

function showToast(msg, isError = false) {
  const box = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${isError ? "error" : ""}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

async function api(url, options = {}) {
  const resp = await fetch(url, {
    credentials: "same-origin",
    headers: options.body instanceof FormData ? {} : { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  let data = null;
  try { data = await resp.json(); } catch {}
  if (resp.status === 401 && !url.includes("/api/auth/")) {
    showLogin();
    throw new Error("Session expirée");
  }
  if (!resp.ok) {
    throw new Error((data && data.detail) || `Erreur HTTP ${resp.status}`);
  }
  return data;
}

function setAppVersion(version) {
  if (!version) return;
  document.querySelectorAll("[data-version]").forEach((el) => {
    el.textContent = version.startsWith("v") ? version : `v${version}`;
  });
}

function showLogin(defaultUrl = "http://jellyfin:8096") {
  state.authenticated = false;
  if (state.pollTimer) clearInterval(state.pollTimer);
  document.getElementById("app-view").classList.add("hidden");
  document.getElementById("login-view").classList.remove("hidden");
  const urlInput = document.getElementById("login-url");
  if (!urlInput.value) urlInput.value = defaultUrl;
}

function showApp(me) {
  state.authenticated = true;
  setAppVersion(me.version);
  document.getElementById("login-view").classList.add("hidden");
  document.getElementById("app-view").classList.remove("hidden");
  document.getElementById("admin-user-pill").textContent = `Admin : ${me.username}`;
  if (me.server_name) {
    document.getElementById("server-badge").textContent = me.server_name;
  }
  initMapIfNeeded();
  refreshAll(true);
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(() => {
    if (state.authenticated && state.currentTab === "live") {
      loadLiveSessions(false);
    }
  }, 6000);
}

function switchTab(tabName, options = {}) {
  state.currentTab = tabName;
  document.querySelectorAll(".tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
    p.classList.toggle("hidden", p.id !== `tab-${tabName}`);
  });
  if (options.skipLoad) return;
  if (tabName === "live") {
    loadLiveSessions(false);
    setTimeout(() => state.map && state.map.invalidateSize(), 80);
  } else if (tabName === "history") {
    loadUsersFilter();
    loadHistory();
  } else if (tabName === "alerts") {
    loadAlerts();
  } else if (tabName === "settings") {
    loadSettings();
  }
}
window.switchTab = switchTab;

function initMapIfNeeded() {
  if (state.map || typeof L === "undefined") return;
  const mapEl = document.getElementById("live-map");
  if (!mapEl) return;
  state.map = L.map(mapEl, { zoomControl: true }).setView([46.6, 2.5], 5);
  setMapStyle(state.mapStyle);
  state.mapLayer = L.layerGroup().addTo(state.map);

  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(() => {
      if (state.map) state.map.invalidateSize();
    });
    ro.observe(mapEl);
  }
  requestAnimationFrame(() => state.map && state.map.invalidateSize());
  setTimeout(() => state.map && state.map.invalidateSize(), 250);
}

function setMapStyle(style) {
  state.mapStyle = style === "osm" ? "osm" : "dark";
  const mapEl = document.getElementById("live-map");
  if (mapEl) {
    mapEl.classList.toggle("map-dark", state.mapStyle === "dark");
  }
  if (!state.map) return;
  if (!state.tileLayer) {
    state.tileLayer = L.tileLayer(`/api/tiles/osm/{z}/{x}/{y}.png`, {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 18,
    }).addTo(state.map);
  }
}

async function refreshAll(forceRefresh = false) {
  await loadLiveSessions(forceRefresh);
  if (state.currentTab === "history") await loadHistory();
  if (state.currentTab === "alerts") await loadAlerts();
  if (state.currentTab === "settings") await loadSettings();
}

async function loadLiveSessions(forceRefresh = false) {
  try {
    const data = await api(`/api/sessions${forceRefresh ? "?refresh=true" : ""}`);
    if (data.server_name) {
      document.getElementById("server-badge").textContent = data.server_name;
    }
    document.getElementById("poll-meta").textContent = data.last_poll_at
      ? `Dernière synchro : ${fmtDate(data.last_poll_at)}`
      : "En attente de synchro…";
    document.getElementById("live-error").textContent = data.last_error || "";

    const geoReady = data.geoip && data.geoip.ready;
    document.getElementById("geoip-banner").classList.toggle("hidden", Boolean(geoReady));

    const sessions = data.sessions || [];
    state.lastSessions = sessions;
    const playingCount = sessions.filter((s) => s.is_playing).length;
    const idleCount = sessions.length - playingCount;
    const stats = data.stats || {};

    document.getElementById("stat-playing").textContent = playingCount;
    document.getElementById("stat-connected").textContent = sessions.length;
    document.getElementById("stat-alerts").textContent = stats.open_alerts ?? 0;
    document.getElementById("stat-total").textContent = stats.total_playbacks ?? 0;
    document.getElementById("badge-live").textContent = playingCount;
    const idleCountEl = document.getElementById("idle-count");
    if (idleCountEl) idleCountEl.textContent = idleCount;

    const alertBadge = document.getElementById("badge-alerts");
    if ((stats.open_alerts || 0) > 0) {
      alertBadge.textContent = stats.open_alerts;
      alertBadge.classList.remove("hidden");
    } else {
      alertBadge.classList.add("hidden");
    }

    renderSessions(sessions);
    await refreshMap();
  } catch (err) {
    document.getElementById("live-error").textContent = err.message;
  }
}

function renderSessions(sessions) {
  const container = document.getElementById("sessions-list");
  if (!sessions.length) {
    container.innerHTML = `<div class="empty-state">Aucun client Jellyfin connecté pour le moment.</div>`;
    return;
  }

  const visible = state.showIdleSessions
    ? sessions
    : sessions.filter((s) => s.is_playing);

  if (!visible.length) {
    const hiddenCount = sessions.length;
    container.innerHTML = `<div class="empty-state">Aucune lecture en cours (${hiddenCount} client${hiddenCount > 1 ? "s" : ""} inactif${hiddenCount > 1 ? "s" : ""} masqué${hiddenCount > 1 ? "s" : ""}).</div>`;
    return;
  }

  container.innerHTML = visible.map((s) => {
    const geo = s.geo || {};
    const hasRisk = (s.risk_flags || []).length > 0;
    const statusPill = s.is_playing
      ? (s.is_paused
          ? `<span class="pill pill-amber">⏸ En pause</span>`
          : `<span class="pill pill-emerald">▶ En lecture</span>`)
      : `<span class="pill pill-slate">Connecté</span>`;

    const methodPill = s.play_method
      ? `<span class="pill ${s.play_method === "Transcode" ? "pill-amber" : "pill-cyan"}">${esc(s.play_method)}</span>`
      : "";

    const locPill = geo.is_proxy
      ? `<span class="pill pill-crimson">⚠️ ${esc(geo.display_location)}</span>`
      : geo.is_local
      ? `<span class="pill pill-slate">🏠 ${esc(geo.display_location)}</span>`
      : `<span class="pill pill-cyan">📍 ${esc(geo.display_location)}</span>`;

    const riskPills = (s.risk_flags || [])
      .map((f) => `<span class="pill pill-crimson">🚨 ${esc(f)}</span>`)
      .join("");

    const progressHtml = s.is_playing && s.progress_percent != null
      ? `
        <div class="progress-track"><div class="progress-fill" style="width:${s.progress_percent}%"></div></div>
        <div class="muted small">${fmtDuration(s.position_seconds)} / ${fmtDuration(s.runtime_seconds)} (${s.progress_percent}%)</div>
      `
      : "";

    const controlBtns = s.is_playing
      ? `
        <button class="btn btn-sm btn-ghost" onclick="controlPlayback('${escJs(s.session_id)}', '${s.is_paused ? "Unpause" : "Pause"}')">
          ${s.is_paused ? "▶ Reprendre" : "⏸ Pause"}
        </button>
        <button class="btn btn-sm btn-ghost" onclick="controlPlayback('${escJs(s.session_id)}', 'Stop')">
          ⏹ Stopper
        </button>
      `
      : "";

    const disconnectBtn = s.device_id
      ? `
        <button class="btn btn-sm btn-danger" onclick="disconnectSession('${escJs(s.session_id)}', '${escJs(s.device_id)}', '${escJs(s.username)}', '${escJs(s.device_name)}', ${s.is_playing ? "true" : "false"})">
          ⏻ Déconnecter
        </button>
      `
      : "";

    return `
      <article class="session-card ${s.is_playing ? "playing" : ""} ${hasRisk ? "risk" : ""}">
        <div class="session-top">
          <div class="session-user">
            <span>${esc(s.username)}</span>
            ${statusPill}
            ${methodPill}
            ${riskPills}
          </div>
          ${locPill}
        </div>
        ${s.item_name ? `<div class="session-media">${esc(s.item_name)}</div>` : `<div class="muted small">Navigation dans l'interface</div>`}
        ${progressHtml}
        <div class="session-meta">
          <span>📱 ${esc(s.device_name)} (${esc(s.client)})</span>
          <span>🌐 <code>${esc(s.ip_address || "IP inconnue")}</code></span>
          ${geo.isp ? `<span>📡 ${esc(geo.isp)}</span>` : ""}
        </div>
        <div class="session-actions">
          <button class="btn btn-sm btn-primary" onclick="openMessageModal('${escJs(s.session_id)}', '${escJs(s.username)}', '${escJs(s.device_name)}')">
            💬 Envoyer un message
          </button>
          ${controlBtns}
          ${disconnectBtn}
          <button class="btn btn-sm btn-ghost" onclick="viewUserHistory('${escJs(s.username)}')">
            🕒 Historique
          </button>
        </div>
      </article>
    `;
  }).join("");
}

async function refreshMap() {
  if (!state.map || !state.mapLayer) return;
  try {
    const data = await api("/api/history/map");
    state.mapLayer.clearLayers();
    const bounds = [];
    const showHist = state.showHistoryPins;

    if (showHist) {
      for (const h of data.history || []) {
        const m = L.circleMarker([h.latitude, h.longitude], {
          radius: 6,
          color: "#8b5cf6",
          fillColor: "#8b5cf6",
          fillOpacity: 0.45,
          weight: 1.5,
        }).bindPopup(`
          <strong>${esc(h.username)}</strong> (Historique)<br/>
          📍 ${esc([h.city, h.country_name].filter(Boolean).join(", "))}<br/>
          🌐 ${esc(h.ip_address)} ${h.isp ? `· ${esc(h.isp)}` : ""}<br/>
          Sessions : ${h.sessions_count} · Vu le ${fmtDate(h.last_seen)}
        `);
        m.addTo(state.mapLayer);
        bounds.push([h.latitude, h.longitude]);
      }
    }

    for (const p of data.live || []) {
      if (!state.showIdleSessions && !p.is_playing) {
        continue;
      }
      const risky = (p.risk_flags || []).length > 0;
      const color = risky ? "#ff3b5c" : (p.is_playing ? "#00e5ff" : "#00e676");
      const m = L.circleMarker([p.latitude, p.longitude], {
        radius: 9,
        color,
        fillColor: color,
        fillOpacity: 0.85,
        weight: 2.5,
      }).bindPopup(`
        <strong>${esc(p.username)}</strong> (${p.is_playing ? "EN LECTURE" : "Connecté"})<br/>
        🎬 ${esc(p.item_name)}<br/>
        📍 ${esc(p.display_location)}<br/>
        🌐 ${esc(p.ip_address)} ${p.isp ? `· ${esc(p.isp)}` : ""}<br/>
        📱 ${esc(p.device_name)} (${esc(p.client)})
      `);
      m.addTo(state.mapLayer);
      bounds.push([p.latitude, p.longitude]);
    }

    state.map.invalidateSize();
    if (bounds.length === 1) {
      state.map.setView(bounds[0], 9);
    } else if (bounds.length > 1) {
      state.map.fitBounds(bounds, { padding: [36, 36], maxZoom: 9 });
    }
  } catch {
    // Ignore transient map errors
  }
}

// --- Message & Controls ---
function openMessageModal(sessionId, username, deviceName) {
  document.getElementById("msg-session-id").value = sessionId;
  document.getElementById("msg-target-info").textContent = `Destinataire : ${username} sur ${deviceName}`;
  document.getElementById("msg-text").value = "";
  document.getElementById("message-modal").classList.remove("hidden");
  document.getElementById("msg-text").focus();
}
window.openMessageModal = openMessageModal;

function closeMessageModal() {
  document.getElementById("message-modal").classList.add("hidden");
}
window.closeMessageModal = closeMessageModal;

async function controlPlayback(sessionId, command) {
  if (command === "Stop" && !confirm("Couper la lecture sur cet appareil ?")) return;
  try {
    await api(`/api/sessions/${encodeURIComponent(sessionId)}/control`, {
      method: "POST",
      body: JSON.stringify({ command }),
    });
    showToast(`Commande ${command} envoyée.`);
    setTimeout(() => loadLiveSessions(true), 800);
  } catch (err) {
    showToast(err.message, true);
  }
}
window.controlPlayback = controlPlayback;

async function disconnectSession(sessionId, deviceId, username, deviceName, isPlaying) {
  const ok = confirm(
    `Déconnecter de force ${username} sur « ${deviceName} » ?\n\n` +
    `La lecture sera coupée et le jeton de cet appareil sera révoqué sur Jellyfin (il devra se reconnecter avec son mot de passe).`
  );
  if (!ok) return;
  try {
    await api(`/api/sessions/${encodeURIComponent(sessionId)}/disconnect`, {
      method: "POST",
      body: JSON.stringify({
        device_id: deviceId,
        username,
        device_name: deviceName,
        is_playing: Boolean(isPlaying),
      }),
    });
    showToast(`Session de ${username} (${deviceName}) déconnectée !`);
    setTimeout(() => loadLiveSessions(true), 500);
  } catch (err) {
    showToast(err.message, true);
  }
}
window.disconnectSession = disconnectSession;

async function viewUserHistory(username) {
  switchTab("history", { skipLoad: true });
  await loadUsersFilter();
  const sel = document.getElementById("history-user-filter");
  if (!Array.from(sel.options).some((o) => o.value === username)) {
    const opt = document.createElement("option");
    opt.value = username;
    opt.textContent = username;
    sel.appendChild(opt);
  }
  sel.value = username;
  await loadHistory();
}
window.viewUserHistory = viewUserHistory;

// --- History ---
async function loadUsersFilter() {
  try {
    const data = await api("/api/users");
    const sel = document.getElementById("history-user-filter");
    const current = sel.value;
    sel.innerHTML = `<option value="">Tous les utilisateurs</option>` +
      (data.users || []).map((u) => `<option value="${esc(u)}">${esc(u)}</option>`).join("");
    sel.value = current;
  } catch {}
}

async function loadHistory() {
  const user = document.getElementById("history-user-filter").value;
  const search = document.getElementById("history-search").value.trim();
  const params = new URLSearchParams();
  if (user) params.set("username", user);
  if (search) params.set("search", search);

  const thead = document.getElementById("history-thead");
  const tbody = document.getElementById("history-tbody");

  try {
    if (state.historyMode === "playbacks") {
      thead.innerHTML = `<tr><th>Date</th><th>Utilisateur</th><th>Média</th><th>Appareil</th><th>IP &amp; Localisation MaxMind</th><th>Durée</th></tr>`;
      const data = await api(`/api/history/playbacks?${params.toString()}`);
      const items = data.items || [];
      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="6" class="empty-state">Aucune lecture archivée pour ces critères.</td></tr>`;
        return;
      }
      tbody.innerHTML = items.map((r) => {
        const loc = r.is_proxy
          ? `<span class="crimson">IP Proxy</span>`
          : r.is_local
          ? `Réseau local`
          : esc([r.city, r.region, r.country_name].filter(Boolean).join(", ") || "Inconnue");
        return `
          <tr>
            <td class="small">${fmtDate(r.last_seen_at)}</td>
            <td><strong>${esc(r.username)}</strong></td>
            <td>${esc(r.item_name)} <span class="muted small">${esc(r.play_method || "")}</span></td>
            <td class="small">${esc(r.device_name || "")}<br/><span class="muted">${esc(r.client || "")}</span></td>
            <td class="small"><code>${esc(r.ip_address)}</code><br/>${loc}${r.isp ? `<br/><span class="muted">${esc(r.isp)}</span>` : ""}</td>
            <td class="small">${fmtDuration(r.duration_seconds)}</td>
          </tr>
        `;
      }).join("");
    } else {
      if (state.historyMode === "failures") params.set("only_failures", "true");
      thead.innerHTML = `<tr><th>Date</th><th>Utilisateur</th><th>Événement</th><th>Détails</th><th>IP &amp; Localisation</th></tr>`;
      const data = await api(`/api/history/activity?${params.toString()}`);
      const items = data.items || [];
      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="5" class="empty-state">Aucun événement enregistré.</td></tr>`;
        return;
      }
      tbody.innerHTML = items.map((r) => {
        const loc = r.ip_address
          ? (r.is_proxy ? "IP Proxy" : r.is_local ? "Réseau local" : [r.city, r.country_name].filter(Boolean).join(", "))
          : "";
        return `
          <tr>
            <td class="small">${fmtDate(r.occurred_at)}</td>
            <td><strong>${esc(r.username || "Système")}</strong></td>
            <td>${esc(r.name)}</td>
            <td class="small muted">${esc(r.overview || "")}</td>
            <td class="small">${r.ip_address ? `<code>${esc(r.ip_address)}</code><br/>${esc(loc)}` : "--"}</td>
          </tr>
        `;
      }).join("");
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

// --- Alerts ---
async function loadAlerts() {
  const container = document.getElementById("alerts-list");
  try {
    const data = await api("/api/alerts");
    const alerts = data.alerts || [];
    if (!alerts.length) {
      container.innerHTML = `<div class="empty-state">Aucune alerte d'usurpation ou d'anomalie détectée.</div>`;
      return;
    }
    container.innerHTML = alerts.map((a) => `
      <div class="alert-item ${esc(a.severity)} ${a.acknowledged ? "acked" : ""}">
        <div>
          <div style="font-weight:700;margin-bottom:4px;">
            ${a.severity === "critical" ? "🚨" : "⚠️"} ${esc(a.title)}
          </div>
          <div class="small" style="margin-bottom:6px;">${esc(a.details)}</div>
          <div class="muted small">
            ${fmtDate(a.created_at)}
            ${a.ip_address ? ` · IP : <code>${esc(a.ip_address)}</code>` : ""}
            ${a.location ? ` · ${esc(a.location)}` : ""}
          </div>
        </div>
        <div>
          ${a.acknowledged
            ? `<span class="pill pill-slate">Traité</span>`
            : `<button class="btn btn-sm btn-ghost" onclick="ackAlert(${a.id})">✓ Marquer lu</button>`}
        </div>
      </div>
    `).join("");
  } catch (err) {
    showToast(err.message, true);
  }
}

async function ackAlert(id) {
  try {
    await api(`/api/alerts/${id}/ack`, { method: "POST" });
    await loadAlerts();
    await loadLiveSessions(false);
  } catch (err) {
    showToast(err.message, true);
  }
}
window.ackAlert = ackAlert;

// --- Settings & MaxMind ---
async function loadSettings() {
  try {
    const data = await api("/api/settings");
    document.getElementById("set-jf-url").value = data.jellyfin_url || "";
    document.getElementById("set-poll-sec").value = data.poll_seconds || 5;
    document.getElementById("set-proxy-ips").value = (data.proxy_ips || []).join(", ");
    document.getElementById("mm-account-id").value = data.maxmind_account_id || "";

    const kpEl = document.getElementById("jf-known-proxies-val");
    if (data.jellyfin_known_proxies) {
      kpEl.textContent = data.jellyfin_known_proxies.length
        ? data.jellyfin_known_proxies.join(", ")
        : "(aucun)";
    } else {
      kpEl.textContent = data.jellyfin_network_error || "Indisponible";
    }
    renderGeoipStatus(data.geoip);
  } catch (err) {
    showToast(err.message, true);
  }
}

function renderGeoipStatus(geo) {
  const box = document.getElementById("geoip-status-box");
  if (!geo) return;
  const card = (title, info) => `
    <div class="geoip-card">
      <div style="font-weight:700;margin-bottom:4px;">${title}</div>
      <div>${info.loaded ? `<span class="emerald">● Chargée (${info.size_mb} Mo)</span>` : `<span class="amber">● Absente</span>`}</div>
      <div class="muted small">${info.updated_at ? `Màj : ${fmtDate(info.updated_at)}` : "Non installée"}</div>
    </div>
  `;
  box.innerHTML = card("GeoLite2-City.mmdb", geo.city) + card("GeoLite2-ASN.mmdb", geo.asn);
}

// --- Event Listeners ---
document.getElementById("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errBox = document.getElementById("login-error");
  errBox.classList.add("hidden");
  const btn = document.getElementById("login-submit");
  btn.disabled = true;
  try {
    const res = await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({
        jellyfin_url: document.getElementById("login-url").value.trim(),
        username: document.getElementById("login-username").value.trim(),
        password: document.getElementById("login-password").value,
      }),
    });
    document.getElementById("login-password").value = "";
    showApp(res);
  } catch (err) {
    errBox.textContent = err.message;
    errBox.classList.remove("hidden");
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btn-logout").addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST" });
  showLogin();
});

document.getElementById("btn-refresh").addEventListener("click", () => refreshAll(true));
const historyPinsToggle = document.getElementById("toggle-history-pins");
if (historyPinsToggle) {
  historyPinsToggle.checked = state.showHistoryPins;
  historyPinsToggle.addEventListener("change", (e) => {
    state.showHistoryPins = Boolean(e.target.checked);
    localStorage.setItem("jellywatch_show_history_pins", String(state.showHistoryPins));
    refreshMap();
  });
}
document.getElementById("map-style-select").addEventListener("change", (e) => setMapStyle(e.target.value));

const idleToggle = document.getElementById("toggle-idle-sessions");
if (idleToggle) {
  idleToggle.checked = state.showIdleSessions;
  idleToggle.addEventListener("change", (e) => {
    state.showIdleSessions = Boolean(e.target.checked);
    localStorage.setItem("jellywatch_show_idle", String(state.showIdleSessions));
    renderSessions(state.lastSessions);
    refreshMap();
  });
}

document.querySelectorAll(".tab").forEach((t) => {
  t.addEventListener("click", () => switchTab(t.dataset.tab));
});

document.querySelectorAll(".seg-btn").forEach((b) => {
  b.addEventListener("click", () => {
    document.querySelectorAll(".seg-btn").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    state.historyMode = b.dataset.hist;
    loadHistory();
  });
});

document.getElementById("btn-history-reload").addEventListener("click", () => loadHistory());
document.getElementById("history-user-filter").addEventListener("change", () => loadHistory());
document.getElementById("history-search").addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadHistory();
});

document.getElementById("message-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const sid = document.getElementById("msg-session-id").value;
  const timeoutMs = Number(document.getElementById("msg-timeout").value);
  try {
    await api(`/api/sessions/${encodeURIComponent(sid)}/message`, {
      method: "POST",
      body: JSON.stringify({
        header: document.getElementById("msg-header").value.trim(),
        text: document.getElementById("msg-text").value.trim(),
        timeout_ms: timeoutMs,
      }),
    });
    closeMessageModal();
    showToast(
      timeoutMs > 0
        ? `Message envoyé (affiché pendant ${Math.round(timeoutMs / 1000)}s) !`
        : "Message persistant envoyé sur l'écran du client !"
    );
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const rawProxies = document.getElementById("set-proxy-ips").value;
  const proxyList = rawProxies.split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean);
  try {
    const res = await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        jellyfin_url: document.getElementById("set-jf-url").value.trim(),
        poll_seconds: Number(document.getElementById("set-poll-sec").value),
        proxy_ips: proxyList,
        apply_proxies_to_jellyfin: document.getElementById("set-apply-jf").checked,
        api_key: document.getElementById("set-api-key").value.trim() || null,
      }),
    });
    document.getElementById("set-api-key").value = "";
    showToast(res.message || "Paramètres enregistrés.");
    await loadSettings();
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("maxmind-download-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = document.getElementById("btn-mm-download");
  btn.disabled = true;
  btn.textContent = "Téléchargement en cours…";
  try {
    const res = await api("/api/geoip/download", {
      method: "POST",
      body: JSON.stringify({
        account_id: document.getElementById("mm-account-id").value.trim(),
        license_key: document.getElementById("mm-license-key").value.trim(),
      }),
    });
    renderGeoipStatus(res.geoip);
    showToast("Bases MaxMind GeoLite2 téléchargées et chargées !");
    await loadLiveSessions(true);
  } catch (err) {
    showToast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "Télécharger GeoLite2-City & ASN";
  }
});

async function handleMmdbUpload(kind, fileInput) {
  const file = fileInput.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const res = await api(`/api/geoip/upload/${kind}`, { method: "POST", body: fd });
    renderGeoipStatus(res.geoip);
    showToast(`Base GeoLite2-${kind.toUpperCase()} importée !`);
    await loadLiveSessions(true);
  } catch (err) {
    showToast(err.message, true);
  } finally {
    fileInput.value = "";
  }
}

document.getElementById("upload-city").addEventListener("change", (e) => handleMmdbUpload("city", e.target));
document.getElementById("upload-asn").addEventListener("change", (e) => handleMmdbUpload("asn", e.target));

// Bootstrap
(async () => {
  try {
    const me = await api("/api/auth/me");
    setAppVersion(me.version);
    if (me.authenticated) {
      showApp(me);
    } else {
      showLogin(me.jellyfin_url || "http://jellyfin:8096");
    }
  } catch {
    showLogin();
  }
})();
