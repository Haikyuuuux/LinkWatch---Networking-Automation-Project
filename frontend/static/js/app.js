/* LinkWatch front end. Everything from the server or a device is HTML-escaped before display. */
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ESC[c]);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const S = { info: null, inventory: [], state: { facts: {}, topology: null, audit: {}, reachability: null, monitor: { checked_at: null, devices: {}, all_reachable: false }, config_monitor: { enabled: false, status: "stopped", devices: {}, alerts: [] }, events: [], sim_up: null }, rules: [], changes: [], backups: {}, rollback: null, deviceConfigs: {} };
  let monitorBusy = false;
  let monitoredDiscoveryJob = null;
  let knownConfigAlerts = null;
  let showAllConfigAlerts = false;
  let selectedNodeId = null;
  let topoNodePositions = {};
  let topoSuppressClick = false;
  let deviceFilterText = "";
  const CONFIG_ALERTS_PREVIEW_COUNT = 3;

  /* ------------------------------------------------------------------ theme */
  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    const isDark = theme === "dark";
    $(".icon-moon").hidden = isDark;
    $(".icon-sun").hidden = !isDark;
    localStorage.setItem("netpilot-theme", theme);
    if (S.state.topology) renderTopology();
  }

  /* ---------------------------------------------------------------- helpers */
  async function api(method, url, body) {
    const opt = { method, headers: {} };
    if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
    let res;
    try { res = await fetch(url, opt); } catch (e) { throw new Error("Cannot reach the LinkWatch server. Is it still running?"); }
    let payload = null;
    try { payload = await res.json(); } catch (e) { /* not JSON */ }
    if (!res.ok || !payload || payload.ok === false) throw new Error((payload && payload.error) || `Request failed (HTTP ${res.status}).`);
    return payload.data;
  }
  let noticeTimer;
  function notify(msg, kind = "info") {
    const box = $("#notice");
    const textEl = $("#notice-text");
    box.className = `notice ${kind}`;
    if (textEl) textEl.textContent = msg;
    else box.textContent = msg;
    box.hidden = false;
    clearTimeout(noticeTimer);
    if (kind !== "error") noticeTimer = setTimeout(() => { box.hidden = true; }, 6000);
  }
  function confirmAction({ title = "Confirm action", message = "", confirmLabel = "Confirm", danger = false } = {}) {
    const dlg = $("#confirm-dialog");
    if (!dlg || typeof dlg.showModal !== "function") return Promise.resolve(window.confirm(message));
    $("#confirm-title").textContent = title;
    $("#confirm-message").textContent = message;
    const acceptBtn = $("#confirm-accept");
    acceptBtn.textContent = confirmLabel;
    acceptBtn.className = `btn ${danger ? "danger" : "primary"}`;
    return new Promise((resolve) => {
      const cleanup = () => {
        dlg.removeEventListener("close", onClose);
        $("#confirm-cancel").removeEventListener("click", onCancel);
      };
      const onClose = () => { cleanup(); resolve(dlg.returnValue === "confirm"); };
      const onCancel = () => { dlg.close("cancel"); };
      dlg.addEventListener("close", onClose, { once: true });
      $("#confirm-cancel").addEventListener("click", onCancel, { once: true });
      dlg.showModal();
    });
  }
  async function busy(btn, task) {
    if (btn) {
      btn.disabled = true;
      btn.classList.add("is-busy");
      btn.setAttribute("aria-busy", "true");
    }
    try { return await task(); } catch (e) { notify(e.message, "error"); return undefined; }
    finally {
      if (btn) {
        btn.disabled = false;
        btn.classList.remove("is-busy");
        btn.removeAttribute("aria-busy");
      }
    }
  }
  const fmtSec = (s) => (s < 60 ? `${s.toFixed(s < 10 ? 1 : 0)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`);
  const when = (iso) => (iso ? new Date(iso).toLocaleTimeString() : "-");
  const stamp = (ts) => { const m = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/.exec(ts); return m ? new Date(Date.UTC(m[1], m[2] - 1, m[3], m[4], m[5], m[6])).toLocaleString() : ts; };
  const scoreClass = (n) => (n >= 90 ? "ok" : n >= 60 ? "warn" : "bad");
  const badge = (kind, text) => `<span class="badge ${kind}">${esc(text)}</span>`;
  const STATUS = { queued: ["muted", "waiting"], running: ["run", "running"], ok: ["ok", "done"], failed: ["bad", "failed"] };
  const eventKindLabel = (kind) => ({ crud: "operation", bulk: "configuration push", backup_restore: "backup restore" })[kind] || kind;

  function go(tab) {
    $$(".tab").forEach((s) => { s.hidden = s.id !== `tab-${tab}`; });
    $$(".tabs button").forEach((b) => {
      const active = b.dataset.tab === tab;
      b.classList.toggle("active", active);
      if (b.getAttribute("role") === "tab") b.setAttribute("aria-selected", String(active));
    });
    const demoMenu = $(".demo-menu");
    if (demoMenu) {
      demoMenu.open = false;
      demoMenu.classList.toggle("active", tab === "guide");
    }
    window.scrollTo(0, 0);
  }

  async function waitJob(jobId, box) {
    for (;;) {
      const job = await api("GET", `/api/jobs/${jobId}`);
      if (box) renderJob(box, job);
      if (job.status !== "running") {
        S.deviceConfigs = {};
        await refreshState();
        return job;
      }
      await sleep(350);
    }
  }
  async function runJob(kind, body, box) {
    const { job_id } = await api("POST", `/api/jobs/${kind}`, body || {});
    return waitJob(job_id, box);
  }
  let jobOutputSeq = 0;
  function renderJob(box, job) {
    const autoOpenOutput = Boolean(job.meta && typeof job.meta.action === "string" && job.meta.action.startsWith("read_"));
    const rows = Object.entries(job.devices).map(([name, e]) => {
      const [k, t] = STATUS[e.status] || STATUS.queued;
      const outId = e.result && e.result.output ? `job-out-${++jobOutputSeq}` : "";
      const output = e.result && e.result.output
        ? `<details class="crud-output"${autoOpenOutput ? " open" : ""}><summary>Show IOS CLI output</summary>
            <div class="terminal-wrap">
              <div class="terminal-bar">
                <div class="dots"><span></span><span></span><span></span></div>
                <span class="terminal-title">${esc(name)}# session output</span>
                <button type="button" class="terminal-copy" data-copy-target="${esc(outId)}">Copy</button>
              </div>
              <pre id="${esc(outId)}" class="console">${esc(e.result.output)}</pre>
            </div>
          </details>`
        : "";
      const backupFile = e.result && e.result.filename ? `<div class="hint">Backup file: ${esc(e.result.filename)}</div>` : "";
      const progress = e.status === "running"
        ? `<span class="job-status"><span class="inline-spinner" aria-hidden="true"></span>${badge(k, t)}</span>`
        : badge(k, t);
      const duration = e.duration == null ? "&mdash;" : `${esc(e.duration)} s`;
      const message = e.message ? esc(e.message) : "&mdash;";
      return `<tr><td><strong>${esc(name)}</strong></td><td>${progress}</td><td class="mono">${duration}</td><td class="mono">${message}${backupFile}${output}</td></tr>`;
    }).join("");
    box.innerHTML = `<div class="table-wrap"><table><thead><tr><th>Device</th><th>Status</th><th>Time</th><th>Result</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }
  function renderTiming(box, sum) {
    const max = Math.max(sum.manual_estimate_seconds, sum.sequential_seconds, sum.wall_seconds, 0.1);
    const row = (cls, label, sec) => `<div class="race-row"><span>${label}</span><div class="race-track"><div class="race-fill ${cls}" style="width:${Math.max(0.8, (sec / max) * 100)}%"></div></div><span class="race-time">${fmtSec(sec)}</span></div>`;
    box.innerHTML = `<div class="race"><h3>Manual vs automated: ${sum.ok} of ${sum.devices} devices changed</h3>
      ${row("manual", `By hand (estimate: ${sum.devices} devices x ${sum.manual_minutes_per_device} min)`, sum.manual_estimate_seconds)}
      ${row("seq", "Automated, one device after another", sum.sequential_seconds)}
      ${row("par", "Automated, all at once (measured)", sum.wall_seconds)}
      <p class="hint">The by-hand figure is an assumption (minutes per device is set in .env). The two automated figures are measured on this run.</p></div>`;
  }

  async function refreshState() {
    S.state = await api("GET", "/api/state");
    renderKpis(); renderOverview(); renderTopology(); renderCompliance(); renderReachability(); renderConfigMonitor();
  }

  /* --------------------------------------------------------- NOC KPI strip */
  function setKpiCardState(cardId, state) {
    const el = $(cardId);
    if (!el) return;
    el.classList.remove("ok", "warn", "bad", "is-loading");
    if (state) el.classList.add(state);
  }

  function renderKpis() {
    const total = S.inventory.length;
    const monitor = S.state.monitor || { devices: {} };
    let online = 0;
    let checkedDevices = 0;
    S.inventory.forEach((d) => {
      const probe = monitor.devices && monitor.devices[d.name];
      const f = S.state.facts && S.state.facts[d.name];
      const reach = probe ? probe.reachable : f ? f.reachable : null;
      if (reach !== null) {
        checkedDevices += 1;
        if (reach) online += 1;
      }
    });
    if ($("#kpi-devices")) {
      $("#kpi-devices").textContent = checkedDevices ? `${online}/${total}` : `${total}`;
      $("#kpi-devices-sub").textContent = checkedDevices
        ? (online === total ? "All inventory nodes online" : `${total - online} node(s) unreachable`)
        : "Awaiting initial SSH poll";
      setKpiCardState("#kpi-card-devices", checkedDevices ? (online === total ? "ok" : "bad") : "");
    }

    const topo = S.state.topology;
    if ($("#kpi-links")) {
      if (topo && Array.isArray(topo.links)) {
        const upLinks = topo.links.filter((l) => l.status === "up").length;
        const downLinks = topo.links.filter((l) => l.status === "down").length;
        $("#kpi-links").textContent = `${upLinks}/${topo.links.length}`;
        $("#kpi-links-sub").textContent = downLinks ? `${downLinks} link(s) administratively down` : "CDP neighbor links active";
        setKpiCardState("#kpi-card-links", downLinks ? "bad" : topo.links.length ? "ok" : "");
      } else {
        $("#kpi-links").textContent = "--";
        $("#kpi-links-sub").textContent = "Run CDP topology discovery";
        setKpiCardState("#kpi-card-links", "");
      }
    }

    const reach = S.state.reachability;
    if ($("#kpi-ospf")) {
      if (reach && Array.isArray(reach.rows) && reach.rows.length) {
        const neighbors = reach.rows.flatMap((r) => r.ospf_neighbors || []);
        const fullCount = neighbors.filter((n) => String(n.state || "").toUpperCase().startsWith("FULL")).length;
        $("#kpi-ospf").textContent = `${fullCount}/${neighbors.length}`;
        $("#kpi-ospf-sub").textContent = neighbors.length
          ? `${fullCount} FULL adjacency state(s)`
          : "0 OSPF neighbors reported";
        setKpiCardState("#kpi-card-ospf", neighbors.length ? (fullCount === neighbors.length ? "ok" : "warn") : "warn");
      } else {
        $("#kpi-ospf").textContent = "--";
        $("#kpi-ospf-sub").textContent = "Run Reachability probe";
        setKpiCardState("#kpi-card-ospf", "");
      }
    }

    const names = S.inventory.map((d) => d.name);
    const audited = names.filter((n) => S.state.audit[n] && S.state.audit[n].score !== undefined);
    if ($("#kpi-compliance")) {
      if (audited.length) {
        const avg = Math.round(audited.reduce((sum, n) => sum + S.state.audit[n].score, 0) / audited.length);
        $("#kpi-compliance").textContent = `${avg}%`;
        $("#kpi-compliance-sub").textContent = `${audited.length}/${total} device(s) audited`;
        setKpiCardState("#kpi-card-compliance", scoreClass(avg));
      } else {
        $("#kpi-compliance").textContent = "--";
        $("#kpi-compliance-sub").textContent = "Run Compliance audit";
        setKpiCardState("#kpi-card-compliance", "");
      }
    }

    const alerts = (S.state.config_monitor && S.state.config_monitor.alerts) || [];
    if ($("#kpi-alerts")) {
      $("#kpi-alerts").textContent = String(alerts.length);
      $("#kpi-alerts-sub").textContent = alerts.length
        ? `Latest on ${alerts[0].device}`
        : "No unauthorized drift";
      setKpiCardState("#kpi-card-alerts", alerts.length ? "warn" : "ok");
    }
  }

  /* --------------------------------------------------------------- overview */
  function renderOverview() {
    const monitor = S.state.monitor || { checked_at: null, devices: {} };
    const configMonitor = S.state.config_monitor || {};
    const configDevices = configMonitor.devices || {};
    const rows = S.inventory.map((d) => {
      const f = S.state.facts[d.name];
      const probe = monitor.devices && monitor.devices[d.name];
      const reachable = probe ? probe.reachable : f ? f.reachable : null;
      const config = configDevices[d.name] || {};
      const hasChange = config.status === "changed" || Boolean(config.last_change_at);
      const reachText = reachable === null ? "Checking" : reachable ? "Online" : "Offline";
      const reachKind = reachable === null ? "muted" : reachable ? "ok" : "bad";
      const configText = config.status === "error" ? "Check failed"
        : hasChange ? "Changed"
          : config.status === "baseline" ? "Baseline saved"
            : configMonitor.enabled ? "Watching" : "Waiting";
      const configKind = config.status === "error" ? "bad"
        : hasChange ? "warn"
          : configMonitor.enabled ? "ok" : "muted";
      const lastChange = config.last_change_at ? when(config.last_change_at) : "None yet";
      const searchHaystack = `${d.name} ${d.role} ${d.host} ${reachText} ${configText}`.toLowerCase();
      if (deviceFilterText && !searchHaystack.includes(deviceFilterText)) return "";
      const reachTitle = probe && probe.message ? ` title="${esc(probe.message)}"` : "";
      const configTitle = config.error ? ` title="${esc(config.error)}"` : "";
      return `<tr>
        <td><button type="button" class="device-jump-link" data-inspect-device="${esc(d.name)}" title="Inspect ${esc(d.name)} in Topology">${esc(d.name)}</button><span class="device-role">${esc(d.role)}</span></td>
        <td class="mono">${esc(d.host)}</td>
        <td${reachTitle}>${badge(reachKind, reachText)}</td>
        <td${configTitle}>${badge(configKind, configText)}</td>
        <td class="mono">${esc(lastChange)}</td>
      </tr>`;
    }).join("");
    $("#devices").innerHTML = rows
      ? `<table class="device-status-table"><thead><tr><th>Device</th><th>Management IP</th><th>SSH Status</th><th>Running-Config</th><th>Last change</th></tr></thead><tbody>${rows}</tbody></table>`
      : S.inventory.length
        ? `<p class="empty">No devices match "${esc(deviceFilterText)}".</p>`
        : '<p class="empty">No devices are configured.</p>';
    $("#events").innerHTML = S.state.events.length
      ? `<div class="table-wrap"><table><tbody>${S.state.events.slice(0, 12).map((e) => `<tr><td class="mono" style="width:120px">${esc(when(e.time))}</td><td style="width:155px">${badge(e.status === "ok" ? "ok" : "warn", eventKindLabel(e.kind))}</td><td>${esc(e.message)}</td></tr>`).join("")}</tbody></table></div>`
      : '<p class="empty">Nothing has happened yet.</p>';
  }

  function renderConfigMonitor() {
    const state = S.state.config_monitor || {};
    const status = $("#config-monitor-status");
    const checked = state.checked_at ? when(state.checked_at) : "not checked yet";
    const descriptions = {
      ok: "Watching for changes",
      degraded: "Some devices could not be checked",
      error: "Monitor error",
      stopped: "Monitor is not running",
    };
    status.textContent = `${descriptions[state.status] || "Monitor starting"} · every ${state.interval_seconds || S.info.config_monitor_interval_seconds}s · checked ${checked}${state.last_error ? ` · ${state.last_error}` : ""}`;

    const alerts = state.alerts || [];
    const alertCount = $("#config-alert-count");
    if (alertCount) {
      alertCount.textContent = String(alerts.length);
      alertCount.className = `badge ${alerts.length ? "warn" : "muted"}`;
      alertCount.setAttribute("aria-label", `${alerts.length} configuration change alert${alerts.length === 1 ? "" : "s"}`);
    }

    if (knownConfigAlerts === null) knownConfigAlerts = new Set(alerts.map((alert) => alert.id));
    else {
      alerts.forEach((alert) => {
        if (!knownConfigAlerts.has(alert.id)) {
          notify(`${alert.device} configuration changed: ${alert.summary}`, "info");
          knownConfigAlerts.add(alert.id);
        }
      });
    }

    const alertsToggle = $("#config-alerts-toggle");
    if (alerts.length <= CONFIG_ALERTS_PREVIEW_COUNT) showAllConfigAlerts = false;
    alertsToggle.hidden = alerts.length <= CONFIG_ALERTS_PREVIEW_COUNT;
    alertsToggle.textContent = showAllConfigAlerts
      ? `Show latest ${CONFIG_ALERTS_PREVIEW_COUNT}`
      : `View all ${alerts.length} alerts`;
    alertsToggle.setAttribute("aria-expanded", String(showAllConfigAlerts));

    $("#config-alerts").innerHTML = alerts.length
      ? alerts.slice(0, showAllConfigAlerts ? alerts.length : CONFIG_ALERTS_PREVIEW_COUNT).map((alert) => {
        const failed = alert.compliance ? alert.compliance.failed : [];
        const diff = (alert.changes || []).map((line) => {
          const prefix = line.type === "add" ? "+" : line.type === "del" ? "-" : line.type === "context" ? " " : "";
          return `<span class="${esc(line.type)}">${esc(prefix + line.text)}</span>`;
        }).join("\n");
        return `<article class="config-alert">
          <div class="config-alert-head"><strong>${esc(alert.device)} configuration changed</strong>
            ${badge(failed.length ? "bad" : "warn", failed.length ? `${failed.length} policy issue(s)` : "change detected")}</div>
          <p class="hint">${esc(when(alert.detected_at))} · ${esc(alert.summary)}</p>
          ${failed.length ? `<p class="hint">Policy findings: ${failed.map(esc).join(", ")}</p>` : ""}
          <details><summary>Show what changed</summary><pre class="config-alert-diff">${diff || "No displayable lines (a sensitive value may have changed)."}</pre>
            ${alert.omitted_lines ? `<p class="hint">${esc(alert.omitted_lines)} additional diff line(s) omitted.</p>` : ""}</details>
        </article>`;
      }).join("")
      : '<p class="empty">No config changes detected since the baseline was captured.</p>';
  }

  async function watchAutomaticDiscovery(jobId) {
    if (monitoredDiscoveryJob === jobId) return;
    monitoredDiscoveryJob = jobId;
    try {
      for (;;) {
        const job = await api("GET", `/api/jobs/${jobId}`);
        if (job.status !== "running") {
          await refreshState();
          return;
        }
        await sleep(1000);
      }
    } catch (e) {
      notify(`Automatic discovery status unavailable: ${e.message}`, "error");
    }
  }

  async function pollMonitor() {
    if (!S.info || monitorBusy || document.visibilityState === "hidden") return;
    monitorBusy = true;
    try {
      const result = await api("GET", "/api/monitor");
      await refreshState();
      const devices = Object.values(result.devices);
      const reachable = devices.filter((device) => device.reachable).length;
      const checked = result.checked_at ? when(result.checked_at) : "not checked";
      $("#monitor-status").textContent =
        `${reachable}/${devices.length} devices reachable by SSH · checked ${checked}`;
      if (result.discovery_job_id) watchAutomaticDiscovery(result.discovery_job_id);
    } catch (e) {
      $("#monitor-status").textContent = `Automatic monitoring unavailable: ${e.message}`;
    } finally {
      monitorBusy = false;
    }
  }

  /* ---------------------------------------- Packet Tracer style topology */
  function highlightTopologyFocus(focusId) {
    const svg = $("#topo svg");
    if (!svg) return;
    const links = $$(".pt-link", svg);
    const nodes = $$(".node", svg);
    if (!focusId) {
      links.forEach((el) => el.classList.remove("is-dimmed", "is-connected"));
      nodes.forEach((el) => el.classList.remove("is-dimmed"));
      return;
    }
    const connected = new Set([focusId]);
    links.forEach((el) => {
      const match = el.dataset.a === focusId || el.dataset.b === focusId;
      el.classList.toggle("is-connected", match);
      el.classList.toggle("is-dimmed", !match);
      if (match) {
        connected.add(el.dataset.a);
        connected.add(el.dataset.b);
      }
    });
    nodes.forEach((el) => el.classList.toggle("is-dimmed", !connected.has(el.dataset.node)));
  }

  function renderTopology() {
    const t = S.state.topology, box = $("#topo");
    const resetBtn = $("#topo-reset-layout");
    if (resetBtn) resetBtn.hidden = !Object.keys(topoNodePositions).length;
    if (!t) { box.innerHTML = '<p class="empty">Run "Discover again" to populate the CDP logical workspace.</p>'; renderSimLinkControl([]); return; }
    const isDark = document.documentElement.dataset.theme === "dark";
    const pillBg = isDark ? "#0d1524" : "#ffffff";
    const pillBorder = isDark ? "#2d4263" : "#bcc8d6";
    const textFill = isDark ? "#e2e8f0" : "#0f172a";
    const gridStroke = isDark ? "rgba(148, 163, 184, 0.08)" : "rgba(15, 23, 42, 0.06)";

    const W = 760, H = 450, cx = W / 2, cy = H / 2, R = 158, n = t.nodes.length, pos = {};
    t.nodes.forEach((node, i) => {
      if (topoNodePositions[node.id]) {
        pos[node.id] = topoNodePositions[node.id];
      } else {
        const a = (i / n) * 2 * Math.PI - Math.PI / 2;
        pos[node.id] = n === 1 ? [cx, cy] : [cx + R * Math.cos(a), cy + R * Math.sin(a)];
      }
    });

    if (!selectedNodeId && t.nodes.length) {
      const firstManaged = t.nodes.find((node) => !node.external) || t.nodes[0];
      selectedNodeId = firstManaged.id;
    }

    const defs = `<defs>
      <pattern id="pt-logical-grid" width="24" height="24" patternUnits="userSpaceOnUse">
        <path d="M 24 0 L 0 0 0 24" fill="none" stroke="${gridStroke}" stroke-width="1"/>
        <circle cx="0" cy="0" r="1.1" fill="${gridStroke}"/>
      </pattern>
    </defs>
    <rect width="${W}" height="${H}" fill="url(#pt-logical-grid)"/>`;

    const pairGroups = {};
    t.links.forEach((l, idx) => {
      const key = [l.a, l.b].sort().join("|");
      (pairGroups[key] ||= []).push(idx);
    });

    const lines = t.links.map((l, idx) => {
      const [x1, y1] = pos[l.a], [x2, y2] = pos[l.b];
      const dx = x2 - x1, dy = y2 - y1, len = Math.max(1, Math.hypot(dx, dy));
      const ux = dx / len, uy = dy / len;
      const nx = -uy, ny = ux;
      const key = [l.a, l.b].sort().join("|");
      const group = pairGroups[key];
      const slot = group.indexOf(idx) - (group.length - 1) / 2;
      const curveOffset = group.length > 1 ? slot * 42 : 0;
      const midX = (x1 + x2) / 2 + nx * curveOffset;
      const midY = (y1 + y2) / 2 + ny * curveOffset;
      const quadAt = (f) => {
        const inv = 1 - f;
        return [
          inv * inv * x1 + 2 * inv * f * midX + f * f * x2,
          inv * inv * y1 + 2 * inv * f * midY + f * f * y2,
        ];
      };
      const [ax, ay] = quadAt(0.31), [bx, by] = quadAt(0.69);
      const [ledAx, ledAy] = quadAt(Math.min(0.24, 42 / len));
      const [ledBx, ledBy] = quadAt(Math.max(0.76, 1 - 42 / len));
      const short = (s) => s.replace("GigabitEthernet", "Gi").replace("FastEthernet", "Fa");
      const isDown = l.status === "down";
      const isUp = l.status === "up";
      const color = isDown ? "#ef4444" : isUp ? "#10b981" : "#94a3b8";

      const labelPill = (lx, ly, txt) => `
        <rect x="${lx - 23}" y="${ly - 9}" width="46" height="17" rx="3" fill="${pillBg}" stroke="${pillBorder}" stroke-width="1"/>
        <text class="link-label" x="${lx}" y="${ly + 3}" text-anchor="middle">${esc(txt)}</text>`;

      const portLed = (px, py) => `
        <circle cx="${px}" cy="${py}" r="5.5" fill="${pillBg}"/>
        <circle cx="${px}" cy="${py}" r="4" fill="${color}"/>`;

      const [stateX, stateY] = quadAt(0.5);
      const state = isDown
        ? `<rect x="${stateX - 34}" y="${stateY - 10}" width="68" height="18" rx="3" fill="#dc2626"/>
           <text class="link-state" x="${stateX}" y="${stateY + 2.5}" text-anchor="middle">LINK DOWN</text>`
        : "";

      return `<g class="pt-link" data-a="${esc(l.a)}" data-b="${esc(l.b)}">
        <path d="M ${x1} ${y1} Q ${midX} ${midY} ${x2} ${y2}" fill="none" stroke="${color}" stroke-width="${isDown ? 3 : 2.2}" ${isDown ? 'stroke-dasharray="6 4"' : ""}/>
        ${portLed(ledAx, ledAy)}
        ${portLed(ledBx, ledBy)}
        ${labelPill(ax, ay, short(l.a_if))}
        ${labelPill(bx, by, short(l.b_if))}
        ${state}
      </g>`;
    }).join("");

    const nodes = t.nodes.map((node) => {
      const [x, y] = pos[node.id];
      const fill = node.external ? "#94a3b8" : node.reachable ? "#10b981" : "#ef4444";
      const isSelected = selectedNodeId === node.id;
      const selectRing = `<circle class="node-select-ring" cx="${x}" cy="${y}" r="42" fill="none" stroke="transparent"/>`;
      const shape = node.external
        ? `<circle class="topology-external" cx="${x}" cy="${y}" r="27" fill="${fill}" stroke="${pillBg}" stroke-width="3"/>
          <text x="${x}" y="${y + 5}" text-anchor="middle" fill="#fff" font-weight="700" font-size="17">?</text>`
        : `<image class="topology-device-image" href="/static/img/${node.role === "switch" ? "switch" : "router"}.png"
            x="${x - 36}" y="${y - 27}" width="72" height="50" preserveAspectRatio="xMidYMid meet"/>
          <circle class="node-status-halo" cx="${x + 28}" cy="${y + 18}" r="7.5" fill="${pillBg}"/>
          <circle cx="${x + 28}" cy="${y + 18}" r="5.2" fill="${fill}"/>`;
      const kind = node.external ? "External device" : node.role;
      return `<g class="node${isSelected ? " selected" : ""}" tabindex="0" role="button" aria-label="${esc(kind)} ${esc(node.id)}" data-node="${esc(node.id)}">
        ${selectRing}
        ${shape}
        <rect x="${x - 36}" y="${y + 33}" width="72" height="19" rx="3" fill="${pillBg}" fill-opacity="0.88" stroke="${isSelected ? "var(--accent)" : pillBorder}" stroke-width="1"/>
        <text x="${x}" y="${y + 46}" text-anchor="middle" font-family="var(--mono)" font-size="11.5" font-weight="700" fill="${textFill}">${esc(node.id)}</text>
      </g>`;
    }).join("");

    box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Cisco Packet Tracer style logical topology">${defs}${lines}${nodes}</svg>`;
    const svg = $("svg", box);
    let dragState = null;
    svg.addEventListener("pointerdown", (e) => {
      const nodeEl = e.target.closest(".node");
      if (!nodeEl || e.button !== 0) return;
      const id = nodeEl.dataset.node;
      const rect = svg.getBoundingClientRect();
      const [sx, sy] = pos[id];
      dragState = { id, nodeEl, pointerId: e.pointerId, startX: e.clientX, startY: e.clientY, origX: sx, origY: sy, scaleX: W / rect.width, scaleY: H / rect.height, moved: false };
    });
    svg.addEventListener("pointermove", (e) => {
      if (!dragState) return;
      const dx = (e.clientX - dragState.startX) * dragState.scaleX;
      const dy = (e.clientY - dragState.startY) * dragState.scaleY;
      if (!dragState.moved && Math.hypot(dx, dy) < 4) return;
      if (!dragState.moved) {
        dragState.moved = true;
        dragState.nodeEl.classList.add("is-dragging");
        try { svg.setPointerCapture(dragState.pointerId); } catch (_) { /* ignore */ }
      }
      const nx = Math.max(48, Math.min(W - 48, dragState.origX + dx));
      const ny = Math.max(40, Math.min(H - 60, dragState.origY + dy));
      topoNodePositions[dragState.id] = [nx, ny];
      dragState.nodeEl.setAttribute("transform", `translate(${nx - dragState.origX}, ${ny - dragState.origY})`);
    });
    const finishDrag = (e) => {
      if (!dragState) return;
      const wasMoved = dragState.moved;
      const draggedId = dragState.id;
      dragState.nodeEl.classList.remove("is-dragging");
      if (wasMoved) {
        try { svg.releasePointerCapture(e.pointerId); } catch (_) { /* ignore */ }
      }
      dragState = null;
      if (wasMoved) {
        topoSuppressClick = true;
        selectedNodeId = draggedId;
        renderTopology();
      }
    };
    svg.addEventListener("pointerup", finishDrag);
    svg.addEventListener("pointercancel", finishDrag);
    svg.addEventListener("mouseover", (e) => {
      const nodeEl = e.target.closest(".node");
      highlightTopologyFocus(nodeEl ? nodeEl.dataset.node : null);
    });
    svg.addEventListener("mouseleave", () => highlightTopologyFocus(null));

    renderSimLinkControl(t.links);
    if (selectedNodeId && t.nodes.some((x) => x.id === selectedNodeId)) showNode(selectedNodeId);
  }

  function renderSimLinkControl(links) {
    const control = $("#sim-link-controls");
    control.hidden = !S.info || S.info.mode !== "simulation";
    if (control.hidden) return;
    const select = $("#sim-link"), keep = select.value;
    const candidates = links.filter((l) => !l.external && S.inventory.some((d) => d.name === l.a));
    select.innerHTML = candidates.map((l) => {
      const value = `${l.a}|${l.a_if}`;
      return `<option value="${esc(value)}">${esc(l.a)} ${esc(l.a_if)} - ${esc(l.b)} ${esc(l.b_if)} (${esc(l.status)})</option>`;
    }).join("");
    if (candidates.some((l) => `${l.a}|${l.a_if}` === keep)) select.value = keep;
    select.disabled = !candidates.length;
    $("#sim-link-toggle").disabled = !candidates.length;
    const chosen = candidates.find((l) => `${l.a}|${l.a_if}` === select.value);
    $("#sim-link-toggle").textContent = chosen && chosen.status === "down" ? "Restore link" : "Shut link";
  }

  function extractOspfSection(config) {
    const lines = String(config || "").split(/\r?\n/);
    const out = [];
    let inOspf = false;
    for (const line of lines) {
      if (/^router\s+ospf\b/i.test(line.trim())) {
        inOspf = true;
        out.push(line);
      } else if (inOspf) {
        if (line === "!" || (line && !/^\s/.test(line))) {
          inOspf = false;
        } else {
          out.push(line);
        }
      }
    }
    return out.join("\n");
  }

  function renderInspectorConfigBody(id, entry) {
    const box = $("#topo-node-config");
    if (!box || selectedNodeId !== id) return;
    if (!entry) {
      box.innerHTML = '<p class="hint">Loading running configuration...</p>';
      return;
    }
    if (entry.error) {
      box.innerHTML = `<p class="hint" style="color:var(--bad)">${esc(entry.error)}</p>`;
      return;
    }
    const ospfText = extractOspfSection(entry.config);
    const ospfBlock = ospfText
      ? `<div class="pt-ospf-summary">
          <div class="pt-config-label">OSPF ROUTING CONFIG</div>
          <pre class="console pt-config-pre">${esc(ospfText)}</pre>
        </div>`
      : "";
    box.innerHTML = `
      ${ospfBlock}
      <div class="terminal-wrap">
        <div class="terminal-bar">
          <div class="dots"><span></span><span></span><span></span></div>
          <span class="terminal-title">${esc(id)}# show running-config</span>
          <button type="button" class="terminal-copy" data-copy-target="topo-running-config">Copy</button>
        </div>
        <pre id="topo-running-config" class="console pt-config-pre">${esc(entry.config)}</pre>
      </div>`;
  }

  async function loadNodeConfig(id, force = false) {
    if (!force && S.deviceConfigs[id]) {
      renderInspectorConfigBody(id, S.deviceConfigs[id]);
      return;
    }
    renderInspectorConfigBody(id, null);
    try {
      const data = await api("GET", `/api/devices/${encodeURIComponent(id)}/config`);
      S.deviceConfigs[id] = { config: data.config };
    } catch (e) {
      S.deviceConfigs[id] = { error: e.message };
    }
    renderInspectorConfigBody(id, S.deviceConfigs[id]);
  }

  function showNode(id) {
    selectedNodeId = id;
    $$("#topo .node").forEach((el) => el.classList.toggle("selected", el.dataset.node === id));
    const f = S.state.facts[id], node = (S.state.topology && S.state.topology.nodes.find((x) => x.id === id)) || {};
    const statusBadge = node.external
      ? badge("muted", "EXTERNAL")
      : badge(node.reachable ? "ok" : "bad", node.reachable ? "ONLINE" : "OFFLINE");
    const ifs = f && f.interfaces.length
      ? `<table><thead><tr><th>Port</th><th>IPv4 Address</th><th>Link</th></tr></thead><tbody>${f.interfaces.map((i) => {
        const up = i.protocol === "up" && i.status === "up";
        return `<tr>
          <td class="mono"><span class="pt-led ${up ? "up" : "down"}" style="margin-right:6px;vertical-align:middle"></span>${esc(i.name.replace("GigabitEthernet", "Gi"))}</td>
          <td class="mono">${esc(i.ip || "unassigned")}</td>
          <td>${badge(up ? "ok" : "bad", up ? "up/up" : "down")}</td>
        </tr>`;
      }).join("")}</tbody></table>`
      : '<p class="hint">No interface table reported.</p>';
    const quickActions = !node.external
      ? `<div class="pt-inspector-actions">
          <button type="button" class="btn small" data-node-backup="${esc(id)}">Backup config</button>
          <button type="button" class="btn small" data-node-audit="${esc(id)}">Audit device</button>
          <button type="button" class="btn small" data-node-operate="${esc(id)}">Operate &rarr;</button>
        </div>`
      : "";
    const configSection = !node.external
      ? `<div class="pt-inspector-section">
          <div class="pt-inspector-subhead">
            <span>RUNNING CONFIGURATION</span>
            <button type="button" class="link" data-node-refresh-config="${esc(id)}">Refresh</button>
          </div>
          <div id="topo-node-config"></div>
        </div>`
      : '<p class="hint">External CDP neighbor — no managed configuration available.</p>';
    $("#topo-detail").innerHTML = `
      <div class="pt-inspector-head">DEVICE INSPECTOR // CLI &amp; PORTS</div>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
        <h3 style="margin:0;font-family:var(--mono);font-size:1.05rem">${esc(id)}</h3>
        ${statusBadge}
      </div>
      <dl class="pt-inspector-meta">
        <dt>Platform</dt><dd>${esc(node.model || (node.external ? "External neighbor" : "Cisco IOS"))}</dd>
        <dt>IOS Ver</dt><dd>${esc(node.version || "-")}</dd>
        <dt>Mgmt IP</dt><dd>${esc(node.mgmt_ip || "-")}</dd>
      </dl>
      ${quickActions}
      ${ifs}
      ${configSection}`;
    if (!node.external) loadNodeConfig(id);
  }

  /* ------------------------------------------------------------- compliance */
  function renderCompliance() {
    const names = S.inventory.map((d) => d.name), audit = S.state.audit;
    const done = names.filter((n) => audit[n] && audit[n].score !== undefined);
    const box = $("#comp-matrix");
    if (!done.length) { $("#comp-summary").innerHTML = ""; box.innerHTML = '<p class="empty">No audit yet. Click "Run audit".</p>'; return; }
    const avg = Math.round(done.reduce((s, n) => s + audit[n].score, 0) / done.length);
    $("#comp-summary").innerHTML = `<div class="score"><div><div class="score-big ${scoreClass(avg)}">${avg}%</div><div class="hint">average across ${done.length} device(s), checked ${esc(when(S.state.audit_at))}</div></div>
      <div class="bars">${names.map((n) => { const a = audit[n]; const s = a && a.score !== undefined ? a.score : null;
        return `<div class="bar-row"><strong>${esc(n)}</strong><div class="bar-track"><div class="bar-fill ${s === null ? "" : scoreClass(s)}" style="width:${s ?? 0}%"></div></div><span class="mono">${s === null ? "n/a" : s + "%"}</span></div>`; }).join("")}</div></div>`;
    const head = `<tr><th>Policy rule</th>${names.map((n) => `<th class="c">${esc(n)}</th>`).join("")}</tr>`;
    const body = S.rules.map((r) => `<tr><td><strong>${esc(r.title)}</strong> <span class="sev ${esc(r.severity)}">${esc(r.severity)}</span><div class="hint">${esc(r.why)}</div></td>${names.map((n) => {
      const a = audit[n]; if (!a || a.results === undefined) return '<td class="c">-</td>';
      return a.results[r.id] ? '<td class="c cell-ok" aria-label="pass">&#10003;</td>' : '<td class="c cell-bad" aria-label="fail">&#10007;</td>'; }).join("")}</tr>`).join("");
    box.innerHTML = `<table><thead>${head}</thead><tbody>${body}</tbody></table>`;
  }

  /* ----------------------------------------------------------- reachability */
  function ospfStateBadge(state) {
    const raw = String(state || "UNKNOWN").trim();
    const upper = raw.toUpperCase();
    const kind = upper.startsWith("FULL") ? "ok"
      : upper.startsWith("2WAY") ? "info"
        : upper.includes("DOWN") ? "bad"
          : "warn";
    return badge(kind, raw);
  }

  function renderReachability() {
    const report = S.state.reachability, box = $("#reachability-results");
    if (!report || !report.rows.length) { box.innerHTML = '<p class="empty">No reachability check yet. Click "Check network health".</p>'; return; }
    const names = S.inventory.map((d) => d.name);
    const byName = Object.fromEntries(report.rows.map((r) => [r.device, r]));
    const head = `<tr><th>Source</th>${names.map((n) => `<th class="c">${esc(n)}</th>`).join("")}</tr>`;
    const body = names.map((source) => {
      const row = byName[source];
      return `<tr><th>${esc(source)}</th>${names.map((target) => {
        if (source === target) return '<td class="c" style="color:var(--muted)">&mdash;</td>';
        const result = row && row.pings[target];
        return result
          ? `<td class="c"><span class="ping-pill ${result.reachable ? "pass" : "fail"}">${result.reachable ? "PASS" : "FAIL"}</span></td>`
          : '<td class="c">-</td>';
      }).join("")}</tr>`;
    }).join("");
    const neighbors = report.rows.map((row) => `<tr><td><strong>${esc(row.device)}</strong></td><td class="mono">${row.error
      ? `<span class="badge bad">${esc(row.error)}</span>` : row.ospf_neighbors.length
      ? row.ospf_neighbors.map((n) => `<div class="ospf-row"><span>Router ID <strong>${esc(n.neighbor_id)}</strong></span> ${ospfStateBadge(n.state)} <span>via <code>${esc(n.interface)}</code></span></div>`).join("")
      : '<span class="hint">No OSPF neighbors reported</span>'}</td></tr>`).join("");
    box.innerHTML = `<p class="hint">Checked ${esc(when(report.checked_at))}</p>
      <h3>ICMP target ping matrix</h3><div class="table-wrap"><table><thead>${head}</thead><tbody>${body}</tbody></table></div>
      <h3>OSPF neighbor adjacencies</h3><div class="table-wrap"><table><thead><tr><th>Router</th><th>Neighbor ID / Adjacency State / Interface</th></tr></thead><tbody>${neighbors}</tbody></table></div>`;
  }

  /* ---------------------------------------------------------- device operations */
  const CRUD_FORMS = {
    create_ospf_network: {
      help: "Advertises an IPv4 CIDR network under router ospf (auto-converts prefix to Cisco wildcard mask).",
      fields: [
        { name: "destination", label: "Network (CIDR)", placeholder: "10.0.12.0/30", value: "10.0.99.0/30" },
        { name: "area", label: "OSPF Area", type: "number", value: "0", min: "0", max: "4294967295" },
        { name: "pid", label: "Process ID", type: "number", value: "1", min: "1", max: "65535" },
      ],
    },
    create_route: {
      help: "Basic CLI: Adds one static IPv4 route using a destination prefix and next-hop address.",
      fields: [
        { name: "destination", label: "Destination network (CIDR)", placeholder: "203.0.113.0/24" },
        { name: "next_hop", label: "Next-hop IPv4 address", placeholder: "192.0.2.1" },
      ],
    },
    read_ospf_neighbors: { help: "Runs show ip ospf neighbor to verify OSPF Router IDs, adjacency states, and link interfaces.", fields: [] },
    read_ospf_interfaces: { help: "Runs show ip ospf interface brief to inspect OSPF area, cost, passive/P2P state, and neighbor counts.", fields: [] },
    read_routes: { help: "Basic CLI: Runs show ip route (displays OSPF O routes alongside connected and static routes).", fields: [] },
    read_interfaces: { help: "Basic CLI: Reads and displays show ip interface brief for each selected device.", fields: [] },
    backup: { help: "Basic CLI: Saves each selected running configuration as a timestamped .txt backup.", fields: [] },
    update_ospf_cost: {
      help: "Sets ip ospf cost on an interface to steer OSPF shortest-path selection across redundant links.",
      fields: [
        { name: "interface", label: "Interface name", value: "GigabitEthernet0/1", list: "crud-ifaces-list" },
        { name: "cost", label: "OSPF cost (1-65535)", type: "number", value: "100", min: "1", max: "65535" },
      ],
    },
    update_ospf_passive: {
      help: "Controls passive-interface under router ospf to suppress Hellos on stub/MGMT links or re-enable adjacencies.",
      fields: [
        { name: "interface", label: "Interface name", value: "GigabitEthernet0/0", list: "crud-ifaces-list" },
        { name: "mode", label: "OSPF interface mode", options: ["passive", "active"] },
        { name: "pid", label: "Process ID", type: "number", value: "1", min: "1", max: "65535" },
      ],
    },
    update_ospf_router_id: {
      help: "Updates router-id under the OSPF routing process and verifies the running configuration.",
      fields: [
        { name: "router_id", label: "OSPF Router ID (IPv4)", placeholder: "1.1.1.1" },
        { name: "pid", label: "Process ID", type: "number", value: "1", min: "1", max: "65535" },
      ],
    },
    update_description: {
      help: "Basic CLI: Changes an interface description.",
      fields: [
        { name: "interface", label: "Interface name", value: "GigabitEthernet0/1", list: "crud-ifaces-list" },
        { name: "description", label: "New description", value: "Updated by LinkWatch" },
      ],
    },
    update_state: {
      help: "Basic CLI: Changes administrative state (shutdown / no shutdown). Management interface is protected.",
      fields: [
        { name: "interface", label: "Interface name", value: "GigabitEthernet0/1", list: "crud-ifaces-list" },
        { name: "state", label: "Administrative state", options: ["up", "down"] },
      ],
    },
    delete_ospf_network: {
      help: "Removes a network statement from router ospf and saves the change. Type DELETE below to confirm.",
      fields: [
        { name: "destination", label: "Network (CIDR)", placeholder: "10.0.99.0/30" },
        { name: "area", label: "OSPF Area", type: "number", value: "0", min: "0", max: "4294967295" },
        { name: "pid", label: "Process ID", type: "number", value: "1", min: "1", max: "65535" },
      ],
    },
    delete_loopback: {
      help: "Basic CLI: Permanently removes a Loopback interface and saves the change. Type DELETE below to confirm.",
      fields: [{ name: "number", label: "Loopback number", type: "number", value: "0", min: "0", max: "2147483647" }],
    },
    delete_route: {
      help: "Basic CLI: Permanently removes the matching static route and saves the change. Type DELETE below to confirm.",
      fields: [
        { name: "destination", label: "Destination network (CIDR)", placeholder: "203.0.113.0/24" },
        { name: "next_hop", label: "Next-hop IPv4 address", placeholder: "192.0.2.1" },
      ],
    },
  };
  const CRUD_CATEGORIES = [
    {
      id: "create", label: "Create", actions: [
        { id: "create_ospf_network", title: "Advertise OSPF network", summary: "Add an IPv4 network statement to OSPF area.", button: "Advertise OSPF network" },
        { id: "create_route", title: "Add static route (CLI)", summary: "Basic CLI: Route a destination through a next hop.", button: "Add static route" },
      ],
    },
    {
      id: "read", label: "Read", actions: [
        { id: "read_ospf_neighbors", title: "Inspect OSPF neighbors", summary: "View OSPF neighbor IDs, states, and interfaces.", button: "Read OSPF neighbors" },
        { id: "read_ospf_interfaces", title: "Inspect OSPF interfaces", summary: "View OSPF area, cost, P2P/passive status.", button: "Read OSPF interfaces" },
        { id: "read_routes", title: "Inspect routing table (CLI)", summary: "Basic CLI: View OSPF, connected, and static routes.", button: "Read routing table" },
        { id: "read_interfaces", title: "Inspect interfaces (CLI)", summary: "Basic CLI: View interface addresses and link state.", button: "Read interface status" },
        { id: "backup", title: "Save configuration backup", summary: "Keep a timestamped copy of running-config.", button: "Save backup" },
      ],
    },
    {
      id: "update", label: "Update", actions: [
        { id: "update_ospf_cost", title: "Set OSPF interface cost", summary: "Tune metric to influence OSPF path selection.", button: "Update OSPF cost" },
        { id: "update_ospf_passive", title: "Set OSPF passive-interface", summary: "Suppress or enable OSPF Hellos on an interface.", button: "Update passive state" },
        { id: "update_ospf_router_id", title: "Set OSPF Router ID", summary: "Configure router-id under the OSPF process.", button: "Update Router ID" },
        { id: "update_description", title: "Change interface description (CLI)", summary: "Basic CLI: Set a label on an existing interface.", button: "Update description" },
        { id: "update_state", title: "Change interface state (CLI)", summary: "Basic CLI: Administratively shut or enable a link.", button: "Update interface state" },
      ],
    },
    {
      id: "delete", label: "Delete", actions: [
        { id: "delete_ospf_network", title: "Remove OSPF network", summary: "Withdraw a network statement from router ospf.", button: "Delete OSPF network" },
        { id: "delete_loopback", title: "Remove Loopback interface (CLI)", summary: "Basic CLI: Delete an existing Loopback interface.", button: "Delete Loopback" },
        { id: "delete_route", title: "Remove static route (CLI)", summary: "Basic CLI: Delete a matching static route.", button: "Delete static route" },
      ],
    },
  ];
  const BULK_ACTIONS = {
    loopback: { category: "create", title: "Create Loopback0 (OSPF ID)", summary: "Assign each device's inventory loopback IP.", button: "Apply Loopback0 template" },
    ntp: { category: "update", title: "Set NTP server (Template)", summary: "Point selected devices at a validated time server.", button: "Update NTP server" },
    banner: { category: "update", title: "Update login banner (Template)", summary: "Set a consistent legal warning on selected devices.", button: "Update login banner" },
    logging: { category: "update", title: "Resize log buffer (Template)", summary: "Change how much local log history is retained.", button: "Resize log buffer" },
    mgmt_description: { category: "update", title: "Label management ports (Template)", summary: "Update the description on GigabitEthernet0/0.", button: "Update management labels" },
  };
  let crudCategory = "create";

  function operationsIn(categoryId) {
    const category = CRUD_CATEGORIES.find((item) => item.id === categoryId);
    if (!category) return [];
    const templates = S.changes.filter((change) => BULK_ACTIONS[change.id] && BULK_ACTIONS[change.id].category === categoryId)
      .map((change) => ({ ...BULK_ACTIONS[change.id], id: `bulk_${change.id}`, template: change }));
    if (categoryId === "create") {
      return [category.actions[0], ...templates, ...category.actions.slice(1)];
    }
    return [...category.actions, ...templates];
  }

  function operationInfo(actionId) {
    for (const category of CRUD_CATEGORIES) {
      const action = operationsIn(category.id).find((item) => item.id === actionId);
      if (action) return { ...action, category: category.id };
    }
    return null;
  }

  function renderCrudChoices() {
    const category = CRUD_CATEGORIES.find((item) => item.id === crudCategory);
    if (!category) return;
    $("#crud-categories").innerHTML = CRUD_CATEGORIES.map((item) => `
      <button type="button" class="crud-category${item.id === crudCategory ? " active" : ""}"
        data-crud-category="${esc(item.id)}" aria-pressed="${item.id === crudCategory}">
        <span>${esc(item.label)}</span><small>${operationsIn(item.id).length}</small>
      </button>`).join("");
    $("#crud-actions").setAttribute("aria-label", `${category.label} operations`);
    $("#crud-actions").innerHTML = operationsIn(category.id).map((action) => `
      <button type="button" class="crud-action-card${$("#crud-action").value === action.id ? " selected" : ""}"
        data-crud-action-id="${esc(action.id)}" aria-pressed="${$("#crud-action").value === action.id}">
        <span class="crud-action-mark" aria-hidden="true"></span>
        <span class="crud-action-copy"><strong>${esc(action.title)}</strong><small>${esc(action.summary)}</small></span>
        <span class="crud-action-arrow" aria-hidden="true">→</span>
      </button>`).join("");
  }

  function refreshCrudInterfaceOptions() {
    const datalist = $("#crud-ifaces-list");
    if (!datalist) return;
    const seen = new Map();
    const selected = $$("#crud-devices input:checked").map((cb) => cb.value);
    const devices = selected.length ? selected : S.inventory.map((d) => d.name);
    devices.forEach((devName) => {
      const f = S.state.facts && S.state.facts[devName];
      (f && f.interfaces || []).forEach((iface) => {
        if (!seen.has(iface.name)) {
          seen.set(iface.name, iface.ip ? `${iface.ip}` : "unassigned");
        }
      });
    });
    if (!seen.size) {
      ["GigabitEthernet0/0", "GigabitEthernet0/1", "GigabitEthernet0/2", "GigabitEthernet0/3", "Loopback0"].forEach((n) => seen.set(n, ""));
    }
    datalist.innerHTML = Array.from(seen.entries())
      .map(([name, info]) => `<option value="${esc(name)}">${info ? esc(info) : ""}</option>`)
      .join("");
  }

  function renderCrudForm() {
    const action = $("#crud-action").value;
    const actionInfo = operationInfo(action);
    if (!actionInfo) return;
    const form = actionInfo.template
      ? {
        help: actionInfo.template.about,
        fields: actionInfo.template.params.map((param) => ({ ...param, value: param.default })),
      }
      : CRUD_FORMS[action];
    if (!form) return;
    refreshCrudInterfaceOptions();
    $("#crud-config-title").textContent = actionInfo.title;
    $("#crud-run").textContent = actionInfo.button;
    $("#crud-help").textContent = form.help;
    $("#crud-params").innerHTML = form.fields.map((field) => {
      const id = `crud-param-${field.name}`;
      if (field.options) {
        return `<label for="${esc(id)}">${esc(field.label)}<select id="${esc(id)}" data-param="${esc(field.name)}" required>
          ${field.options.map((option) => `<option value="${esc(option)}">${esc(option)}</option>`).join("")}</select></label>`;
      }
      return `<label for="${esc(id)}">${esc(field.label)}<input id="${esc(id)}" data-param="${esc(field.name)}"
        type="${esc(field.type || "text")}" value="${esc(field.value || "")}" placeholder="${esc(field.placeholder || "")}"
        ${field.list ? `list="${esc(field.list)}"` : ""}
        ${field.min ? `min="${esc(field.min)}"` : ""} ${field.max ? `max="${esc(field.max)}"` : ""}
        ${field.type === "number" ? 'step="1"' : ""} required autocomplete="off"></label>`;
    }).join("");
    const isDelete = action === "delete_loopback" || action === "delete_route" || action === "delete_ospf_network";
    $("#crud-confirmation").hidden = !isDelete;
    $("#crud-confirm").value = "";
    $("#crud-template-tools").hidden = false;
    $("#crud-preview-details").open = false;
    $("#crud-preview").textContent = "Preview the commands for the selected devices.";
    $("#crud-job").innerHTML = '<p class="empty crud-empty">Run an operation to see progress and per-device results here.</p>';
    $("#crud-timing").innerHTML = "";
  }
  function operationBody({ requireDeleteConfirm = true } = {}) {
    const action = $("#crud-action").value;
    const actionInfo = operationInfo(action);
    if (!actionInfo) throw new Error("Choose a valid operation.");
    const params = {};
    $$("#crud-params [data-param]").forEach((field) => { params[field.dataset.param] = field.value; });
    const devices = $$("#crud-devices input:checked").map((field) => field.value);
    if (!devices.length) throw new Error("Select at least one device.");
    if (actionInfo.template) {
      return {
        kind: "bulk",
        action: actionInfo,
        body: { change: actionInfo.template.id, params, devices },
      };
    }
    const confirmText = $("#crud-confirm").value;
    if (requireDeleteConfirm && (action === "delete_loopback" || action === "delete_route" || action === "delete_ospf_network") && confirmText !== "DELETE") {
      throw new Error("Type DELETE to confirm this persistent deletion.");
    }
    return {
      kind: "crud",
      action: actionInfo,
      body: { action, params, devices, confirm: confirmText },
    };
  }

  async function loadRollback() {
    S.rollback = await api("GET", "/api/rollback/latest");
    const btn = $("#ops-rollback"), info = $("#ops-rollback-info");
    btn.disabled = !S.rollback || S.rollback.in_progress;
    info.textContent = !S.rollback ? "Rollback becomes available after a template change."
      : `${S.rollback.change} change on ${S.rollback.devices.join(", ")}${S.rollback.in_progress ? " (rollback running)" : ""}.`;
  }

  function exportReport() {
    const generated = new Date();
    const topo = S.state.topology;
    const reach = S.state.reachability;
    const devices = S.inventory.map((d) => {
      const f = S.state.facts[d.name];
      return `<tr><td>${esc(d.name)}</td><td>${esc(d.role)}</td><td>${esc(d.host)}</td><td>${f ? (f.reachable ? "Reachable" : `Unreachable: ${esc(f.error || "")}`) : "Not checked"}</td></tr>`;
    }).join("");
    const links = topo && topo.links.length ? topo.links.map((l) =>
      `<tr><td>${esc(l.a)} ${esc(l.a_if)}</td><td>${esc(l.b)} ${esc(l.b_if)}</td><td>${esc(l.status)}</td></tr>`).join("")
      : '<tr><td colspan="3">No topology discovered</td></tr>';
    const names = S.inventory.map((d) => d.name);
    const reachability = reach ? `<table><thead><tr><th>Source</th>${names.map((n) => `<th>${esc(n)}</th>`).join("")}</tr></thead><tbody>${names.map((source) => {
      const row = reach.rows.find((r) => r.device === source);
      return `<tr><th>${esc(source)}</th>${names.map((target) => {
        if (source === target) return "<td>-</td>";
        const result = row && row.pings[target];
        return `<td>${result ? (result.reachable ? "PASS" : "FAIL") : "Not checked"}</td>`;
      }).join("")}</tr>`;
    }).join("")}</tbody></table><h3>OSPF neighbors</h3><table><thead><tr><th>Device</th><th>Neighbors / status</th></tr></thead><tbody>${reach.rows.map((r) =>
      `<tr><td>${esc(r.device)}</td><td>${r.error ? `Error: ${esc(r.error)}` : r.ospf_neighbors.length ? r.ospf_neighbors.map((n) => `${esc(n.neighbor_id)} (${esc(n.state)}) ${esc(n.interface)}`).join("<br>") : "None reported"}</td></tr>`).join("")}</tbody></table>`
      : "<p>Reachability has not been checked.</p>";
    const audit = names.map((n) => {
      const result = S.state.audit[n];
      return `<tr><td>${esc(n)}</td><td>${result && result.score !== undefined ? `${esc(result.score)}%` : "Not audited"}</td></tr>`;
    }).join("");
    const events = S.state.events.slice(0, 20).map((e) =>
      `<tr><td>${esc(when(e.time))}</td><td>${esc(eventKindLabel(e.kind))}</td><td>${esc(e.message)}</td></tr>`).join("");
    const html = `<!doctype html><html lang="en"><meta charset="utf-8"><title>LinkWatch NOC Report</title>
      <style>body{font:15px Arial,sans-serif;color:#0f172a;max-width:1000px;margin:32px auto;padding:0 20px}h1,h2{color:#0284c7}
      table{border-collapse:collapse;width:100%;margin:12px 0 24px}th,td{text-align:left;padding:7px;border:1px solid #cbd5e1}
      th{background:#f1f5f9}p{color:#475569}@media print{body{margin:0;max-width:none}}</style>
      <h1>LinkWatch network report</h1><p>Generated ${esc(generated.toLocaleString())} · Mode: ${esc(S.info.mode.toUpperCase())}</p>
      <h2>Devices</h2><table><thead><tr><th>Device</th><th>Role</th><th>Management IP</th><th>Status</th></tr></thead><tbody>${devices}</tbody></table>
      <h2>Topology links</h2><table><thead><tr><th>Endpoint A</th><th>Endpoint B</th><th>Status</th></tr></thead><tbody>${links}</tbody></table>
      <h2>Reachability</h2>${reachability}<h2>Compliance</h2>
      <table><thead><tr><th>Device</th><th>Score</th></tr></thead><tbody>${audit}</tbody></table>
      <h2>Recent activity</h2><table><thead><tr><th>Time</th><th>Type</th><th>Event</th></tr></thead><tbody>${events || '<tr><td colspan="3">No activity recorded</td></tr>'}</tbody></table>
      </html>`;
    const url = URL.createObjectURL(new Blob([html], { type: "text/html;charset=utf-8" }));
    const anchor = document.createElement("a");
    anchor.href = url; anchor.download = `linkwatch-noc-report-${generated.toISOString().slice(0, 10)}.html`;
    document.body.appendChild(anchor); anchor.click(); anchor.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  /* ---------------------------------------------------------------- backups */
  async function loadBackups() {
    S.backups = await api("GET", "/api/backups");
    const names = Object.keys(S.backups);
    $("#bk-list").innerHTML = names.length ? `<table><thead><tr><th>Device</th><th>Backups</th><th>Latest</th></tr></thead><tbody>${names.map((n) =>
      `<tr><td><strong>${esc(n)}</strong></td><td class="mono">${S.backups[n].length}</td><td class="mono">${esc(S.backups[n][0] ? stamp(S.backups[n][0].timestamp) : "-")}</td></tr>`).join("")}</tbody></table>`
      : '<p class="empty">No backups yet. Click "Back up all devices now".</p>';
    const sel = $("#bk-device"), keep = sel.value;
    sel.innerHTML = names.map((n) => `<option>${esc(n)}</option>`).join("");
    if (names.includes(keep)) sel.value = keep;
    fillBackupSelects();
  }
  function fillBackupSelects() {
    const list = S.backups[$("#bk-device").value] || [];
    const opts = list.map((b) => `<option value="${esc(b.timestamp)}">${esc(stamp(b.timestamp))}</option>`).join("");
    $("#bk-a").innerHTML = opts; $("#bk-b").innerHTML = opts;
    if (list.length > 1) { $("#bk-a").value = list[1].timestamp; $("#bk-b").value = list[0].timestamp; }
    const restore = $("#bk-restore"), keepRestore = restore.value;
    restore.innerHTML = opts;
    if (list.some((item) => item.timestamp === keepRestore)) restore.value = keepRestore;
    else if (list.length) restore.value = list[0].timestamp;
    updateBackupRestoreButton();
  }
  function updateBackupRestoreButton() {
    $("#bk-restore-btn").disabled = !$("#bk-device").value || !$("#bk-restore").value
      || $("#bk-restore-confirm").value !== "RESTORE";
  }
  async function showDiff(device, a, b) {
    const d = await api("GET", `/api/backups/diff?device=${encodeURIComponent(device)}&a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`);
    const added = d.lines.filter((l) => l.type === "add").length;
    const removed = d.lines.filter((l) => l.type === "del").length;
    const summaryBar = d.changes
      ? `<div class="diff-summary-bar"><p class="hint" style="margin:0">${d.changes} changed line(s) on <strong>${esc(d.device)}</strong></p>${badge("ok", `+${added} added`)}${badge("bad", `-${removed} removed`)}</div>`
      : '<p class="hint">No differences between the selected snapshots.</p>';
    $("#bk-diff").innerHTML = summaryBar
      + `<div class="diff">${d.lines.map((l, idx) => `<div class="diff-line ${esc(l.type)}"><span class="diff-ln">${idx + 1}</span><span class="diff-text">${esc(l.type === "add" ? "+ " : l.type === "del" ? "- " : "  ")}${esc(l.text)}</span></div>`).join("")}</div>`;
  }

  /* ------------------------------------------------------------ guided demo */
  const firstRouter = () => (S.inventory.find((d) => d.name === "R2") || S.inventory.find((d) => d.role === "router") || S.inventory[0]).name;
  let noticeCount = 1;
  const avgScore = () => { const a = Object.values(S.state.audit).filter((x) => x.score !== undefined); return a.length ? Math.round(a.reduce((s, x) => s + x.score, 0) / a.length) : 0; };
  const STEPS = [
    { title: "Discover the network", say: "Nobody drew this map. Python logged in to every device at once and asked who its neighbours are.",
      run: async (out) => { const j = await runJob("discover", {}, out); return `${j.summary.ok} of ${j.summary.devices} devices answered in ${fmtSec(j.wall_seconds)}. Open the Topology tab to see the map.`; } },
    { title: "Audit every device against policy", say: "Seven security rules, checked on every device in seconds. A person would have to read each running-config.",
      run: async (out) => { const j = await runJob("audit", {}, out); const bad = j.summary.failed ? ` ${j.summary.failed} device(s) could not be audited (see the table).` : " Open the Compliance tab to see which rules fail where.";
        return `${j.summary.ok} of ${j.summary.devices} devices audited.${j.summary.ok ? ` Average compliance: ${avgScore()}%.` : ""}${bad}`; } },
    { title: "Someone makes a careless change", say: "Drift: an engineer enables HTTP and Telnet on one device. Nothing alerts anyone.",
      run: async (out) => { await runJob("drift", { devices: [firstRouter()] }, out); return `Risky settings applied to ${firstRouter()}.`; } },
    { title: "Audit again and catch it", say: "The same audit finds the change immediately.",
      run: async (out) => { const before = S.state.audit[firstRouter()]; await runJob("audit", { devices: [firstRouter()] }, out);
        const a = S.state.audit[firstRouter()]; return `${firstRouter()} compliance is now ${a.score}%${before ? ` (was ${before.score}% before the change)` : ""}.`; } },
    { title: "Fix everything that fails", say: "One click. Every failing rule on every device is corrected, saved and re-checked.",
      run: async (out) => { const j = await runJob("remediate", {}, out); return `${j.summary.ok} of ${j.summary.devices} devices fixed and re-audited in ${fmtSec(j.wall_seconds)}.${j.summary.ok ? ` Average compliance: ${avgScore()}%.` : ""}${j.summary.failed ? ` ${j.summary.failed} device(s) failed (see the table).` : ""}`; } },
    { title: "One template, every device", say: "Same template, but each device gets its own loopback address from the inventory. Then each device is read back to prove the change is there.",
      run: async (out, extra) => { const j = await runJob("bulk", { change: "loopback", params: {} }, out); renderTiming(extra, j.summary); await loadRollback(); return `${j.summary.ok} of ${j.summary.devices} devices changed and verified.`; } },
    { title: "Back up every configuration", say: "A dated copy of every running-config, ready to compare or restore.",
      run: async (out) => { const j = await runJob("backup", {}, out); await loadBackups(); return `${j.summary.ok} configurations saved.`; } },
    { title: "Change something, then see exactly what changed", say: "Push a new banner everywhere, back up again, and compare the two copies line by line.",
      run: async (out) => { await runJob("bulk", { change: "banner", params: { text: `Maintenance notice ${noticeCount++}` } }, out);
        await loadRollback(); await runJob("backup", {}); await loadBackups(); const dev = S.inventory[0].name, list = S.backups[dev];
        $("#bk-device").value = dev; fillBackupSelects(); await showDiff(dev, list[1].timestamp, list[0].timestamp); go("backups");
        return "Opened the Backups tab with the comparison."; } },
  ];
  function renderGuide() {
    $("#guide-steps").innerHTML = STEPS.map((s, i) => `<li class="step" data-i="${i}">
      <h3>${esc(s.title)}</h3><p class="say">Say: ${esc(s.say)}</p>
      <button class="btn primary step-run" data-step="${i}">Run this step</button>
      <div class="step-result"></div><div class="step-job"></div><div class="step-extra"></div></li>`).join("");
  }

  function syncCrudDeviceHighlight() {
    $$("#crud-devices .crud-device-option").forEach((label) => {
      const cb = $("input", label);
      label.classList.toggle("is-checked", Boolean(cb && cb.checked));
    });
  }

  /* ----------------------------------------------------------------- events */
  document.addEventListener("click", (e) => {
    const demoMenu = $(".demo-menu");
    if (demoMenu && demoMenu.open && !e.target.closest(".demo-menu")) demoMenu.open = false;
    const t = e.target.closest("button, [data-node]");
    if (!t) return;
    if (t.id === "notice-close") $("#notice").hidden = true;
    else if (t.id === "theme-toggle") applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
    else if (t.id === "config-alerts-toggle") {
      showAllConfigAlerts = !showAllConfigAlerts;
      renderConfigMonitor();
    }
    else if (t.dataset.kpiGo) go(t.dataset.kpiGo);
    else if (t.dataset.kpiScroll) {
      const target = document.getElementById(t.dataset.kpiScroll);
      if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    else if (t.dataset.inspectDevice) {
      const dev = t.dataset.inspectDevice;
      go("topology");
      if (S.state.topology) showNode(dev);
    }
    else if (t.dataset.copyTarget) {
      const pre = document.getElementById(t.dataset.copyTarget);
      if (pre && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(pre.textContent).then(() => {
          const orig = t.textContent;
          t.textContent = "Copied!";
          setTimeout(() => { t.textContent = orig; }, 1400);
        }).catch(() => notify("Could not copy to clipboard.", "error"));
      }
    }
    else if (t.dataset.crudSelect) {
      const mode = t.dataset.crudSelect;
      const roleMap = Object.fromEntries(S.inventory.map((d) => [d.name, d.role]));
      $$("#crud-devices input[type='checkbox']").forEach((cb) => {
        cb.checked = mode === "all" ? true : mode === "none" ? false : roleMap[cb.value] === mode;
      });
      syncCrudDeviceHighlight();
      refreshCrudInterfaceOptions();
    }
    else if (t.dataset.nodeBackup) busy(t, async () => {
      const dev = t.dataset.nodeBackup;
      const j = await runJob("backup", { devices: [dev] });
      await loadBackups();
      notify(`${dev}: ${j.summary.ok ? "configuration backed up." : "backup failed."}`, j.summary.ok ? "success" : "error");
    });
    else if (t.dataset.nodeAudit) busy(t, async () => {
      const dev = t.dataset.nodeAudit;
      await runJob("audit", { devices: [dev] });
      const res = S.state.audit[dev];
      notify(res ? `${dev} compliance score: ${res.score}%` : `${dev} audit finished.`, "info");
    });
    else if (t.dataset.nodeOperate) {
      const dev = t.dataset.nodeOperate;
      $$("#crud-devices input[type='checkbox']").forEach((cb) => { cb.checked = cb.value === dev; });
      syncCrudDeviceHighlight();
      refreshCrudInterfaceOptions();
      go("crud");
    }
    else if (t.dataset.nodeRefreshConfig) {
      loadNodeConfig(t.dataset.nodeRefreshConfig, true);
    }
    else if (t.id === "topo-reset-layout") {
      topoNodePositions = {};
      renderTopology();
    }
    else if (t.dataset.tab) go(t.dataset.tab);
    else if (t.dataset.go) go(t.dataset.go);
    else if (t.dataset.node) {
      if (topoSuppressClick) { topoSuppressClick = false; return; }
      showNode(t.dataset.node);
    }
    else if (t.dataset.outage) busy(t, async () => { await api("POST", "/api/sim/outage", { device: t.dataset.outage }); await refreshState(); });
    else if (t.id === "sim-link-toggle") busy(t, async () => {
      const [device, interfaceName] = $("#sim-link").value.split("|");
      await api("POST", "/api/sim/link", { device, interface: interfaceName });
      await runJob("discover", {}, $("#discover-job"));
      notify("Link state refreshed from the simulated devices.", "success");
    });
    else if (t.id === "report-export") exportReport();
    else if (t.id === "ops-rollback") busy(t, async () => {
      if (!S.rollback) return;
      const ok = await confirmAction({
        title: "Rollback template change",
        message: `Restore the previous ${S.rollback.change} setting on ${S.rollback.devices.join(", ")}?`,
        confirmLabel: "Rollback change",
      });
      if (!ok) return;
      const result = await api("POST", `/api/jobs/${encodeURIComponent(S.rollback.job_id)}/rollback`, {});
      const job = await waitJob(result.job_id, $("#crud-job"));
      await loadRollback();
      notify(`${job.summary.ok} of ${job.summary.devices} devices rolled back and verified.${job.summary.failed ? ` ${job.summary.failed} failed; review the job results.` : ""}`,
        job.summary.failed ? "info" : "success");
    });
    else if (t.dataset.step !== undefined) {
      const li = t.closest(".step"), step = STEPS[Number(t.dataset.step)];
      $$(".step").forEach((item) => item.classList.toggle("current", item === li));
      busy(t, async () => {
        li.querySelector(".step-result").textContent = "";
        li.classList.add("running");
        try {
          const text = await step.run(li.querySelector(".step-job"), li.querySelector(".step-extra"));
          li.querySelector(".step-result").innerHTML = `<strong>Result:</strong> ${esc(text)}`;
          li.classList.add("done");
          t.textContent = "Run again";
        } finally {
          li.classList.remove("running");
        }
      });
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const demoMenu = $(".demo-menu");
      if (demoMenu && demoMenu.open) demoMenu.open = false;
    }
    if (e.key === "Enter" && e.target.dataset && e.target.dataset.node) showNode(e.target.dataset.node);
  });

  function wire() {
    $("#btn-discover2").addEventListener("click", (e) => busy(e.target, async () => {
      const j = await runJob("discover", {}, $("#discover-job")); notify(`Discovery finished: ${j.summary.ok} of ${j.summary.devices} devices answered.`, j.summary.failed ? "info" : "success"); }));
    $("#btn-audit").addEventListener("click", (e) => busy(e.target, async () => { await runJob("audit", {}, $("#comp-job")); }));
    $("#btn-remediate").addEventListener("click", (e) => busy(e.target, async () => {
      const ok = await confirmAction({
        title: "Remediate failing policies",
        message: "Apply the IOS security policy fixes to every device that fails, and save their running configuration?",
        confirmLabel: "Apply fixes",
      });
      if (!ok) return;
      await runJob("remediate", {}, $("#comp-job")); notify("Remediation finished and re-audited.", "success"); }));
    $("#device-filter").addEventListener("input", (e) => {
      deviceFilterText = e.target.value.trim().toLowerCase();
      renderOverview();
    });
    $("#crud-devices").addEventListener("change", () => {
      syncCrudDeviceHighlight();
      refreshCrudInterfaceOptions();
    });
    $("#btn-drift").addEventListener("click", (e) => busy(e.target, async () => {
      await runJob("drift", { devices: [$("#drift-device").value] }, $("#comp-job")); notify("Risky change applied. Run the audit to see it.", "info"); }));
    $("#crud-categories").addEventListener("click", (event) => {
      const button = event.target.closest("[data-crud-category]");
      if (!button) return;
      const category = CRUD_CATEGORIES.find((item) => item.id === button.dataset.crudCategory);
      if (!category) return;
      crudCategory = category.id;
      $("#crud-action").value = operationsIn(category.id)[0].id;
      renderCrudChoices(); renderCrudForm();
    });
    $("#crud-actions").addEventListener("click", (event) => {
      const button = event.target.closest("[data-crud-action-id]");
      if (!button) return;
      $("#crud-action").value = button.dataset.crudActionId;
      renderCrudChoices(); renderCrudForm();
    });
    $("#crud-form").addEventListener("submit", (event) => {
      event.preventDefault();
      busy($("#crud-run"), async () => {
        const operation = operationBody();
        if (operation.kind === "bulk") {
          $("#crud-timing").innerHTML = "";
          const job = await runJob("bulk", operation.body, $("#crud-job"));
          renderTiming($("#crud-timing"), job.summary);
          await loadRollback();
          notify(`${job.summary.ok} of ${job.summary.devices} devices changed and verified.${job.summary.failed
            ? ` ${job.summary.failed} failed; review the per-device results.` : ""}`,
          job.summary.failed ? "info" : "success");
          return;
        }
        const job = await runJob("crud", operation.body, $("#crud-job"));
        if (operation.body.action === "backup") await loadBackups();
        notify(`${job.summary.ok} of ${job.summary.devices} operations completed.${job.summary.failed
          ? ` ${job.summary.failed} failed; review the per-device results.` : ""}`,
        job.summary.failed ? "info" : "success");
      });
    });
    $("#crud-preview-btn").addEventListener("click", (event) => busy(event.currentTarget, async () => {
      const operation = operationBody({ requireDeleteConfirm: false });
      if (operation.kind === "bulk") {
        const result = await api("POST", "/api/changes/preview", operation.body);
        $("#crud-preview").textContent = Object.entries(result.devices)
          .map(([device, commands]) => `${device}# configure terminal\n${commands.join("\n")}\nend`).join("\n\n");
      } else {
        const result = await api("POST", "/api/crud/preview", operation.body);
        const isRead = operation.body.action.startsWith("read_") || operation.body.action === "backup";
        $("#crud-preview").textContent = Object.entries(result.devices)
          .map(([device, commands]) => isRead
            ? `${device}# ${commands.join("\n")}`
            : `${device}# configure terminal\n${commands.join("\n")}\nend`).join("\n\n");
      }
      $("#crud-preview-details").open = true;
    }));
    $("#sim-link").addEventListener("change", () => renderSimLinkControl(S.state.topology ? S.state.topology.links : []));
    $("#btn-reachability").addEventListener("click", (e) => busy(e.target, async () => {
      const job = await runJob("reachability", {}, $("#reachability-results"));
      notify(`Health check finished: ${job.summary.ok} of ${job.summary.devices} devices checked.`, job.summary.failed ? "info" : "success");
    }));
    $("#bk-run").addEventListener("click", (e) => busy(e.target, async () => { await runJob("backup", {}, $("#bk-job")); await loadBackups(); }));
    $("#bk-device").addEventListener("change", fillBackupSelects);
    $("#bk-restore-confirm").addEventListener("input", updateBackupRestoreButton);
    $("#bk-restore-btn").addEventListener("click", async (event) => {
      await busy(event.currentTarget, async () => {
        const device = $("#bk-device").value, timestamp = $("#bk-restore").value;
        if ($("#bk-restore-confirm").value !== "RESTORE") throw new Error("Type RESTORE to confirm this operation.");
        if (!device || !timestamp) throw new Error("Choose a device and a saved backup first.");
        try {
          const result = await api("POST",
            `/api/backups/${encodeURIComponent(device)}/${encodeURIComponent(timestamp)}/restore`,
            { confirm: "RESTORE" });
          const job = await waitJob(result.job_id, $("#bk-restore-job"));
          await loadBackups();
          const restored = job.devices[device];
          notify(restored && restored.status === "ok" ? `${device}: ${restored.message}.`
            : `${device}: ${restored ? restored.message : "Restore failed; check the result."}`,
          restored && restored.status === "ok" ? "success" : "error");
        } finally {
          $("#bk-restore-confirm").value = "";
        }
      });
      updateBackupRestoreButton();
    });
    $("#bk-diff-btn").addEventListener("click", (e) => busy(e.target, () => {
      if (!$("#bk-a").value || !$("#bk-b").value) throw new Error("Create at least two backups first.");
      return showDiff($("#bk-device").value, $("#bk-a").value, $("#bk-b").value); }));
    $("#sim-reset").addEventListener("click", (e) => busy(e.target, async () => {
      await api("POST", "/api/sim/reset", {}); selectedNodeId = null; S.deviceConfigs = {}; renderGuide(); renderCrudChoices(); renderCrudForm(); $$(".step-job,.step-extra,#discover-job,#comp-job,#crud-job,#crud-timing,#bk-job,#bk-diff").forEach((el) => { el.innerHTML = ""; });
      await refreshState(); await loadRollback(); await pollMonitor(); notify("Simulation reset to its starting configuration.", "success"); }));
  }

  async function init() {
    applyTheme(localStorage.getItem("netpilot-theme") || "light");
    wire();
    try {
      [S.info, S.inventory, S.rules, S.changes] = await Promise.all([api("GET", "/api/info"), api("GET", "/api/inventory"), api("GET", "/api/compliance/rules"), api("GET", "/api/changes")]);
      $("#report-export").disabled = false;
      const sim = S.info.mode === "simulation";
      const badgeEl = $("#mode-badge");
      badgeEl.textContent = sim ? "SIMULATION" : "LIVE LAB";
      badgeEl.title = sim ? "Emulated devices; no EVE-NG lab required" : "Connected to real devices in your EVE-NG lab";
      badgeEl.className = `mode ${sim ? "sim" : "live"}`; $("#sim-reset").hidden = !sim;
      $("#crud-devices").innerHTML = S.inventory.map((d) => `
        <label class="crud-device-option is-checked">
          <input type="checkbox" value="${esc(d.name)}" checked>
          <span class="crud-device-check" aria-hidden="true"></span>
          <span class="crud-device-copy"><strong>${esc(d.name)}</strong><small>${esc(d.role)}</small></span>
        </label>`).join("");
      syncCrudDeviceHighlight();
      $("#drift-device").innerHTML = S.inventory.map((d) => `<option>${esc(d.name)}</option>`).join("");
      $("#drift-device").value = firstRouter();
      renderKpis(); renderCrudChoices(); renderCrudForm(); renderGuide(); await refreshState(); await loadBackups(); await loadRollback();
      await pollMonitor();
      window.setInterval(pollMonitor, (Number(S.info.monitor_interval_seconds) || 10) * 1000);
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") pollMonitor();
      });
    } catch (e) { notify(e.message, "error"); }
  }
  document.addEventListener("DOMContentLoaded", init);
})();