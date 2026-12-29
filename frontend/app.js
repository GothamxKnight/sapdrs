(() => {
  "use strict";

  // ------------------------------------------------------------------ helpers
  const $ = (sel) => document.querySelector(sel);
  const esc = (v) =>
    String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const km = (m) => (m / 1000).toFixed(2) + " km";
  const mins = (s) => (s / 60).toFixed(1) + " min";
  const STATUS_LABEL = {
    available: "Available",
    en_route: "En route to scene",
    on_scene: "On scene",
    transporting: "Transporting patient",
    at_hospital: "At hospital",
  };
  const ACTIVE = ["en_route", "transporting"];

  function haversine(lat1, lng1, lat2, lng2) {
    const R = 6371000, rad = Math.PI / 180;
    const dp = (lat2 - lat1) * rad, dl = (lng2 - lng1) * rad;
    const a = Math.sin(dp / 2) ** 2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dl / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(a));
  }

  async function api(path, opts) {
    const r = await fetch(path, opts);
    let body = null;
    try { body = await r.json(); } catch (_) { /* no body */ }
    if (!r.ok) {
      const d = body && body.detail;
      throw new Error(d ? (typeof d === "string" ? d : JSON.stringify(d)) : `Request failed (${r.status})`);
    }
    return body;
  }
  const post = (p, b) =>
    api(p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b || {}) });

  let toastTimer = null;
  function toast(msg, isError) {
    const el = $("#toast");
    el.textContent = msg;
    el.className = "toast show" + (isError ? " error" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (el.className = "toast"), 3800);
  }

  // -------------------------------------------------------------------- state
  const S = {
    role: "dispatcher",
    map: null,
    geofence: 350,
    jam: false,
    units: {},
    signals: {},
    trips: {},
    unitMarkers: {},
    unitKeys: {},
    geofenceCircles: {},
    signalMarkers: {},
    signalKeys: {},
    tripLayers: {},
    fetchingTrips: new Set(),
    jamLayer: null,
    auditSeq: 0,
    auditRows: [],
    auditBusy: false,
    busy: false,
    driverManual: false,
    ws: null,
    wsOpened: false,
    pollTimer: null,
    retryTimer: null,
  };

  // --------------------------------------------------------------------- init
  async function init() {
    bindUI();
    let boot;
    try {
      boot = await api("/api/bootstrap");
    } catch (e) {
      $("#map").innerHTML = `<p style="padding:24px">Could not reach the SAPDRS backend: ${esc(e.message)}</p>`;
      return;
    }
    S.geofence = boot.geofence_m;
    initMap(boot);
    boot.trips.forEach((t) => drawTrip(t, false));
    addAudit(boot.audit.entries);
    S.auditSeq = boot.audit.seq;
    applySnapshot(boot.state);
    connectLive();
  }

  function initMap(boot) {
    S.map = L.map("map").setView([boot.city.lat, boot.city.lng], boot.city.zoom);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors",
    }).addTo(S.map);

    S.jamLayer = L.layerGroup();
    boot.jam_zones.forEach((z) => {
      L.circle([z.lat, z.lng], {
        radius: z.radius_m, color: "#ef4444", weight: 1, fillColor: "#ef4444", fillOpacity: 0.2, interactive: false,
      }).addTo(S.jamLayer);
    });

    boot.hospitals.forEach((h) => {
      const icon = L.divIcon({
        className: "icon-reset", html: '<div class="hosp">H</div>', iconSize: [30, 30], iconAnchor: [15, 15],
      });
      L.marker([h.lat, h.lng], { icon, zIndexOffset: 500 })
        .addTo(S.map)
        .bindTooltip(esc(h.name), { direction: "top", offset: [0, -14] });
    });

    S.map.on("click", onMapClick);
  }

  // ----------------------------------------------------------------- UI wiring
  function bindUI() {
    document.querySelectorAll(".role-btn").forEach((btn) =>
      btn.addEventListener("click", () => setRole(btn.dataset.role))
    );

    $("#jamToggle").addEventListener("change", async (e) => {
      try { await post("/api/jam", { enabled: e.target.checked }); }
      catch (err) { toast(err.message, true); }
    });
    $("#preemptToggle").addEventListener("change", async (e) => {
      try { await post("/api/preemption", { enabled: e.target.checked }); }
      catch (err) { toast(err.message, true); }
    });
    $("#speedSelect").addEventListener("change", async (e) => {
      try { await post("/api/speed", { speed: parseFloat(e.target.value) }); }
      catch (err) { toast(err.message, true); }
    });
    $("#driverUnit").addEventListener("change", () => {
      S.driverManual = true;
      renderDriver();
    });
    $("#resetBtn").addEventListener("click", async () => {
      try {
        await post("/api/reset");
        Object.keys(S.tripLayers).forEach(removeTripLayer);
        S.auditRows = [];
        renderAudit();
        $("#incidentResult").className = "card empty";
        $("#incidentResult").textContent = "No incident reported yet.";
        S.driverManual = false;
        toast("Simulation reset");
      } catch (err) { toast(err.message, true); }
    });
  }

  function setRole(role) {
    S.role = role;
    document.body.dataset.role = role;
    document.querySelectorAll(".role-btn").forEach((b) => b.classList.toggle("active", b.dataset.role === role));
    setTimeout(() => S.map && S.map.invalidateSize(), 50);
    renderDriver();
  }

  // -------------------------------------------------------------- live updates
  function setConn(text, live) {
    const el = $("#connStatus");
    el.classList.toggle("live", !!live);
    el.querySelector("span").textContent = text;
  }

  function startPolling() {
    if (S.pollTimer) return;
    setConn("live · polling", true);
    S.pollTimer = setInterval(async () => {
      try { applySnapshot(await api("/api/state")); }
      catch (_) { setConn("offline", false); }
    }, 700);
  }
  function stopPolling() {
    if (S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = null; }
  }

  function connectLive() {
    clearTimeout(S.retryTimer);
    const proto = location.protocol === "https:" ? "wss" : "ws";
    let ws;
    try { ws = new WebSocket(`${proto}://${location.host}/ws`); }
    catch (_) { startPolling(); return; }
    S.ws = ws;
    let opened = false;

    ws.onopen = () => {
      opened = true;
      S.wsOpened = true;
      stopPolling();
      setConn("live · websocket", true);
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") applySnapshot(msg);
      } catch (_) { /* ignore malformed frame */ }
    };
    ws.onclose = () => {
      if (!opened) startPolling();           // WebSocket library missing -> HTTP polling fallback
      else setConn("reconnecting…", false);
      S.retryTimer = setTimeout(connectLive, S.wsOpened ? 2500 : 30000);
    };
    ws.onerror = () => { try { ws.close(); } catch (_) { /* noop */ } };
  }

  // ----------------------------------------------------------- snapshot apply
  function applySnapshot(s) {
    S.jam = s.jam;
    S.geofence = s.geofence_m || S.geofence;
    $("#jamToggle").checked = s.jam;
    $("#preemptToggle").checked = s.preemption_enabled;
    const sp = $("#speedSelect");
    if ([...sp.options].some((o) => o.value === String(s.speed))) sp.value = String(s.speed);
    if (s.jam) S.jamLayer.addTo(S.map); else S.map.removeLayer(S.jamLayer);

    S.units = Object.fromEntries(s.units.map((u) => [u.id, u]));
    S.signals = Object.fromEntries(s.signals.map((g) => [g.id, g]));
    S.trips = Object.fromEntries(s.trips.map((t) => [t.id, t]));

    s.signals.forEach(updateSignalMarker);
    s.units.forEach(updateUnitMarker);
    syncTripLayers();

    ensureDriverOptions();
    renderDispatcher();
    renderDriver();
    renderAdmin();

    if (s.audit_seq < S.auditSeq) { S.auditSeq = 0; S.auditRows = []; renderAudit(); }
    if (s.audit_seq !== S.auditSeq) pullAudit();
  }

  // ------------------------------------------------------------------ markers
  function updateSignalMarker(g) {
    const pre = !!g.preempted_by;
    const key = `${g.state}|${pre}`;
    let m = S.signalMarkers[g.id];
    if (!m) {
      m = L.marker([g.lat, g.lng], { zIndexOffset: 200 }).addTo(S.map);
      m.bindTooltip(() => {
        const cur = S.signals[g.id];
        const st = cur.preempted_by ? `PRIORITY GREEN (${cur.preempted_by})` : cur.state.toUpperCase();
        return `${esc(cur.name)}<br><b>${st}</b>`;
      }, { direction: "top", offset: [0, -8] });
      S.signalMarkers[g.id] = m;
    } else {
      m.setLatLng([g.lat, g.lng]);
    }
    if (S.signalKeys[g.id] !== key) {
      m.setIcon(L.divIcon({
        className: "icon-reset",
        html: `<div class="sig ${g.state}${pre ? " preempted" : ""}"></div>`,
        iconSize: [18, 18], iconAnchor: [9, 9],
      }));
      S.signalKeys[g.id] = key;
    }
  }

  function updateUnitMarker(u) {
    let m = S.unitMarkers[u.id];
    if (!m) {
      m = L.marker([u.lat, u.lng], { zIndexOffset: 1000 }).addTo(S.map);
      m.bindTooltip(() => {
        const cur = S.units[u.id];
        return `<b>${esc(cur.id)}</b> · ${esc(STATUS_LABEL[cur.status])}`;
      }, { direction: "top", offset: [0, -14] });
      S.unitMarkers[u.id] = m;
    } else {
      m.setLatLng([u.lat, u.lng]);
    }
    if (S.unitKeys[u.id] !== u.status) {
      m.setIcon(L.divIcon({
        className: "icon-reset",
        html: `<div class="amb ${u.status}"><span>🚑</span></div>`,
        iconSize: [34, 34], iconAnchor: [17, 17],
      }));
      S.unitKeys[u.id] = u.status;
    }

    // 350 m pre-emption geofence ring around responding units
    const active = ACTIVE.includes(u.status);
    let c = S.geofenceCircles[u.id];
    if (active) {
      if (!c) {
        c = L.circle([u.lat, u.lng], {
          radius: S.geofence, color: "#f87171", weight: 1, dashArray: "4 6",
          fillColor: "#f87171", fillOpacity: 0.05, interactive: false,
        }).addTo(S.map);
        S.geofenceCircles[u.id] = c;
      } else {
        c.setLatLng([u.lat, u.lng]);
      }
    } else if (c) {
      S.map.removeLayer(c);
      delete S.geofenceCircles[u.id];
    }
  }

  // ------------------------------------------------------------ trip overlays
  function drawTrip(t, fit) {
    removeTripLayer(t.id);
    const g = L.layerGroup().addTo(S.map);
    const r = t.routes;
    L.polyline(r.leg1.fastest.coords, { color: "#60a5fa", weight: 5, opacity: 0.9 })
      .bindTooltip("Leg 1 · ambulance → scene").addTo(g);
    L.polyline(r.leg2.shortest.coords, { color: "#facc15", weight: 4, opacity: 0.9, dashArray: "9 9" })
      .bindTooltip("Leg 2 · geometrically shortest").addTo(g);
    L.polyline(r.leg2.fastest.coords, { color: "#22c55e", weight: 5, opacity: 0.95 })
      .bindTooltip("Leg 2 · dynamically fastest").addTo(g);
    L.marker([t.incident.lat, t.incident.lng], {
      icon: L.divIcon({ className: "icon-reset", html: '<div class="incident"></div>', iconSize: [20, 20], iconAnchor: [10, 10] }),
      zIndexOffset: 800,
    }).bindTooltip(`Incident ${t.id}`).addTo(g);
    S.tripLayers[t.id] = g;

    if (fit) {
      const pts = [...r.leg1.fastest.coords, ...r.leg2.fastest.coords, ...r.leg2.shortest.coords];
      S.map.fitBounds(L.latLngBounds(pts).pad(0.18));
    }
  }

  function removeTripLayer(id) {
    const g = S.tripLayers[id];
    if (g) { S.map.removeLayer(g); delete S.tripLayers[id]; }
  }

  function syncTripLayers() {
    Object.keys(S.tripLayers).forEach((id) => {
      if (!S.trips[id] || S.trips[id].status === "completed") removeTripLayer(id);
    });
    Object.values(S.trips).forEach(async (t) => {
      if (t.status === "completed" || S.tripLayers[t.id] || S.fetchingTrips.has(t.id)) return;
      S.fetchingTrips.add(t.id);
      try {
        const full = await api(`/api/trips/${t.id}`);
        if (!S.tripLayers[t.id] && S.trips[t.id] && S.trips[t.id].status !== "completed") drawTrip(full, false);
      } catch (_) { /* trip may have been pruned */ }
      finally { S.fetchingTrips.delete(t.id); }
    });
  }

  // ----------------------------------------------------- incident (map click)
  async function onMapClick(e) {
    if (S.role !== "dispatcher") {
      toast("Switch to the Dispatcher view to report an incident.");
      return;
    }
    if (S.busy) return;
    S.busy = true;

    const card = $("#incidentResult");
    card.className = "card empty";
    card.textContent = "Locating nearest unit and hospital via OSRM…";
    const pending = L.circleMarker(e.latlng, { radius: 9, color: "#ef4444", fillColor: "#ef4444", fillOpacity: 0.5, interactive: false }).addTo(S.map);

    try {
      const res = await post("/api/incident", { lat: e.latlng.lat, lng: e.latlng.lng });
      drawTrip(res.trip, true);
      renderIncidentCard(res);
    } catch (err) {
      card.textContent = "Dispatch failed.";
      toast(err.message, true);
    } finally {
      S.map.removeLayer(pending);
      S.busy = false;
    }
  }

  function renderIncidentCard(res) {
    const t = res.trip;
    const chosen = res.hospital_options.find((o) => o.is_chosen);
    const f = chosen.fastest, sh = chosen.shortest;
    const leg1 = t.routes.leg1.fastest;
    const unit = S.units[t.unit_id];
    const extra = f.distance_m - sh.distance_m;
    const saved = sh.adjusted_duration_s - f.adjusted_duration_s;
    const note = Math.abs(extra) < 25
      ? "Shortest and fastest paths coincide for this corridor."
      : `Fastest path is ${km(Math.abs(extra))} ${extra > 0 ? "longer" : "shorter"} and ${saved >= 0 ? "saves " + mins(saved) : "costs " + mins(-saved)} versus the geometric shortest.`;
    const jamNote = res.jam ? ` Traffic-jam model ON (factor ×${f.traffic_factor} on fastest route).` : "";
    const src = [t.routes.leg1.fastest.source, f.source].includes("fallback")
      ? '<p class="note">⚠ OSRM unreachable — using straight-line fallback estimates.</p>' : "";

    const hospRows = res.hospital_options.map((o) => `
      <tr class="${o.is_chosen ? "chosen" : ""}">
        <td>${esc(o.short)}</td>
        <td>${mins(o.fastest.adjusted_duration_s)}</td>
        <td>${km(o.shortest.distance_m)}</td>
        <td>${o.is_chosen ? '<span class="badge green">Nearest (time)</span> ' : ""}${o.is_nearest_by_distance ? '<span class="badge info">Shortest dist</span>' : ""}</td>
      </tr>`).join("");

    const unitRows = res.unit_ranking.map((u, i) => `
      <div class="item"><div>${esc(u.name)}</div><span class="badge ${i === 0 ? "green" : "sys"}">${mins(u.eta_s)}${i === 0 ? " · assigned" : ""}</span></div>`).join("");

    const card = $("#incidentResult");
    card.className = "card";
    card.innerHTML = `
      <div class="card-title">Incident ${esc(t.id)} dispatched</div>
      <div class="kv"><span>Assigned unit</span><b>${esc(unit ? unit.name : t.unit_id)}</b></div>
      <div class="kv"><span>ETA to scene</span><b>${mins(leg1.adjusted_duration_s)} · ${km(leg1.distance_m)}</b></div>
      <div class="kv"><span>Destination</span><b>${esc(t.hospital.name)}</b></div>
      <h4>Scene → ${esc(t.hospital.short)}</h4>
      <table>
        <thead><tr><th>Path</th><th>Distance</th><th>Travel time</th></tr></thead>
        <tbody>
          <tr><td>Geometrically shortest</td><td>${km(sh.distance_m)}</td><td>${mins(sh.adjusted_duration_s)}</td></tr>
          <tr class="chosen"><td>Dynamically fastest</td><td>${km(f.distance_m)}</td><td>${mins(f.adjusted_duration_s)}</td></tr>
        </tbody>
      </table>
      <p class="note">${esc(note)}${esc(jamNote)}</p>${src}
      <h4>Hospital ranking</h4>
      <table>
        <thead><tr><th>Hospital</th><th>Fastest</th><th>Shortest</th><th></th></tr></thead>
        <tbody>${hospRows}</tbody>
      </table>
      <h4>Unit ranking (road ETA)</h4>
      <div class="list">${unitRows}</div>`;
  }

  // ---------------------------------------------------------------- dispatcher
  function renderDispatcher() {
    $("#fleetList").innerHTML = Object.values(S.units).map((u) => `
      <div class="item">
        <div>${esc(u.name)}<small>${u.moving ? u.speed_kmh + " km/h" : (ACTIVE.includes(u.status) ? "held at red signal" : "stationary")}</small></div>
        <span class="badge ${esc(u.status)}">${esc(STATUS_LABEL[u.status])}</span>
      </div>`).join("");

    const trips = Object.values(S.trips).filter((t) => t.status !== "completed");
    $("#tripList").innerHTML = trips.length
      ? trips.map((t) => `
        <div class="item block">
          <div style="display:flex;justify-content:space-between;gap:8px">
            <b>${esc(t.id)} · ${esc(t.unit_id)} → ${esc(t.hospital.short)}</b>
            <span class="badge ${esc(t.status)}">${esc(STATUS_LABEL[t.status])}</span>
          </div>
          <small>ETA ${mins(t.eta_s)} · ${km(t.remaining_m)} left · ${t.preemptions} signals cleared · red-light delay ${t.red_delay_s}s</small>
          <div class="progress"><div style="width:${Math.round(t.progress * 100)}%"></div></div>
        </div>`).join("")
      : '<div class="item"><small>No active trips.</small></div>';
  }

  // -------------------------------------------------------------------- driver
  function ensureDriverOptions() {
    const sel = $("#driverUnit");
    const ids = Object.keys(S.units);
    if (sel.options.length !== ids.length) {
      const cur = sel.value;
      sel.innerHTML = ids.map((id) => `<option value="${esc(id)}">${esc(S.units[id].name)}</option>`).join("");
      if (cur && ids.includes(cur)) sel.value = cur;
    }
    if (!S.driverManual) {
      const busy = Object.values(S.units).find((u) => u.status !== "available");
      if (busy && sel.value !== busy.id) sel.value = busy.id;
    }
  }

  function renderDriver() {
    if (S.role !== "driver") return;
    const sel = $("#driverUnit");
    const u = S.units[sel.value];
    const card = $("#driverCard");
    if (!u) return;

    const t = u.trip_id ? S.trips[u.trip_id] : null;
    const near = Object.values(S.signals)
      .map((g) => ({ g, d: haversine(u.lat, u.lng, g.lat, g.lng) }))
      .filter((x) => x.d <= 600)
      .sort((a, b) => a.d - b.d)
      .slice(0, 6);

    const sigRows = near.length
      ? near.map(({ g, d }) => `
          <div class="item">
            <div>${esc(g.name)}<small>${Math.round(d)} m</small></div>
            ${g.preempted_by
              ? `<span class="badge preempted">Priority green${g.preempted_by === u.id ? "" : " · " + esc(g.preempted_by)}</span>`
              : `<span class="badge ${esc(g.state)}">${esc(g.state)}</span>`}
          </div>`).join("")
      : '<div class="item"><small>No signals within 600 m.</small></div>';

    card.className = "card";
    if (!t) {
      card.innerHTML = `
        <div class="card-title">${esc(u.name)}</div>
        <span class="badge ${esc(u.status)}">${esc(STATUS_LABEL[u.status])}</span>
        <p class="note">Standing by. Report an incident from the Dispatcher view to assign this unit.</p>
        <h4>Nearby signals</h4><div class="list">${sigRows}</div>`;
      return;
    }

    const dest = u.status === "transporting" || u.status === "at_hospital"
      ? `Hospital · ${t.hospital.name}` : `Scene · incident ${t.id}`;
    card.innerHTML = `
      <div class="card-title">${esc(u.name)} · ${esc(t.id)}</div>
      <span class="badge ${esc(u.status)}">${esc(STATUS_LABEL[u.status])}</span>
      <p class="note" style="margin-bottom:10px">Destination: ${esc(dest)}</p>
      <div class="big-speed">${u.speed_kmh}<small>km/h</small></div>
      <div class="stat-grid">
        <div class="stat"><span>ETA (to hospital)</span><b>${mins(t.eta_s)}</b></div>
        <div class="stat"><span>Distance left</span><b>${km(t.remaining_m)}</b></div>
        <div class="stat"><span>Signals cleared</span><b>${t.preemptions}</b></div>
        <div class="stat"><span>Red-light delay</span><b>${t.red_delay_s}s</b></div>
      </div>
      <div class="progress"><div style="width:${Math.round(t.progress * 100)}%"></div></div>
      <h4>Signals within 600 m</h4>
      <div class="list">${sigRows}</div>`;

    if ($("#followUnit").checked && u.moving) {
      S.map.panTo([u.lat, u.lng], { animate: true, duration: 0.5 });
    }
  }

  // --------------------------------------------------------------------- admin
  function renderAdmin() {
    if (S.role !== "admin") return;
    $("#signalList").innerHTML = Object.values(S.signals).map((g) => `
      <div class="item">
        <div>${esc(g.name)}<small>${esc(g.id)}${g.preempted_by ? " · held for " + esc(g.preempted_by) : ""}</small></div>
        ${g.preempted_by
          ? '<span class="badge preempted">Preempted</span>'
          : `<span class="badge ${esc(g.state)}">${esc(g.state)}</span>`}
      </div>`).join("");
  }

  // ----------------------------------------------------------------- audit log
  async function pullAudit() {
    if (S.auditBusy) return;
    S.auditBusy = true;
    try {
      const r = await api(`/api/audit?after=${S.auditSeq}`);
      addAudit(r.entries);
      S.auditSeq = r.seq;
    } catch (_) { /* retry on next snapshot */ }
    finally { S.auditBusy = false; }
  }

  function addAudit(entries) {
    if (!entries || !entries.length) return;
    S.auditRows.push(...entries);
    if (S.auditRows.length > 150) S.auditRows = S.auditRows.slice(-150);
    renderAudit();
  }

  function auditDetail(e) {
    if (e.detail) return e.detail;
    if (e.event === "PREEMPT_GRANTED") return `${e.distance_m} m out · was ${e.previous_phase}`;
    if (e.event === "PREEMPT_RELEASED") return `${String(e.reason).replace(/_/g, " ")} · held ${e.held_s}s`;
    return "";
  }

  function renderAudit() {
    const body = $("#auditBody");
    if (!S.auditRows.length) {
      body.innerHTML = '<tr><td colspan="5" class="muted">No events yet.</td></tr>';
      return;
    }
    body.innerHTML = [...S.auditRows].reverse().map((e) => {
      const cls = e.event === "PREEMPT_GRANTED" ? "green" : e.event === "PREEMPT_RELEASED" ? "info" : "sys";
      return `<tr>
        <td>${esc(String(e.timestamp).slice(11, 19))}</td>
        <td><span class="badge ${cls}">${esc(e.event.replace(/_/g, " "))}</span></td>
        <td>${esc(e.signal_name || "—")}</td>
        <td>${esc(e.unit_id || "—")}</td>
        <td>${esc(auditDetail(e))}</td>
      </tr>`;
    }).join("");
  }

  // -------------------------------------------------------------------- start
  init();
})();