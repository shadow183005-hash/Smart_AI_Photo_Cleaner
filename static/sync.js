// Smart Gallery Sync dashboard. Polls the server every few seconds; all work happens on the server.

const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let lastStatus = null;
let lastScanPhase = "idle";
let selectedForRemoval = new Set();

async function api(path, body) {
    const options = body === undefined ? {} : {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Requested-With": "PhotoCleaner" },
        body: JSON.stringify(body),
    };
    const res = await fetch(path, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
}

function when(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    const diff = (d - Date.now()) / 1000;
    const abs = Math.abs(diff);
    const rel = abs < 60 ? `${Math.round(abs)} s` : abs < 3600 ? `${Math.round(abs / 60)} min`
        : abs < 86400 ? `${Math.round(abs / 3600)} h` : `${Math.round(abs / 86400)} days`;
    const stamp = d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    return `${stamp} (${diff >= 0 ? "in " + rel : rel + " ago"})`;
}

function flash(el, text, isError = false) {
    el.textContent = text;
    el.style.color = isError ? "#c4466f" : "";
}

// ------------------------------------------------------------------ status
async function refreshStatus() {
    let s;
    try { s = await api("/api/sync/status"); } catch (e) { return; }
    lastStatus = s;

    // connection banner
    const devices = s.devices;
    const online = devices.filter(d => d.online);
    const orb = $("statusOrb");
    if (!devices.length) {
        $("connTitle").textContent = "No phone connected yet";
        $("connDetail").textContent = "Click “Connect Android Device” to pair your phone.";
        orb.textContent = "📵"; orb.classList.remove("online");
    } else if (online.length) {
        const d = online[0];
        $("connTitle").textContent = `Connected to ${d.name}`;
        $("connDetail").textContent = `${netLabel(d.network)} · Gallery access: ${permLabel(d.permission)} · ` +
            `${d.phone_photo_count} photos on phone`;
        orb.textContent = "📱"; orb.classList.add("online");
    } else {
        const d = devices[0];
        $("connTitle").textContent = `${d.name} is offline`;
        $("connDetail").textContent = `Last seen ${when(d.last_seen) || "never"}. Open the companion app and check the Wi-Fi.`;
        orb.textContent = "📴"; orb.classList.remove("online");
    }

    // stats
    $("stSynced").textContent = s.synced;
    $("stNew").textContent = s.new_detected;
    $("stPending").textContent = s.pending_scans;
    $("stExact").textContent = s.exact;
    $("stSimilar").textContent = s.similar;
    $("stQuality").textContent = s.flagged;

    // progress bar
    const p = s.progress;
    const fill = $("progressFill");
    let label = p.message || "Idle";
    if (p.phase === "idle" && s.active_sync && s.active_sync.status === "requested") {
        label = `Waiting for the phone to start the ${s.active_sync.mode} sync…`;
    }
    $("progressLabel").textContent = (p.phase === "syncing" ? "⟳ " : p.phase === "scanning" ? "✧ " : "") + label;
    $("progressCount").textContent = p.total ? `${p.done} / ${p.total}` : "";
    fill.style.width = p.total ? `${Math.round(100 * p.done / p.total)}%` : (p.phase === "idle" ? "0%" : "100%");
    fill.classList.toggle("busy", p.phase !== "idle" && !p.total);
    if (lastScanPhase !== "idle" && p.phase === "idle") { refreshResults(); refreshHistory(); }
    lastScanPhase = p.phase;

    // schedule + settings (don't overwrite a field the user is editing)
    $("lastSync").textContent = when(s.last_sync) || "Never";
    $("nextSync").textContent = s.next_run ? when(s.next_run)
        : (s.auto_sync ? "Manual only – choose a frequency" : "Automatic sync is off");
    const st = s.settings;
    setIfIdle($("autoSync"), st.auto_sync === "1");
    setIfIdle($("autoScan"), st.auto_scan_after_sync === "1");
    setIfIdle($("wifiOnly"), st.wifi_only === "1");
    setIfIdle($("frequency"), st.scan_frequency);
    setIfIdle($("autoScope"), st.auto_sync_scope);
    for (const key of ["similarity_threshold", "blur_threshold", "large_file_mb", "dark_threshold",
                       "bright_threshold", "low_contrast_threshold", "min_megapixels"]) {
        setIfIdle($(key), String(parseFloat(st[key])));
    }

    // pairing + devices
    const c = s.connection;
    if (c.pairing_code) {
        $("pairingBox").hidden = false;
        $("pairCode").textContent = c.pairing_code;
        $("pairAddress").textContent = c.addresses.map(a => `${a}:${c.port}`).join("  or  ");
        $("pairFingerprint").textContent = c.fingerprint;
    } else {
        $("pairingBox").hidden = true;
    }
    $("deviceList").innerHTML = devices.length ? devices.map(d => `
        <div class="device-card">
            <div>
                <b><span class="dot ${d.online ? "on" : ""}"></span>${esc(d.name)}</b>
                <small>${esc(d.model)} · Android ${esc(d.android_version)} · ${d.online ? "Connected" : "Offline"}
                  · ${esc(netLabel(d.network))}<br>Gallery access: ${esc(permLabel(d.permission))}
                  · Last seen ${esc(when(d.last_seen) || "never")}${d.pending_command ? ` · waiting to run: ${esc(d.pending_command)} sync` : ""}</small>
            </div>
            <button class="link-button" data-revoke="${d.id}">Disconnect</button>
        </div>`).join("") : `<p class="muted-text">No phone paired yet.</p>`;
}

function setIfIdle(el, value) {
    if (document.activeElement === el || el.dataset.dirty) return;
    if (el.type === "checkbox") el.checked = value; else el.value = value;
}
const netLabel = n => ({ wifi: "Wi-Fi", cellular: "Mobile data", none: "No network" }[n] || "Network unknown");
const permLabel = p => ({ full: "all photos", partial: "selected photos only", denied: "not allowed" }[p] || "unknown");

// ------------------------------------------------------------------ results
function tile(photo, selectable = true) {
    const img = photo.has_thumb ? `<img src="/gallery/thumb/${photo.id}" alt="${esc(photo.filename)}" loading="lazy">`
        : `<div class="no-thumb">🖼️</div>`;
    const box = selectable ? `<input type="checkbox" data-remove="${photo.id}" ${selectedForRemoval.has(photo.id) ? "checked" : ""}>` : "";
    const open = photo.sync_status === "synced" ? `href="/gallery/photo/${photo.id}" target="_blank"` : "";
    return `<div class="photo-tile">${box}<a ${open}>${img}</a><small title="${esc(photo.filename)}">${esc(photo.filename)}</small></div>`;
}

async function refreshResults() {
    let r;
    try { r = await api("/api/sync/results"); } catch (e) { return; }
    $("tabExact").textContent = r.exact_groups.length || "";
    $("tabSimilar").textContent = r.similar_pairs.length || "";
    $("tabQuality").textContent = r.quality.length || "";
    const empty = t => `<p class="empty-state">${t}</p>`;
    $("results-exact").innerHTML = r.exact_groups.length ? r.exact_groups.map(g => `
        <div class="result-row"><span class="row-label">${g.photos.length} identical copies (SHA-256 ${g.sha256.slice(0, 12)}…)</span>
        ${g.photos.map(p => tile(p)).join("")}</div>`).join("") : empty("No exact duplicates found. 🌸");
    $("results-similar").innerHTML = r.similar_pairs.length ? r.similar_pairs.map(s => `
        <div class="result-row"><span class="row-label">Similar pair · pHash difference ${s.distance}</span>
        ${tile(s.a)}${tile(s.b)}</div>`).join("") : empty("No similar photos found. 🌸");
    $("results-quality").innerHTML = r.quality.length ? `<div class="result-row">${r.quality.map(q => `
        <div>${tile(q.photo)}<div class="issue-tags">${q.issues.map(i => `<span class="tag peach-tag">${esc(i)}</span>`).join("")}</div>
        <small class="muted-text">blur ${q.blur} · light ${q.brightness} · contrast ${q.contrast}</small></div>`).join("")}</div>`
        : empty("No blurry or low-quality photos found. 🌸");
}

document.addEventListener("change", e => {
    const id = e.target.dataset && e.target.dataset.remove;
    if (!id) return;
    e.target.checked ? selectedForRemoval.add(+id) : selectedForRemoval.delete(+id);
    $("removeSelectedBtn").disabled = !selectedForRemoval.size;
    $("removeSelectedBtn").textContent = `🗑 Remove ${selectedForRemoval.size || "selected"} PC cop${selectedForRemoval.size === 1 ? "y" : "ies"}`;
});

$("removeSelectedBtn").addEventListener("click", () => {
    $("confirmText").textContent = `Remove the PC copy of ${selectedForRemoval.size} photo(s)?`;
    $("confirmModal").hidden = false;
});
$("confirmNo").addEventListener("click", () => ($("confirmModal").hidden = true));
$("confirmYes").addEventListener("click", async () => {
    $("confirmModal").hidden = true;
    try {
        const r = await api("/api/sync/remove", { photo_ids: [...selectedForRemoval], confirm: true });
        selectedForRemoval.clear();
        $("removeSelectedBtn").disabled = true;
        $("removeSelectedBtn").textContent = "🗑 Remove selected PC copies";
        flash($("controlMessage"), `Removed ${r.removed} PC copy/copies. Your phone was not touched.`);
        refreshResults(); refreshStatus(); refreshHistory();
    } catch (e) { flash($("controlMessage"), e.message, true); }
});

// ------------------------------------------------------------------ history
async function refreshHistory() {
    let h;
    try { h = await api("/api/sync/history"); } catch (e) { return; }
    const badge = s => `<span class="badge ${esc(s)}">${esc(s)}</span>`;
    const t = iso => iso ? new Date(iso).toLocaleString([], { dateStyle: "short", timeStyle: "short" }) : "–";
    $("history-syncs").innerHTML = h.syncs.length ? `<table class="table"><tr><th>Time</th><th>Phone</th><th>Type</th>
        <th>Trigger</th><th>Status</th><th>Downloaded</th><th>Already on PC</th><th>Failed</th><th>Deleted on phone</th></tr>
        ${h.syncs.map(s => `<tr><td>${t(s.requested_at)}</td><td>${esc(s.device_name || "–")}</td><td>${esc(s.mode)}</td>
        <td>${esc(s.trigger)}</td><td>${badge(s.status)}${s.error ? `<br><small class="muted-text">${esc(s.error)}</small>` : ""}</td>
        <td>${s.photos_uploaded}</td><td>${s.photos_skipped}</td><td>${s.photos_failed}</td><td>${s.photos_deleted}</td></tr>`).join("")}
        </table>` : `<p class="empty-state">No syncs yet.</p>`;
    $("history-scans").innerHTML = h.scans.length ? `<table class="table"><tr><th>Time</th><th>Trigger</th><th>Status</th>
        <th>Scanned</th><th>From cache</th><th>Duplicates</th><th>Similar</th><th>Blurry</th><th>Low quality</th></tr>
        ${h.scans.map(s => `<tr><td>${t(s.started_at)}</td><td>${esc(s.trigger)}</td><td>${badge(s.status)}</td>
        <td>${s.photos_scanned}</td><td>${s.cache_hits}</td><td>${s.duplicates_found}</td><td>${s.similar_found}</td>
        <td>${s.blurry_found}</td><td>${s.low_quality_found}</td></tr>`).join("")}</table>`
        : `<p class="empty-state">No scans yet.</p>`;
    const errors = h.events.filter(e => e.level === "error").length;
    $("tabErrors").textContent = errors || "";
    $("history-events").innerHTML = h.events.length ? `<table class="table"><tr><th>Time</th><th>Type</th><th>Area</th>
        <th>Message</th></tr>${h.events.map(e => `<tr><td>${t(e.ts)}</td><td>${badge(e.level)}</td><td>${esc(e.source)}</td>
        <td>${esc(e.message)}</td></tr>`).join("")}</table>` : `<p class="empty-state">No messages yet.</p>`;
}

// ------------------------------------------------------------------ tabs
document.querySelectorAll(".tabs").forEach(group => {
    group.addEventListener("click", e => {
        const btn = e.target.closest(".tab");
        if (!btn) return;
        group.querySelectorAll(".tab").forEach(b => b.classList.toggle("active", b === btn));
        document.querySelectorAll(`[id^="${group.dataset.group}-"]`).forEach(body =>
            (body.hidden = body.id !== `${group.dataset.group}-${btn.dataset.tab}`));
    });
});

// ------------------------------------------------------------------ actions
async function requestSync(mode) {
    try {
        await api("/api/sync/request", { mode });
        const online = lastStatus && lastStatus.devices.some(d => d.online);
        flash($("controlMessage"), online ? `${mode === "all" ? "Full" : "New-photo"} sync requested – the phone starts within ~20 seconds.`
            : "Sync requested. Your phone is offline, so it will sync as soon as it reconnects.");
        refreshStatus(); refreshHistory();
    } catch (e) { flash($("controlMessage"), e.message, true); }
}
$("syncNowBtn").addEventListener("click", () => requestSync(lastStatus && lastStatus.settings.auto_sync_scope === "all" ? "all" : "new"));
$("syncNewBtn").addEventListener("click", () => requestSync("new"));
$("syncAllBtn").addEventListener("click", () => requestSync("all"));

$("scanNowBtn").addEventListener("click", async () => {
    const r = await api("/api/sync/scan", {});
    flash($("controlMessage"), r.queued ? "Scanning photos waiting in the library…" : "A scan is already running.");
    setTimeout(refreshStatus, 400);
});

$("pairBtn").addEventListener("click", async () => {
    try { await api("/api/sync/pairing-code", {}); refreshStatus(); }
    catch (e) { flash($("controlMessage"), e.message, true); }
});

$("deviceList").addEventListener("click", async e => {
    const id = e.target.dataset.revoke;
    if (!id) return;
    if (!confirm("Disconnect this phone? It will need to be paired again. Synced photos stay on the PC.")) return;
    await api(`/api/sync/device/${id}/revoke`, {});
    refreshStatus();
});

async function saveSettings(values, messageEl) {
    try {
        await api("/api/sync/settings", values);
        flash(messageEl, "Saved ✓");
        refreshStatus();
    } catch (e) { flash(messageEl, e.message, true); }
}
$("autoSync").addEventListener("change", e => saveSettings({ auto_sync: e.target.checked }, $("controlMessage")));
$("autoScan").addEventListener("change", e => saveSettings({ auto_scan_after_sync: e.target.checked }, $("controlMessage")));
$("wifiOnly").addEventListener("change", e => saveSettings({ wifi_only: e.target.checked }, $("controlMessage")));
$("frequency").addEventListener("change", e => saveSettings({ scan_frequency: e.target.value }, $("controlMessage")));
$("autoScope").addEventListener("change", e => saveSettings({ auto_sync_scope: e.target.value }, $("controlMessage")));

const thresholdIds = ["similarity_threshold", "blur_threshold", "large_file_mb", "dark_threshold",
    "bright_threshold", "low_contrast_threshold", "min_megapixels"];
thresholdIds.forEach(id => $(id).addEventListener("input", () => ($(id).dataset.dirty = "1")));
$("saveSettingsBtn").addEventListener("click", async () => {
    const values = {};
    thresholdIds.forEach(id => (values[id] = $(id).value));
    await saveSettings(values, $("settingsMessage"));
    thresholdIds.forEach(id => delete $(id).dataset.dirty);
});
$("rescanBtn").addEventListener("click", async () => {
    const r = await api("/api/sync/rescan", {});
    flash($("settingsMessage"), `Re-checking ${r.photos} photo(s) with the current settings…`);
    setTimeout(refreshStatus, 400);
});

// ------------------------------------------------------------------ select individual photos
let available = [];
const chosen = new Set();
function updateChosen() {
    $("selectCount").textContent = `${chosen.size} selected`;
    $("fetchSelected").disabled = !chosen.size;
}
$("selectBtn").addEventListener("click", async () => {
    const r = await api("/api/sync/available");
    available = r.photos;
    chosen.clear();
    $("selectAll").checked = false;
    $("availableGrid").innerHTML = available.length ? available.map(p => `
        <label class="photo-tile">
            <input type="checkbox" data-pick="${p.id}">
            ${p.has_thumb ? `<img src="/gallery/thumb/${p.id}" alt="${esc(p.filename)}" loading="lazy">` : `<div class="no-thumb">🖼️</div>`}
            <small title="${esc(p.filename)}">${esc(p.filename)}</small>
            <small>${p.date_added ? new Date(p.date_added * 1000).toLocaleDateString() : ""} · ${p.size ? (p.size / 1048576).toFixed(1) + " MB" : ""}${p.sync_status === "failed" ? " · failed before" : ""}</small>
        </label>`).join("")
        : `<p class="empty-state">Nothing to pick yet. Run “Sync Newly Added Photos” once so the PC learns what is on your phone,
           or everything is already synced.</p>`;
    updateChosen();
    $("selectModal").hidden = false;
});
$("availableGrid").addEventListener("change", e => {
    const id = +e.target.dataset.pick;
    if (!id) return;
    e.target.checked ? chosen.add(id) : chosen.delete(id);
    updateChosen();
});
$("selectAll").addEventListener("change", e => {
    document.querySelectorAll("[data-pick]").forEach(box => {
        box.checked = e.target.checked;
        e.target.checked ? chosen.add(+box.dataset.pick) : chosen.delete(+box.dataset.pick);
    });
    updateChosen();
});
const closeSelect = () => ($("selectModal").hidden = true);
$("closeModal").addEventListener("click", closeSelect);
$("cancelSelect").addEventListener("click", closeSelect);
$("fetchSelected").addEventListener("click", async () => {
    try {
        const r = await api("/api/sync/select", { photo_ids: [...chosen] });
        closeSelect();
        flash($("controlMessage"), `${r.requested} photo(s) requested – the phone sends them on its next check-in.`);
        refreshStatus();
    } catch (e) { flash($("controlMessage"), e.message, true); }
});

// ------------------------------------------------------------------ start
refreshStatus();
refreshResults();
refreshHistory();
setInterval(refreshStatus, 3000);
setInterval(refreshHistory, 10000);
setInterval(refreshResults, 15000);
