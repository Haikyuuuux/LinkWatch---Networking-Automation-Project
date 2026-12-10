/* LinkWatch Front End — Minimalist Vanilla JS for Flask API + Standalone Preview */
(() => {
  "use strict";

  const hasDom = typeof document !== "undefined";
  const $ = (s, r = hasDom ? document : null) => (r ? r.querySelector(s) : null);
  const $$ = (s, r = hasDom ? document : null) => (r ? Array.from(r.querySelectorAll(s)) : []);
  const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ESC[c]);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  /* ------------------------------------------------ Pure Testable Helpers */
  function shortIfName(name) {
    return String(name || "")
      .replace(/^TenGigabitEthernet/i, "Te")
      .replace(/^GigabitEthernet/i, "Gi")
      .replace(/^FastEthernet/i, "Fa")
      .replace(/^Ethernet/i, "Et")
      .replace(/^Serial/i, "Se")
      .replace(/^Port-channel/i, "Po")
      .replace(/^Loopback/i, "Lo");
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

  function extractRoutingSection(config) {
    const lines = String(config || "").split(/\r?\n/);
    const out = [];
    let inRouter = false;
    for (const line of lines) {
      const trimmed = line.trim();
      if (/^router\s+(?:ospf|eigrp|bgp|rip|isis)\b/i.test(trimmed)) {
        if (out.length) out.push("!");
        inRouter = true;
        out.push(line);
      } else if (inRouter) {
        if (line === "!" || (line && !/^\s/.test(line))) {
          inRouter = false;
          if (/^ip\s+route\s+/i.test(trimmed)) out.push(line);
        } else {
          out.push(line);
        }
      } else if (/^ip\s+route\s+/i.test(trimmed)) {
        out.push(line);
      }
    }
    return out.join("\n");
  }

  function avoidNameplate(lx, ly, nodeCoords) {
    let x = lx;
    let y = ly;
    for (let pass = 0; pass < 4; pass += 1) {
      for (const [nx, ny] of nodeCoords) {
        const boxLeft = nx - 50;
        const boxRight = nx + 50;
        const boxTop = ny - 30;
        const boxBottom = ny + 52;
        if (x >= boxLeft && x <= boxRight && y >= boxTop && y <= boxBottom) {
          const dTop = Math.abs(y - boxTop);
          const dBottom = Math.abs(boxBottom - y);
          const dLeft = Math.abs(x - boxLeft);
          const dRight = Math.abs(boxRight - x);
          const minD = Math.min(dTop, dBottom, dLeft, dRight);
          if (minD === dTop) y = boxTop - 12;
          else if (minD === dBottom) y = boxBottom + 12;
          else if (minD === dLeft) x = boxLeft - 24;
          else x = boxRight + 24;
        }
      }
    }
    return [x, y];
  }

  function radiallyOffsetMidpoint(midX, midY, nx, ny, cx, cy, distance = 20) {
    const vx = midX - cx;
    const vy = midY - cy;
    const dot = vx * nx + vy * ny;
    const sign = dot >= 0 ? 1 : -1;
    return [midX + nx * distance * sign, midY + ny * distance * sign];
  }

  function validateIosCommands(rawCommands, mode = "auto") {
    const lines = String(rawCommands || "")
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter((l) => l && !l.startsWith("!"));

    const errors = [];
    const warnings = [];
    const showCommands = [];
    const configCommands = [];

    const isShowCmd = (cmd) => /^(show|ping|traceroute|do\s+show)\b/i.test(cmd);
    const riskyPatterns = [
      { re: /^ip\s+http\s+server\b/i, msg: "Enables cleartext HTTP management plane." },
      { re: /^no\s+service\s+password-encryption\b/i, msg: "Disables Type-7 password encryption." },
      { re: /^transport\s+input\s+.*\btelnet\b/i, msg: "Allows insecure cleartext Telnet access." },
      { re: /^shutdown\b/i, msg: "Administratively shuts down interface." },
      { re: /^erase\b|^reload\b|^write\s+erase\b/i, msg: "Disruptive system command blocked." },
    ];

    lines.forEach((cmd, idx) => {
      const lineNo = idx + 1;
      if (/^erase\b|^reload\b|^write\s+erase\b/i.test(cmd)) {
        errors.push({ line: lineNo, message: "Blocked disruptive command.", hint: `Remove "${cmd}".` });
        return;
      }
      if (mode === "show" && !isShowCmd(cmd)) {
        errors.push({ line: lineNo, message: "Only read-only show/ping commands allowed.", hint: "Switch to config mode." });
        return;
      }
      for (const rule of riskyPatterns) {
        if (rule.re.test(cmd)) {
          warnings.push({ line: lineNo, command: cmd, message: rule.msg, hint: "Review security impact before pushing." });
        }
      }
      if (isShowCmd(cmd)) showCommands.push(cmd.replace(/^do\s+/i, ""));
      else configCommands.push(cmd);
    });

    const detectedMode = configCommands.length && showCommands.length
      ? "MIXED"
      : configCommands.length
        ? "CONFIGURE"
        : "READ-ONLY";

    return {
      valid: errors.length === 0 && lines.length > 0,
      mode: detectedMode,
      commands: lines,
      configCommands,
      showCommands,
      errors,
      warnings,
    };
  }

  function diffLines(textA, textB) {
    const a = String(textA || "").split(/\r?\n/);
    const b = String(textB || "").split(/\r?\n/);
    const out = [];
    const maxLen = Math.max(a.length, b.length);
    let changes = 0;
    let i = 0;
    let j = 0;
    while (i < a.length || j < b.length) {
      if (i < a.length && j < b.length && a[i] === b[j]) {
        out.push({ type: "context", text: a[i] });
        i += 1;
        j += 1;
      } else {
        const nextBInA = j < b.length ? a.indexOf(b[j], i) : -1;
        const nextAInB = i < a.length ? b.indexOf(a[i], j) : -1;
        if (i < a.length && (nextAInB === -1 || (nextBInA !== -1 && nextBInA <= nextAInB))) {
          out.push({ type: "del", text: a[i] });
          changes += 1;
          i += 1;
        } else if (j < b.length) {
          out.push({ type: "add", text: b[j] });
          changes += 1;
          j += 1;
        }
        if (out.length > maxLen * 2 + 20) break;
      }
    }
    return { changes, lines: out };
  }

  /* --------------------------------------- Standalone Sandbox Fallback Sim */
  const COMPLIANCE_RULES = [
    { id: "ssh_v2", title: "SSH Version 2 Enabled", severity: "high", why: "Prevents fallback to vulnerable SSHv1 protocol." },
    { id: "no_http", title: "HTTP Server Disabled", severity: "high", why: "Blocks unencrypted web management access." },
    { id: "pwd_enc", title: "Service Password Encryption", severity: "medium", why: "Protects plaintext local passwords in running-config." },
    { id: "vty_ssh", title: "VTY Transport Input SSH Only", severity: "high", why: "Disallows cleartext Telnet logins on VTY lines." },
    { id: "banner", title: "Login Legal Banner Present", severity: "low", why: "Displays legal authorization notice before login." },
    { id: "ntp", title: "NTP Synchronization Configured", severity: "medium", why: "Keeps syslog and audit timestamps accurate." },
    { id: "logging", title: "Buffered Logging Enabled", severity: "low", why: "Retains local security and interface logs in RAM." },
  ];

  function createFallbackSim() {
    const nowIso = () => new Date().toISOString();
    const stampNow = (offsetSec = 0) => {
      const d = new Date(Date.now() + offsetSec * 1000);
      return d.toISOString().replace(/[-:]/g, "").slice(0, 15) + "Z";
    };

    const initialDevices = [
      { name: "R1", host: "192.168.100.11", role: "router", loopback: "10.255.0.1", model: "Cisco ISR4331", version: "17.06.04", reachable: true },
      { name: "R2", host: "192.168.100.12", role: "router", loopback: "10.255.0.2", model: "Cisco ISR4331", version: "17.06.04", reachable: true },
      { name: "R3", host: "192.168.100.13", role: "router", loopback: "10.255.0.3", model: "Cisco CSR1000v", version: "17.03.06", reachable: true },
      { name: "R4", host: "192.168.100.14", role: "router", loopback: "10.255.0.4", model: "Cisco ISR4321", version: "17.06.04", reachable: true },
      { name: "SW1", host: "192.168.100.21", role: "switch", loopback: "10.255.0.21", model: "Catalyst 2960-X", version: "15.2(7)E", reachable: true },
      { name: "SW2", host: "192.168.100.22", role: "switch", loopback: "10.255.0.22", model: "Catalyst 3650", version: "16.12.08", reachable: true },
    ];

    const initialLinks = [
      { a: "R1", a_if: "GigabitEthernet0/1", b: "R2", b_if: "GigabitEthernet0/1", status: "up" },
      { a: "R2", a_if: "GigabitEthernet0/2", b: "R3", b_if: "GigabitEthernet0/1", status: "up" },
      { a: "R3", a_if: "GigabitEthernet0/2", b: "R4", b_if: "GigabitEthernet0/1", status: "up" },
      { a: "R4", a_if: "GigabitEthernet0/2", b: "SW2", b_if: "GigabitEthernet0/1", status: "up" },
      { a: "SW2", a_if: "GigabitEthernet0/2", b: "SW1", b_if: "GigabitEthernet0/2", status: "up" },
      { a: "SW1", a_if: "GigabitEthernet0/1", b: "R1", b_if: "GigabitEthernet0/2", status: "up" },
      { a: "R1", a_if: "GigabitEthernet0/3", b: "ISP-GW", b_if: "Gi0/0", status: "up", external: true },
    ];

    const buildConfig = (d, opts = {}) => {
      const bannerText = opts.banner || "Authorized access only. All activity logged.";
      const ifaces = opts.ifaces || [];
      return [
        "!",
        `hostname ${d.name}`,
        "!",
        "service password-encryption",
        "ip ssh version 2",
        "no ip http server",
        "no ip http secure-server",
        "!",
        "interface GigabitEthernet0/0",
        " description MGMT_OOB",
        ` ip address ${d.host} 255.255.255.0`,
        " no shutdown",
        ...ifaces.flatMap((ifc) => [
          "!",
          `interface ${ifc.name}`,
          " description Link to peer",
          ifc.ip ? ` ip address ${ifc.ip} 255.255.255.252` : " no ip address",
          ifc.status === "down" ? " shutdown" : " no shutdown",
        ]),
        ...(d.loopback ? [
          "!",
          "interface Loopback0",
          " description OSPF Router ID",
          ` ip address ${d.loopback} 255.255.255.255`,
        ] : []),
        ...(d.role === "router" ? [
          "!",
          "router ospf 1",
          ` router-id ${d.loopback || d.host}`,
          " network 10.0.0.0 0.255.255.255 area 0",
        ] : []),
        "!",
        `banner motd ^${bannerText}^`,
        "logging buffered 16384",
        "ntp server 192.168.100.1",
        "!",
        "line vty 0 4",
        " login local",
        " transport input ssh",
        "!",
        "end",
      ].join("\n");
    };

    const sim = {
      inventory: [],
      links: [],
      configs: {},
      backups: {},
      audit: {},
      audit_at: null,
      reachability: null,
      events: [],
      alerts: [],
      configDevices: {},
      jobSeq: 1,
      jobs: {},
    };

    function scoreConfig(cfg) {
      const results = {
        ssh_v2: !/^no ip ssh version 2/m.test(cfg) && /^ip ssh version 2/m.test(cfg),
        no_http: !/^ip http server/m.test(cfg),
        pwd_enc: /^service password-encryption/m.test(cfg) && !/^no service password-encryption/m.test(cfg),
        vty_ssh: /^ transport input ssh$/m.test(cfg) && !/transport input.*telnet/m.test(cfg),
        banner: /^banner motd /m.test(cfg),
        ntp: /^ntp server /m.test(cfg),
        logging: /^logging buffered /m.test(cfg),
      };
      const passCount = Object.values(results).filter(Boolean).length;
      return { score: Math.round((passCount / COMPLIANCE_RULES.length) * 100), results };
    }

    function computeReachability() {
      const names = sim.inventory.map((d) => d.name);
      const rows = sim.inventory.map((src) => {
        const pings = {};
        names.forEach((dstName) => {
          if (src.name === dstName) return;
          const dst = sim.inventory.find((x) => x.name === dstName);
          pings[dstName] = { reachable: Boolean(src.reachable && dst && dst.reachable) };
        });
        const ospf_neighbors = src.role === "router" && src.reachable
          ? sim.links
            .filter((l) => !l.external && l.status === "up" && (l.a === src.name || l.b === src.name))
            .map((l) => {
              const peerName = l.a === src.name ? l.b : l.a;
              const peer = sim.inventory.find((x) => x.name === peerName);
              const ifName = l.a === src.name ? l.a_if : l.b_if;
              return peer && peer.role === "router" && peer.reachable
                ? { neighbor_id: peer.loopback || peer.host, state: "FULL/DR", interface: ifName }
                : null;
            })
            .filter(Boolean)
          : [];
        return { device: src.name, pings, ospf_neighbors, error: src.reachable ? null : "SSH connection timed out" };
      });
      return { checked_at: nowIso(), rows };
    }

    function recordConfigDrift(devName, nextCfg, summary) {
      const prevCfg = sim.configs[devName] || "";
      sim.configs[devName] = nextCfg;
      if (prevCfg !== nextCfg) {
        const d = diffLines(prevCfg, nextCfg);
        const audit = scoreConfig(nextCfg);
        const failed = COMPLIANCE_RULES.filter((r) => !audit.results[r.id]).map((r) => r.title);
        sim.configDevices[devName] = { status: "changed", last_change_at: nowIso() };
        sim.alerts.unshift({
          id: `alert-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
          device: devName,
          detected_at: nowIso(),
          summary: summary || `${d.changes} running-config line(s) updated`,
          compliance: { score: audit.score, failed },
          changes: d.lines.filter((l) => l.type !== "context").slice(0, 12),
          omitted_lines: Math.max(0, d.changes - 12),
        });
      }
    }

    function seed() {
      sim.inventory = initialDevices.map((d) => ({ ...d }));
      sim.links = initialLinks.map((l) => ({ ...l }));
      sim.configs = {};
      sim.backups = {};
      sim.audit = {};
      sim.configDevices = {};
      sim.alerts = [];
      sim.events = [
        { time: nowIso(), kind: "discover", status: "ok", message: "Initial CDP topology and SSH inventory check completed across 6 nodes." },
        { time: nowIso(), kind: "audit", status: "ok", message: "Baseline IOS hardening policy verified." },
      ];

      sim.inventory.forEach((d) => {
        const devIfs = [
          { name: "GigabitEthernet0/0", ip: d.host, status: "up", protocol: "up" },
          ...sim.links.filter((l) => l.a === d.name).map((l, idx) => ({
            name: l.a_if,
            ip: `10.0.${idx + 1}2.1`,
            status: l.status,
            protocol: l.status,
          })),
        ];
        if (d.loopback) devIfs.push({ name: "Loopback0", ip: d.loopback, status: "up", protocol: "up" });
        d.interfaces = devIfs;
        const cfg = buildConfig(d, { ifaces: devIfs.filter((x) => x.name !== "GigabitEthernet0/0" && x.name !== "Loopback0") });
        sim.configs[d.name] = cfg;
        sim.backups[d.name] = [{ timestamp: stampNow(-1800), filename: `${d.name}_baseline.txt`, content: cfg }];
        sim.configDevices[d.name] = { status: "baseline", last_change_at: null };
        sim.audit[d.name] = scoreConfig(cfg);
      });
      sim.audit_at = nowIso();
      sim.reachability = computeReachability();
    }

    function buildState() {
      const facts = {};
      const monDevices = {};
      sim.inventory.forEach((d) => {
        facts[d.name] = { reachable: d.reachable, interfaces: d.interfaces || [] };
        monDevices[d.name] = { reachable: d.reachable, message: d.reachable ? "SSH OK (14ms)" : "SSH unreachable" };
      });
      const nodes = [
        ...sim.inventory.map((d) => ({
          id: d.name,
          role: d.role,
          mgmt_ip: d.host,
          model: d.model,
          version: d.version,
          reachable: d.reachable,
          external: false,
        })),
        { id: "ISP-GW", role: "router", mgmt_ip: "203.0.113.1", model: "External Peering", version: "-", reachable: true, external: true },
      ];
      return {
        facts,
        topology: { nodes, links: sim.links.map((l) => ({ ...l })) },
        audit: sim.audit,
        audit_at: sim.audit_at,
        reachability: sim.reachability,
        monitor: { checked_at: nowIso(), devices: monDevices, all_reachable: sim.inventory.every((d) => d.reachable) },
        config_monitor: {
          enabled: true,
          status: "ok",
          interval_seconds: 15,
          checked_at: nowIso(),
          last_error: null,
          devices: sim.configDevices,
          alerts: sim.alerts,
        },
        events: sim.events,
        sim_up: true,
      };
    }

    seed();

    return async function localApi(method, url, body = {}) {
      if (method === "GET" && url === "/api/info") {
        return { mode: "sandbox", monitor_interval_seconds: 15, config_monitor_interval_seconds: 15 };
      }
      if (method === "GET" && url === "/api/inventory") {
        return sim.inventory.map(({ name, host, role, loopback }) => ({ name, host, role, loopback }));
      }
      if (method === "POST" && url === "/api/inventory") {
        const name = String(body.name || "").trim();
        if (!name || sim.inventory.some((d) => d.name === name)) throw new Error("Device name is empty or already exists.");
        const dev = {
          name,
          host: body.host || "192.168.100.99",
          role: body.role || "router",
          loopback: body.loopback || "",
          model: body.role === "switch" ? "Catalyst 2960-X" : "Cisco ISR4331",
          version: "17.06.04",
          reachable: true,
          interfaces: [{ name: "GigabitEthernet0/0", ip: body.host, status: "up", protocol: "up" }],
        };
        sim.inventory.push(dev);
        const cfg = buildConfig(dev);
        sim.configs[name] = cfg;
        sim.backups[name] = [{ timestamp: stampNow(), filename: `${name}_init.txt`, content: cfg }];
        sim.audit[name] = scoreConfig(cfg);
        sim.events.unshift({ time: nowIso(), kind: "inventory", status: "ok", message: `Added device ${name} (${dev.host}).` });
        return dev;
      }
      if (method === "PUT" && url.startsWith("/api/inventory/")) {
        const orig = decodeURIComponent(url.replace("/api/inventory/", ""));
        const idx = sim.inventory.findIndex((d) => d.name === orig);
        if (idx === -1) throw new Error(`Device ${orig} not found.`);
        const cur = sim.inventory[idx];
        const nextName = String(body.name || orig).trim();
        Object.assign(cur, { name: nextName, host: body.host || cur.host, role: body.role || cur.role, loopback: body.loopback ?? cur.loopback });
        if (nextName !== orig) {
          sim.configs[nextName] = sim.configs[orig]; delete sim.configs[orig];
          sim.backups[nextName] = sim.backups[orig] || []; delete sim.backups[orig];
          sim.audit[nextName] = sim.audit[orig]; delete sim.audit[orig];
          sim.links.forEach((l) => { if (l.a === orig) l.a = nextName; if (l.b === orig) l.b = nextName; });
        }
        sim.events.unshift({ time: nowIso(), kind: "inventory", status: "ok", message: `Updated ${nextName}.` });
        return cur;
      }
      if (method === "DELETE" && url.startsWith("/api/inventory/")) {
        const name = decodeURIComponent(url.replace("/api/inventory/", ""));
        sim.inventory = sim.inventory.filter((d) => d.name !== name);
        sim.links = sim.links.filter((l) => l.a !== name && l.b !== name);
        delete sim.configs[name];
        delete sim.audit[name];
        sim.events.unshift({ time: nowIso(), kind: "inventory", status: "ok", message: `Deleted ${name}.` });
        return { deleted: name };
      }
      if (method === "GET" && url === "/api/compliance/rules") return COMPLIANCE_RULES;
      if (method === "GET" && url === "/api/state") return buildState();
      if (method === "GET" && url === "/api/monitor") {
        const devices = {};
        sim.inventory.forEach((d) => { devices[d.name] = { reachable: d.reachable, message: d.reachable ? "SSH OK" : "Offline" }; });
        return { checked_at: nowIso(), devices, discovery_job_id: null };
      }
      if (method === "GET" && url.startsWith("/api/devices/") && url.endsWith("/config")) {
        const id = decodeURIComponent(url.slice("/api/devices/".length, -"/config".length));
        return { device: id, config: sim.configs[id] || `! No config available for ${id}` };
      }
      if (method === "POST" && url === "/api/cli/validate") {
        return validateIosCommands(body.commands, body.mode || "auto");
      }
      if (method === "GET" && url === "/api/backups") {
        const out = {};
        sim.inventory.forEach((d) => {
          out[d.name] = (sim.backups[d.name] || []).map(({ timestamp, filename }) => ({ timestamp, filename }));
        });
        return out;
      }
      if (method === "GET" && url.startsWith("/api/backups/diff")) {
        const q = new URLSearchParams(url.split("?")[1] || "");
        const dev = q.get("device"), a = q.get("a"), b = q.get("b");
        const list = sim.backups[dev] || [];
        const sa = list.find((x) => x.timestamp === a);
        const sb = list.find((x) => x.timestamp === b);
        const d = diffLines(sa ? sa.content : "", sb ? sb.content : "");
        return { device: dev, changes: d.changes, lines: d.lines };
      }
      if (method === "POST" && url.startsWith("/api/backups/") && url.endsWith("/restore")) {
        const parts = url.split("/");
        const dev = decodeURIComponent(parts[3]);
        const ts = decodeURIComponent(parts[4]);
        const snap = (sim.backups[dev] || []).find((x) => x.timestamp === ts);
        if (!snap) throw new Error("Backup snapshot not found.");
        recordConfigDrift(dev, snap.content, `Restored snapshot ${ts}`);
        sim.audit[dev] = scoreConfig(snap.content);
        const jobId = `job-${sim.jobSeq++}`;
        sim.jobs[jobId] = {
          id: jobId,
          kind: "backup_restore",
          status: "ok",
          wall_seconds: 0.4,
          summary: { ok: 1, failed: 0, devices: 1 },
          devices: { [dev]: { status: "ok", duration: 0.4, message: `Restored ${snap.filename}` } },
        };
        sim.events.unshift({ time: nowIso(), kind: "backup_restore", status: "ok", message: `Restored ${dev} to ${ts}.` });
        return { job_id: jobId };
      }
      if (method === "POST" && url === "/api/sim/link") {
        const link = sim.links.find((l) => (l.a === body.device && l.a_if === body.interface) || (l.b === body.device && l.b_if === body.interface));
        if (link) {
          link.status = link.status === "down" ? "up" : "down";
          const d = sim.inventory.find((x) => x.name === body.device);
          const ifObj = d && d.interfaces.find((x) => x.name === body.interface);
          if (ifObj) { ifObj.status = link.status; ifObj.protocol = link.status; }
          sim.events.unshift({ time: nowIso(), kind: "sim_link", status: link.status === "up" ? "ok" : "warn", message: `Simulated ${body.device} ${body.interface} -> ${link.status.toUpperCase()}.` });
        }
        return { ok: true };
      }
      if (method === "POST" && url === "/api/sim/reset") {
        seed();
        return { reset: true };
      }
      if (method === "POST" && url.startsWith("/api/jobs/")) {
        const kind = url.replace("/api/jobs/", "");
        const targets = (body.devices && body.devices.length) ? body.devices : sim.inventory.map((d) => d.name);
        const jobId = `job-${sim.jobSeq++}`;
        const devicesRes = {};
        let okCount = 0;

        targets.forEach((name) => {
          const d = sim.inventory.find((x) => x.name === name);
          if (!d || !d.reachable) {
            devicesRes[name] = { status: "failed", duration: 0.2, message: "Unreachable via SSH" };
            return;
          }
          okCount += 1;
          if (kind === "discover") {
            devicesRes[name] = { status: "ok", duration: 0.18, message: `${(d.interfaces || []).length} interfaces, CDP neighbors learned` };
          } else if (kind === "audit") {
            const res = scoreConfig(sim.configs[name] || "");
            sim.audit[name] = res;
            sim.audit_at = nowIso();
            devicesRes[name] = { status: "ok", duration: 0.14, message: `Compliance ${res.score}%` };
          } else if (kind === "remediate") {
            const cur = sim.configs[name] || buildConfig(d);
            const fixed = cur
              .replace(/^no service password-encryption/m, "service password-encryption")
              .replace(/^no ip ssh version 2/m, "ip ssh version 2")
              .replace(/^ip http server/gm, "no ip http server")
              .replace(/^ transport input .*$/m, " transport input ssh");
            recordConfigDrift(name, fixed, "Remediated IOS security baseline");
            sim.audit[name] = scoreConfig(fixed);
            sim.audit_at = nowIso();
            devicesRes[name] = { status: "ok", duration: 0.24, message: `Fixed & verified (${sim.audit[name].score}%)` };
          } else if (kind === "backup") {
            const ts = stampNow(sim.jobSeq);
            const fn = `${name}_${ts}.txt`;
            (sim.backups[name] ||= []).unshift({ timestamp: ts, filename: fn, content: sim.configs[name] || "" });
            devicesRes[name] = { status: "ok", duration: 0.12, message: "Snapshot archived", result: { filename: fn } };
          } else if (kind === "reachability") {
            sim.reachability = computeReachability();
            devicesRes[name] = { status: "ok", duration: 0.22, message: "ICMP & OSPF peers verified" };
          } else {
            const val = validateIosCommands(body.commands || "", "auto");
            const outLines = [];
            if (val.configCommands.length) {
              let nextCfg = sim.configs[name] || "";
              val.configCommands.forEach((cmd) => {
                if (/^ip\s+http\s+server$/i.test(cmd)) {
                  nextCfg = nextCfg.replace(/^no ip http server$/m, "ip http server");
                  if (!/^ip http server$/m.test(nextCfg)) nextCfg = nextCfg.replace(/\nend$/, "\nip http server\nend");
                } else {
                  nextCfg = nextCfg.replace(/\nend$/, `\n!\n${cmd}\nend`);
                }
              });
              recordConfigDrift(name, nextCfg, `CLI: ${val.configCommands[0]}`);
              sim.audit[name] = scoreConfig(nextCfg);
              outLines.push(`${name}# configure terminal\n${val.configCommands.map((c) => `${name}(config)# ${c}`).join("\n")}\n${name}# write memory\n[OK]`);
            }
            val.showCommands.forEach((sc) => {
              if (/interface\s+brief/i.test(sc)) {
                outLines.push(`${name}# ${sc}\nInterface              IP-Address      OK? Method Status                Protocol\n` +
                  (d.interfaces || []).map((i) => `${i.name.padEnd(23)}${String(i.ip || "unassigned").padEnd(16)}YES NVRAM  ${i.status.padEnd(22)}${i.protocol}`).join("\n"));
              } else if (/ospf\s+neighbor/i.test(sc)) {
                const row = (computeReachability().rows || []).find((r) => r.device === name);
                const nbrs = row && row.ospf_neighbors.length
                  ? row.ospf_neighbors.map((n) => `${n.neighbor_id.padEnd(16)}1   ${n.state.padEnd(12)}00:00:34  ${n.interface}`).join("\n")
                  : "No OSPF neighbors on this node.";
                outLines.push(`${name}# ${sc}\nNeighbor ID     Pri State       Dead Time Interface\n${nbrs}`);
              } else {
                outLines.push(`${name}# ${sc}\nCommand executed cleanly on ${name}.`);
              }
            });
            devicesRes[name] = {
              status: "ok",
              duration: 0.19,
              message: `${val.commands.length} command(s) executed`,
              result: { output: outLines.join("\n\n") },
            };
          }
        });

        sim.events.unshift({
          time: nowIso(),
          kind,
          status: okCount === targets.length ? "ok" : "warn",
          message: `Completed ${kind} across ${okCount}/${targets.length} device(s).`,
        });

        sim.jobs[jobId] = {
          id: jobId,
          kind,
          meta: kind.startsWith("manual") ? { action: "read_cli" } : {},
          status: "ok",
          wall_seconds: 0.42,
          summary: { ok: okCount, failed: targets.length - okCount, devices: targets.length },
          devices: devicesRes,
        };
        return { job_id: jobId };
      }
      if (method === "GET" && url.startsWith("/api/jobs/")) {
        const jobId = decodeURIComponent(url.replace("/api/jobs/", ""));
        const job = sim.jobs[jobId];
        if (!job) throw new Error(`Job ${jobId} not found.`);
        return job;
      }
      throw new Error(`Unsupported endpoint in sandbox mode: ${method} ${url}`);
    };
  }

  /* ---------------------------------------------- Precision Cursor Engine */
  function initCursorEffects() {
    if (!hasDom || !window.matchMedia) return;
    const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)").matches;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (!finePointer || reducedMotion) return;

    const ring = $("#cursor-ring");
    const aura = $("#cursor-aura");
    if (!ring || !aura) return;

    const INTERACTIVE_SELECTOR = "button, a, summary, [role='button'], .node, label.crud-device-option, .kpi-interactive";
    const TEXT_INPUT_SELECTOR = "input, textarea, select";

    let targetX = -200;
    let targetY = -200;
    let ringX = -200;
    let ringY = -200;
    let auraX = -200;
    let auraY = -200;
    let active = false;
    let rafId = null;

    const tick = () => {
      ringX += (targetX - ringX) * 0.2;
      ringY += (targetY - ringY) * 0.2;
      auraX += (targetX - auraX) * 0.09;
      auraY += (targetY - auraY) * 0.09;

      ring.style.transform = `translate3d(${ringX.toFixed(1)}px, ${ringY.toFixed(1)}px, 0)`;
      aura.style.transform = `translate3d(${auraX.toFixed(1)}px, ${auraY.toFixed(1)}px, 0)`;

      const settled = Math.hypot(targetX - ringX, targetY - ringY) < 0.2
        && Math.hypot(targetX - auraX, targetY - auraY) < 0.35;
      if (settled) {
        rafId = null;
      } else {
        rafId = window.requestAnimationFrame(tick);
      }
    };

    const schedule = () => {
      if (!rafId) rafId = window.requestAnimationFrame(tick);
    };

    document.addEventListener("pointermove", (e) => {
      if (e.pointerType && e.pointerType !== "mouse" && e.pointerType !== "pen") return;
      targetX = e.clientX;
      targetY = e.clientY;

      if (!active) {
        active = true;
        ringX = targetX;
        ringY = targetY;
        auraX = targetX;
        auraY = targetY;
        ring.classList.add("is-active");
        aura.classList.add("is-active");
      }

      ring.classList.remove("is-hidden");
      aura.classList.remove("is-hidden");

      const el = e.target;
      const onText = Boolean(el && el.closest && el.closest(TEXT_INPUT_SELECTOR));
      const onInteractive = !onText && Boolean(el && el.closest && el.closest(INTERACTIVE_SELECTOR));
      ring.classList.toggle("is-hidden", onText);
      ring.classList.toggle("is-hover", onInteractive);

      const spot = el && el.closest ? el.closest(".spotlight") : null;
      if (spot) {
        const rect = spot.getBoundingClientRect();
        spot.style.setProperty("--mx", `${(e.clientX - rect.left).toFixed(1)}px`);
        spot.style.setProperty("--my", `${(e.clientY - rect.top).toFixed(1)}px`);
      }

      schedule();
    }, { passive: true });

    document.addEventListener("pointerdown", () => {
      if (active) ring.classList.add("is-pressed");
    }, { passive: true });

    document.addEventListener("pointerup", () => {
      ring.classList.remove("is-pressed");
    }, { passive: true });

    document.addEventListener("mouseleave", () => {
      ring.classList.add("is-hidden");
      aura.classList.add("is-hidden");
    });

    window.addEventListener("blur", () => {
      ring.classList.add("is-hidden");
      aura.classList.add("is-hidden");
    });
  }

  /* ---------------------------------------------- Application State & UI */
  const TAB_TITLES = {
    overview: "Devices",
    topology: "Map",
    compliance: "Security",
    crud: "Configure",
    backups: "Backups",
  };

  const S = {
    info: null,
    inventory: [],
    state: {
      facts: {},
      topology: null,
      audit: {},
      reachability: null,
      monitor: { checked_at: null, devices: {}, all_reachable: false },
      config_monitor: { enabled: false, status: "stopped", devices: {}, alerts: [] },
      events: [],
      sim_up: null,
    },
    rules: [],
    backups: {},
    deviceConfigs: {},
  };

  let usingLocalFallback = false;
  let localApiFn = null;
  let monitorBusy = false;
  let monitoredDiscoveryJob = null;
  let knownConfigAlerts = null;
  let showAllConfigAlerts = false;
  let selectedNodeId = null;
  let topoNodePositions = {};
  let topoSuppressClick = false;
  let deviceFilterText = "";
  const CONFIG_ALERTS_PREVIEW_COUNT = 3;

  function applyTheme(theme) {
    if (!hasDom) return;
    document.documentElement.dataset.theme = theme;
    const isDark = theme === "dark";
    const moon = $(".icon-moon");
    const sun = $(".icon-sun");
    if (moon) moon.hidden = isDark;
    if (sun) sun.hidden = !isDark;
    try { localStorage.setItem("netpilot-theme", theme); } catch (_) {}
    if (S.state.topology) renderTopology();
  }

  function applySidebarCollapsed(collapsed) {
    if (!hasDom) return;
    document.body.classList.toggle("sidebar-collapsed", collapsed);
    const btn = $("#sidebar-collapse-btn");
    if (btn) {
      btn.setAttribute("aria-expanded", String(!collapsed));
      btn.setAttribute("aria-label", collapsed ? "Expand sidebar" : "Collapse sidebar");
      btn.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
    }
    try { localStorage.setItem("linkwatch-sidebar-collapsed", String(collapsed)); } catch (_) {}
  }

  function setMobileDrawer(open) {
    if (!hasDom) return;
    document.body.classList.toggle("sidebar-open", open);
    const backdrop = $("#sidebar-backdrop");
    const openBtn = $("#sidebar-mobile-open");
    if (backdrop) backdrop.hidden = !open;
    if (openBtn) openBtn.setAttribute("aria-expanded", String(open));
  }

  async function api(method, url, body) {
    if (usingLocalFallback && localApiFn) {
      return localApiFn(method, url, body);
    }
    const opt = { method, headers: {} };
    if (body !== undefined) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(url, opt);
    } catch (_) {
      throw new Error("Cannot reach the LinkWatch server. Is it still running?");
    }
    let payload = null;
    try {
      payload = await res.json();
    } catch (_) {
      /* not JSON */
    }
    if (!res.ok || !payload || payload.ok === false) {
      throw new Error((payload && payload.error) || `Request failed (HTTP ${res.status}).`);
    }
    return payload.data;
  }

  let noticeTimer;
  function notify(msg, kind = "info") {
    const box = $("#notice");
    if (!box) return;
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
    if (!dlg || typeof dlg.showModal !== "function") return Promise.resolve(true);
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
      btn.setAttribute("aria-busy", "true");
    }
    try {
      return await task();
    } catch (e) {
      notify(e.message, "error");
      return undefined;
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.removeAttribute("aria-busy");
      }
    }
  }

  const when = (iso) => (iso ? new Date(iso).toLocaleTimeString() : "-");
  const stamp = (ts) => {
    const m = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/.exec(ts);
    return m ? new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]), Number(m[6]))).toLocaleString() : ts;
  };
  const scoreClass = (n) => (n >= 90 ? "ok" : n >= 60 ? "warn" : "bad");
  const badge = (kind, text) => `<span class="badge ${kind}">${esc(text)}</span>`;
  const STATUS = { queued: ["muted", "waiting"], running: ["run", "running"], ok: ["ok", "done"], failed: ["bad", "failed"] };
  const eventKindLabel = (kind) => ({ manual_cli: "CLI", backup_restore: "restore", sim_link: "link" })[kind] || kind;

  function go(tab) {
    if (!TAB_TITLES[tab]) return;
    $$(".tab").forEach((s) => { s.hidden = s.id !== `tab-${tab}`; });
    $$(".sidebar-nav .nav-item").forEach((b) => {
      const active = b.dataset.tab === tab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    const crumb = $("#topbar-section");
    if (crumb) crumb.textContent = TAB_TITLES[tab];
    setMobileDrawer(false);
    window.scrollTo({ top: 0, behavior: "auto" });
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
    const autoOpenOutput = Boolean(typeof job.kind === "string" && job.kind.startsWith("manual"));
    const rows = Object.entries(job.devices).map(([name, e]) => {
      const [k, t] = STATUS[e.status] || STATUS.queued;
      const outId = e.result && e.result.output ? `job-out-${++jobOutputSeq}` : "";
      const output = e.result && e.result.output
        ? `<details class="crud-output"${autoOpenOutput ? " open" : ""}><summary>Show IOS CLI output</summary>
            <div class="terminal-wrap">
              <div class="terminal-bar">
                <div class="dots" aria-hidden="true"><span></span><span></span><span></span></div>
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

  async function refreshState() {
    S.state = await api("GET", "/api/state");
    renderKpis();
    renderOverview();
    renderTopology();
    renderCompliance();
    renderReachability();
    renderConfigMonitor();
  }

  /* --------------------------------------------------------------- KPIs */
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
        $("#kpi-links-sub").textContent = downLinks ? `${downLinks} link(s) down` : "CDP links active";
        setKpiCardState("#kpi-card-links", downLinks ? "bad" : topo.links.length ? "ok" : "");
      } else {
        $("#kpi-links").textContent = "--";
        $("#kpi-links-sub").textContent = "Run topology discovery";
        setKpiCardState("#kpi-card-links", "");
      }
    }

    const reach = S.state.reachability;
    if ($("#kpi-ospf")) {
      if (reach && Array.isArray(reach.rows) && reach.rows.length) {
        const peers = reach.rows.flatMap((r) => {
          if (Array.isArray(r.routing_neighbors)) return r.routing_neighbors;
          return (r.ospf_neighbors || []).map((n) => ({
            protocol: "OSPF",
            ...n,
            healthy: String(n.state || "").toUpperCase().startsWith("FULL"),
          }));
        });
        const activeProtos = [...new Set(reach.rows.flatMap((r) => (r.protocols || []).map((p) => p.toUpperCase())))];
        const staticCount = reach.rows.reduce((sum, r) => sum + ((r.route_summary && r.route_summary.static) || 0), 0);
        if (peers.length) {
          const healthyCount = peers.filter((p) => p.healthy !== undefined
            ? Boolean(p.healthy)
            : /^(FULL|UP|ESTABLISHED|ACTIVE)/i.test(String(p.state || ""))).length;
          const protoText = activeProtos.filter((p) => p !== "STATIC").join("/") || "Routing";
          $("#kpi-ospf").textContent = `${healthyCount}/${peers.length}`;
          $("#kpi-ospf-sub").textContent = `${protoText} peers up`;
          setKpiCardState("#kpi-card-ospf", healthyCount === peers.length ? "ok" : "warn");
        } else if (staticCount > 0 || activeProtos.includes("STATIC")) {
          $("#kpi-ospf").textContent = "Static";
          $("#kpi-ospf-sub").textContent = staticCount ? `${staticCount} static route(s)` : "Static routing active";
          setKpiCardState("#kpi-card-ospf", "ok");
        } else if (activeProtos.length) {
          $("#kpi-ospf").textContent = "0/0";
          $("#kpi-ospf-sub").textContent = `${activeProtos.join("/")} · 0 peers`;
          setKpiCardState("#kpi-card-ospf", "warn");
        } else {
          $("#kpi-ospf").textContent = "Direct";
          $("#kpi-ospf-sub").textContent = "Connected / L2 only";
          setKpiCardState("#kpi-card-ospf", "ok");
        }
      } else {
        $("#kpi-ospf").textContent = "--";
        $("#kpi-ospf-sub").textContent = "Run ping check";
        setKpiCardState("#kpi-card-ospf", "");
      }
    }

    const names = S.inventory.map((d) => d.name);
    const audited = names.filter((n) => S.state.audit[n] && S.state.audit[n].score !== undefined);
    if ($("#kpi-compliance")) {
      if (audited.length) {
        const avg = Math.round(audited.reduce((sum, n) => sum + S.state.audit[n].score, 0) / audited.length);
        $("#kpi-compliance").textContent = `${avg}%`;
        $("#kpi-compliance-sub").textContent = `${audited.length}/${total} audited`;
        setKpiCardState("#kpi-card-compliance", scoreClass(avg));
      } else {
        $("#kpi-compliance").textContent = "--";
        $("#kpi-compliance-sub").textContent = "Run security audit";
        setKpiCardState("#kpi-card-compliance", "");
      }
    }

    const alerts = (S.state.config_monitor && S.state.config_monitor.alerts) || [];
    if ($("#kpi-alerts")) {
      $("#kpi-alerts").textContent = String(alerts.length);
      $("#kpi-alerts-sub").textContent = alerts.length ? `Latest on ${alerts[0].device}` : "No config drift";
      setKpiCardState("#kpi-card-alerts", alerts.length ? "warn" : "ok");
    }
  }

  /* --------------------------------------------------------------- Overview */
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
          : config.status === "baseline" ? "Baseline"
            : configMonitor.enabled ? "Watching" : "Waiting";
      const configKind = config.status === "error" ? "bad"
        : hasChange ? "warn"
          : configMonitor.enabled ? "ok" : "muted";
      const lastChange = config.last_change_at ? when(config.last_change_at) : "—";
      const searchHaystack = `${d.name} ${d.role} ${d.host} ${reachText} ${configText}`.toLowerCase();
      if (deviceFilterText && !searchHaystack.includes(deviceFilterText)) return "";
      const reachTitle = probe && probe.message ? ` title="${esc(probe.message)}"` : "";
      const configTitle = config.error ? ` title="${esc(config.error)}"` : "";
      return `<tr>
        <td>
          <button type="button" class="device-jump-link" data-inspect-device="${esc(d.name)}" title="Inspect ${esc(d.name)} in Map">${esc(d.name)}</button>
          <span class="meta-sep" aria-hidden="true">·</span>
          <span class="device-role-text">${esc(d.role)}</span>
        </td>
        <td class="mono">${esc(d.host)}</td>
        <td${reachTitle}>${badge(reachKind, reachText)}</td>
        <td${configTitle}>${badge(configKind, configText)}</td>
        <td class="mono">${esc(lastChange)}</td>
        <td class="actions">
          <button type="button" class="btn small" data-edit-device="${esc(d.name)}" aria-label="Edit ${esc(d.name)}">Edit</button>
          <button type="button" class="btn small danger-outline" data-delete-device="${esc(d.name)}" aria-label="Delete ${esc(d.name)}">Delete</button>
        </td>
      </tr>`;
    }).join("");
    $("#devices").innerHTML = rows
      ? `<table><thead><tr><th>Device</th><th>IP Address</th><th>Status</th><th>Config</th><th>Last Change</th><th>Actions</th></tr></thead><tbody>${rows}</tbody></table>`
      : S.inventory.length
        ? '<p class="empty">No devices match your search.</p>'
        : '<p class="empty">No devices configured.</p>';

    $("#events").innerHTML = S.state.events.length
      ? `<div class="table-wrap"><table><tbody>${S.state.events.slice(0, 12).map((e) => `<tr><td class="mono" style="width:110px">${esc(when(e.time))}</td><td style="width:120px">${badge(e.status === "ok" ? "ok" : "warn", eventKindLabel(e.kind))}</td><td>${esc(e.message)}</td></tr>`).join("")}</tbody></table></div>`
      : '<p class="empty">No recent events.</p>';
  }

  function renderConfigMonitor() {
    const state = S.state.config_monitor || {};
    const status = $("#config-monitor-status");
    const checked = state.checked_at ? when(state.checked_at) : "not checked yet";
    const descriptions = {
      ok: "Watching",
      degraded: "Partial check",
      error: "Monitor error",
      stopped: "Stopped",
    };
    if (status) {
      status.textContent = `${descriptions[state.status] || "Starting"} · every ${state.interval_seconds || (S.info && S.info.config_monitor_interval_seconds) || 60}s · ${checked}${state.last_error ? ` · ${state.last_error}` : ""}`;
    }

    const alerts = state.alerts || [];
    const alertCount = $("#config-alert-count");
    if (alertCount) {
      alertCount.textContent = String(alerts.length);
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
      : `View all ${alerts.length}`;
    alertsToggle.setAttribute("aria-expanded", String(showAllConfigAlerts));

    $("#config-alerts").innerHTML = alerts.length
      ? alerts.slice(0, showAllConfigAlerts ? alerts.length : CONFIG_ALERTS_PREVIEW_COUNT).map((alert) => {
        const failed = alert.compliance ? alert.compliance.failed : [];
        const diff = (alert.changes || []).map((line) => {
          const prefix = line.type === "add" ? "+" : line.type === "del" ? "-" : line.type === "context" ? " " : "";
          return `<span class="${esc(line.type)}">${esc(prefix + line.text)}</span>`;
        }).join("\n");
        return `<article class="config-alert">
          <div class="config-alert-head"><strong>${esc(alert.device)}</strong>
            ${badge(failed.length ? "bad" : "warn", failed.length ? `${failed.length} policy issue(s)` : "drift detected")}</div>
          <p class="hint">${esc(when(alert.detected_at))} · ${esc(alert.summary)}</p>
          ${failed.length ? `<p class="hint">Findings: ${failed.map(esc).join(", ")}</p>` : ""}
          <details><summary>View diff</summary><pre class="config-alert-diff">${diff || "No displayable lines."}</pre>
            ${alert.omitted_lines ? `<p class="hint">${esc(alert.omitted_lines)} more line(s) omitted.</p>` : ""}</details>
        </article>`;
      }).join("")
      : '<p class="empty">No configuration drift detected.</p>';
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
      notify(`Automatic discovery unavailable: ${e.message}`, "error");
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
      $("#monitor-status").textContent = `${reachable}/${devices.length} reachable via SSH · checked ${checked}`;
      if (result.discovery_job_id) watchAutomaticDiscovery(result.discovery_job_id);
    } catch (e) {
      $("#monitor-status").textContent = `Monitoring unavailable: ${e.message}`;
    } finally {
      monitorBusy = false;
    }
  }

  /* ------------------------------------------- Interactive SVG Topology Map */
  function highlightTopologyFocus(focusId) {
    const svg = $("#topo svg");
    if (!svg) return;
    const links = $$(".pt-link", svg);
    const nodes = $$(".node", svg);
    if (!focusId) {
      links.forEach((el) => el.classList.remove("is-dimmed"));
      nodes.forEach((el) => el.classList.remove("is-dimmed"));
      return;
    }
    const connected = new Set([focusId]);
    links.forEach((el) => {
      const match = el.dataset.a === focusId || el.dataset.b === focusId;
      el.classList.toggle("is-dimmed", !match);
      if (match) {
        connected.add(el.dataset.a);
        connected.add(el.dataset.b);
      }
    });
    nodes.forEach((el) => el.classList.toggle("is-dimmed", !connected.has(el.dataset.node)));
  }

  function ptRouterSvg(x, y, reachable) {
    const body = reachable ? "#0369a1" : "#64748b";
    const top = reachable ? "#0ea5e9" : "#94a3b8";
    const stroke = "#e0f2fe";
    return `<g class="pt-device-group" transform="translate(${x}, ${y})">
      <ellipse cx="0" cy="14" rx="27" ry="11" fill="rgba(15,23,42,0.16)"/>
      <path d="M-26,-5 L-26,11 A26,11 0 0,0 26,11 L26,-5 Z" fill="${body}" stroke="#082f49" stroke-width="1.2"/>
      <ellipse cx="0" cy="-5" rx="26" ry="11" fill="${top}" stroke="#082f49" stroke-width="1.2"/>
      <path d="M-11,-9 L-4,-6 M-11,-6 L-4,-9 M4,-9 L11,-6 M4,-6 L11,-9" stroke="${stroke}" stroke-width="1.7" stroke-linecap="round"/>
      <path d="M-14,-2 L-6,1 M6,-2 L14,1 M-6,-11 L-12,-14 M6,-11 L12,-14" stroke="${stroke}" stroke-width="1.4" stroke-linecap="round" opacity="0.85"/>
    </g>`;
  }

  function ptSwitchSvg(x, y, reachable) {
    const top = reachable ? "#0284c7" : "#94a3b8";
    const front = reachable ? "#0f172a" : "#475569";
    const side = reachable ? "#0369a1" : "#64748b";
    return `<g class="pt-device-group" transform="translate(${x}, ${y})">
      <polygon points="-26,14 14,14 26,5 -14,5" fill="rgba(15,23,42,0.14)"/>
      <polygon points="-28,-2 16,-2 28,-11 -16,-11" fill="${top}" stroke="#082f49" stroke-width="1.2"/>
      <polygon points="-28,-2 16,-2 16,12 -28,12" fill="${front}" stroke="#082f49" stroke-width="1.2"/>
      <polygon points="16,-2 28,-11 28,3 16,12" fill="${side}" stroke="#082f49" stroke-width="1.2"/>
      <path d="M-14,-8 L4,-8 M-18,-5 L0,-5" stroke="#e0f2fe" stroke-width="1.6" stroke-linecap="round"/>
      <circle cx="-21" cy="5" r="1.6" fill="#10b981"/>
      <circle cx="-15" cy="5" r="1.6" fill="#10b981"/>
      <circle cx="-9" cy="5" r="1.6" fill="#38bdf8"/>
      <circle cx="-3" cy="5" r="1.6" fill="#10b981"/>
      <circle cx="3" cy="5" r="1.6" fill="#10b981"/>
    </g>`;
  }

  function ptCloudSvg(x, y) {
    return `<g class="pt-device-group" transform="translate(${x}, ${y})">
      <path d="M-20,10 C-28,10 -32,3 -28,-3 C-25,-8 -19,-9 -15,-7 C-12,-14 -2,-17 6,-13 C12,-16 22,-11 22,-3 C29,-2 32,7 24,10 Z"
        fill="#e2e8f0" stroke="#64748b" stroke-width="1.6"/>
      <text x="0" y="3" text-anchor="middle" font-family="var(--mono)" font-size="9.5" font-weight="700" fill="#334155">WAN</text>
    </g>`;
  }

  function ptPortTri(px, py, angleDeg, color) {
    return `<polygon points="0,-5 6,0 0,5" fill="${color}" stroke="#ffffff" stroke-width="0.9"
      transform="translate(${px.toFixed(1)}, ${py.toFixed(1)}) rotate(${angleDeg.toFixed(1)})"/>`;
  }

  function renderTopology() {
    const t = S.state.topology, box = $("#topo");
    if (!box) return;
    const resetBtn = $("#topo-reset-layout");
    if (resetBtn) resetBtn.hidden = !Object.keys(topoNodePositions).length;
    if (!t) {
      box.innerHTML = '<p class="empty">Click "Discover again" to populate the CDP topology.</p>';
      renderSimLinkControl([]);
      return;
    }

    const isDark = document.documentElement.dataset.theme === "dark";
    const pillBg = isDark ? "#0e141f" : "#ffffff";
    const pillBorder = isDark ? "#2c3c56" : "#cbd5e1";
    const textFill = isDark ? "#f1f5f9" : "#0f172a";
    const minorGrid = isDark ? "rgba(148, 163, 184, 0.05)" : "rgba(15, 23, 42, 0.04)";
    const majorGrid = isDark ? "rgba(56, 189, 248, 0.08)" : "rgba(2, 132, 199, 0.06)";

    const W = 800, H = 480, cx = W / 2, cy = H / 2, R = 176, n = t.nodes.length, pos = {};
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
      <pattern id="pt-minor-grid" width="24" height="24" patternUnits="userSpaceOnUse">
        <path d="M 24 0 L 0 0 0 24" fill="none" stroke="${minorGrid}" stroke-width="1"/>
      </pattern>
      <pattern id="pt-major-grid" width="96" height="96" patternUnits="userSpaceOnUse">
        <rect width="96" height="96" fill="url(#pt-minor-grid)"/>
        <path d="M 96 0 L 0 0 0 96" fill="none" stroke="${majorGrid}" stroke-width="1.1"/>
      </pattern>
    </defs>
    <rect width="${W}" height="${H}" fill="url(#pt-major-grid)"/>`;

    const pairGroups = {};
    t.links.forEach((l, idx) => {
      const key = [l.a, l.b].sort().join("|");
      (pairGroups[key] ||= []).push(idx);
    });

    const nodeCoords = Object.values(pos);

    const lines = t.links.map((l, idx) => {
      const pA = pos[l.a], pB = pos[l.b];
      if (!pA || !pB) return "";
      const [x1, y1] = pA, [x2, y2] = pB;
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
      const tLabel = Math.min(0.42, Math.max(0.26, 56 / len));
      const [rawAx, rawAy] = quadAt(tLabel);
      const [rawBx, rawBy] = quadAt(1 - tLabel);
      const [ax, ay] = avoidNameplate(rawAx, rawAy, nodeCoords);
      const [bx, by] = avoidNameplate(rawBx, rawBy, nodeCoords);
      const [ledAx, ledAy] = quadAt(Math.min(0.24, 38 / len));
      const [ledBx, ledBy] = quadAt(Math.max(0.76, 1 - 38 / len));
      const angleA = (Math.atan2(dy, dx) * 180) / Math.PI;
      const angleB = angleA + 180;
      const short = shortIfName;
      const isDown = l.status === "down";
      const isUp = l.status === "up";
      const color = isDown ? "#ef4444" : isUp ? "#10b981" : "#94a3b8";

      const labelBox = (lx, ly, txt) => `
        <rect x="${lx - 22}" y="${ly - 8.5}" width="44" height="16" rx="4" fill="${pillBg}" stroke="${pillBorder}" stroke-width="1"/>
        <text class="link-label" x="${lx}" y="${ly + 3}" text-anchor="middle">${esc(txt)}</text>`;

      const [rawMidX, rawMidY] = quadAt(0.5);
      const [stateX, stateY] = radiallyOffsetMidpoint(rawMidX, rawMidY, nx, ny, cx, cy, 26);
      const state = isDown
        ? `<rect x="${stateX - 33}" y="${stateY - 9}" width="66" height="18" rx="4" fill="#dc2626"/>
           <text class="link-state" x="${stateX}" y="${stateY + 3}" text-anchor="middle">LINK DOWN</text>`
        : "";

      return `<g class="pt-link" data-a="${esc(l.a)}" data-b="${esc(l.b)}">
        <path d="M ${x1} ${y1} Q ${midX} ${midY} ${x2} ${y2}" fill="none" stroke="${color}" stroke-width="${isDown ? 2.6 : 2}" ${isDown ? 'stroke-dasharray="6 4"' : ""}/>
        ${ptPortTri(ledAx, ledAy, angleA, color)}
        ${ptPortTri(ledBx, ledBy, angleB, color)}
        ${labelBox(ax, ay, short(l.a_if))}
        ${labelBox(bx, by, short(l.b_if))}
        ${state}
      </g>`;
    }).join("");

    const nodes = t.nodes.map((node) => {
      const [x, y] = pos[node.id];
      const fill = node.external ? "#94a3b8" : node.reachable ? "#10b981" : "#ef4444";
      const isSelected = selectedNodeId === node.id;
      const selectRing = `<circle class="node-select-ring" cx="${x}" cy="${y}" r="40" fill="none" stroke="transparent"/>`;
      const shape = node.external
        ? ptCloudSvg(x, y)
        : (node.role === "switch" ? ptSwitchSvg(x, y, node.reachable) : ptRouterSvg(x, y, node.reachable));
      const statusDot = !node.external
        ? `<circle cx="${x + 26}" cy="${y + 15}" r="6.5" fill="${pillBg}"/>
           <circle cx="${x + 26}" cy="${y + 15}" r="4.5" fill="${fill}"/>`
        : "";
      const kind = node.external ? "External device" : node.role;
      const pillW = Math.max(72, Math.ceil(String(node.id || "").length * 7.2 + 18));
      return `<g class="node${isSelected ? " selected" : ""}" tabindex="0" role="button" aria-label="${esc(kind)} ${esc(node.id)}" data-node="${esc(node.id)}">
        ${selectRing}
        ${shape}
        ${statusDot}
        <rect x="${x - pillW / 2}" y="${y + 27}" width="${pillW}" height="19" rx="4" fill="${pillBg}" fill-opacity="0.95" stroke="${isSelected ? "var(--accent)" : pillBorder}" stroke-width="1"/>
        <text x="${x}" y="${y + 40}" text-anchor="middle" font-family="var(--mono)" font-size="11" font-weight="700" fill="${textFill}">${esc(node.id)}</text>
      </g>`;
    }).join("");

    box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Logical network topology">${defs}${lines}${nodes}</svg>`;
    const svg = $("svg", box);
    let dragState = null;

    svg.addEventListener("pointerdown", (e) => {
      const nodeEl = e.target.closest(".node");
      if (!nodeEl || e.button !== 0) return;
      const id = nodeEl.dataset.node;
      const rect = svg.getBoundingClientRect();
      const [sx, sy] = pos[id];
      dragState = {
        id,
        nodeEl,
        pointerId: e.pointerId,
        startX: e.clientX,
        startY: e.clientY,
        origX: sx,
        origY: sy,
        scaleX: W / rect.width,
        scaleY: H / rect.height,
        moved: false,
      };
    });

    svg.addEventListener("pointermove", (e) => {
      if (!dragState) return;
      const dx = (e.clientX - dragState.startX) * dragState.scaleX;
      const dy = (e.clientY - dragState.startY) * dragState.scaleY;
      if (!dragState.moved && Math.hypot(dx, dy) < 4) return;
      if (!dragState.moved) {
        dragState.moved = true;
        dragState.nodeEl.classList.add("is-dragging");
        try { svg.setPointerCapture(dragState.pointerId); } catch (_) {}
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
        try { svg.releasePointerCapture(e.pointerId); } catch (_) {}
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
    if (!control) return;
    const enabled = S.info && (S.info.mode === "simulation" || S.info.mode === "sandbox");
    control.hidden = !enabled;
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
    const routingText = extractRoutingSection(entry.config);
    const routingBlock = routingText
      ? `<div class="pt-ospf-summary">
          <div class="pt-config-label">Routing Configuration</div>
          <pre class="console pt-config-pre">${esc(routingText)}</pre>
        </div>`
      : "";
    box.innerHTML = `
      ${routingBlock}
      <div class="terminal-wrap">
        <div class="terminal-bar">
          <div class="dots" aria-hidden="true"><span></span><span></span><span></span></div>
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
      ? badge("muted", "External")
      : badge(node.reachable ? "ok" : "bad", node.reachable ? "Online" : "Offline");
    const ifs = f && f.interfaces.length
      ? `<table><thead><tr><th>Port</th><th>IPv4</th><th>Link</th></tr></thead><tbody>${f.interfaces.map((i) => {
        const up = i.protocol === "up" && i.status === "up";
        return `<tr>
          <td class="mono"><span class="pt-led ${up ? "up" : "down"}" style="margin-right:6px;vertical-align:middle"></span>${esc(shortIfName(i.name))}</td>
          <td class="mono">${esc(i.ip || "unassigned")}</td>
          <td>${badge(up ? "ok" : "bad", up ? "up/up" : "down")}</td>
        </tr>`;
      }).join("")}</tbody></table>`
      : '<p class="hint">No interface table reported.</p>';
    const quickAction = !node.external
      ? `<div class="pt-inspector-actions">
          <button type="button" class="btn small primary" data-node-operate="${esc(id)}">Configure &rarr;</button>
        </div>`
      : "";
    const configSection = !node.external
      ? `<div class="pt-inspector-section">
          <div class="pt-inspector-subhead">
            <span>Running Configuration</span>
            <button type="button" class="link" data-node-refresh-config="${esc(id)}">Refresh</button>
          </div>
          <div id="topo-node-config"></div>
        </div>`
      : '<p class="hint">External CDP neighbor — no managed configuration.</p>';
    $("#topo-detail").innerHTML = `
      <div class="pt-inspector-head">Device Inspector</div>
      <div class="pt-inspector-title-row">
        <h3 class="pt-inspector-name">${esc(id)}</h3>
        ${statusBadge}
      </div>
      <dl class="pt-inspector-meta">
        <dt>Platform</dt><dd>${esc(node.model || (node.external ? "External neighbor" : "Cisco IOS"))}</dd>
        <dt>IOS Ver</dt><dd>${esc(node.version || "-")}</dd>
        <dt>Mgmt IP</dt><dd>${esc(node.mgmt_ip || "-")}</dd>
      </dl>
      ${quickAction}
      ${ifs}
      ${configSection}`;
    if (!node.external) {
      if (node.reachable === false && !S.deviceConfigs[id]) {
        renderInspectorConfigBody(id, { error: "Device is offline — click Refresh once reachable." });
      } else {
        loadNodeConfig(id);
      }
    }
  }

  /* ------------------------------------------------------------ Compliance */
  function renderCompliance() {
    const names = S.inventory.map((d) => d.name), audit = S.state.audit;
    const done = names.filter((n) => audit[n] && audit[n].score !== undefined);
    const box = $("#comp-matrix");
    if (!done.length) {
      $("#comp-summary").innerHTML = "";
      box.innerHTML = '<p class="empty">No audit yet. Click "Run audit".</p>';
      return;
    }
    const avg = Math.round(done.reduce((s, n) => s + audit[n].score, 0) / done.length);
    $("#comp-summary").innerHTML = `<div class="score"><div><div class="score-big ${scoreClass(avg)}">${avg}%</div><div class="hint">${done.length} device(s) · ${esc(when(S.state.audit_at))}</div></div>
      <div class="bars">${names.map((n) => {
        const a = audit[n]; const s = a && a.score !== undefined ? a.score : null;
        return `<div class="bar-row"><strong>${esc(n)}</strong><div class="bar-track"><div class="bar-fill ${s === null ? "" : scoreClass(s)}" style="width:${s ?? 0}%"></div></div><span class="mono">${s === null ? "n/a" : s + "%"}</span></div>`;
      }).join("")}</div></div>`;
    const head = `<tr><th>Policy rule</th>${names.map((n) => `<th class="c">${esc(n)}</th>`).join("")}</tr>`;
    const body = S.rules.map((r) => `<tr><td><strong>${esc(r.title)}</strong> <span class="sev ${esc(r.severity)}">${esc(r.severity)}</span><div class="hint">${esc(r.why)}</div></td>${names.map((n) => {
      const a = audit[n]; if (!a || a.results === undefined) return '<td class="c">-</td>';
      return a.results[r.id] ? '<td class="c cell-ok" aria-label="pass">&#10003;</td>' : '<td class="c cell-bad" aria-label="fail">&#10007;</td>';
    }).join("")}</tr>`).join("");
    box.innerHTML = `<table><thead>${head}</thead><tbody>${body}</tbody></table>`;
  }

  /* ---------------------------------------------------------- Reachability */
  function routingStateBadge(state, healthy) {
    const raw = String(state || "UNKNOWN").trim();
    const upper = raw.toUpperCase();
    const kind = healthy === true || upper.startsWith("FULL") || upper.startsWith("UP") || upper.startsWith("ESTABLISHED") || upper.startsWith("ACTIVE")
      ? "ok"
      : upper.startsWith("2WAY") ? "info"
        : upper.includes("DOWN") || upper === "IDLE" ? "bad"
          : "warn";
    return badge(kind, raw);
  }

  function renderReachability() {
    const report = S.state.reachability, box = $("#reachability-results");
    if (!report || !report.rows.length) {
      box.innerHTML = '<p class="empty">No reachability check yet. Click "Run ping check".</p>';
      return;
    }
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
    const neighbors = report.rows.map((row) => {
      if (row.error) {
        return `<tr><td><strong>${esc(row.device)}</strong></td><td class="mono"><span class="badge bad">${esc(row.error)}</span></td></tr>`;
      }
      const peers = Array.isArray(row.routing_neighbors)
        ? row.routing_neighbors
        : (row.ospf_neighbors || []).map((n) => ({
          protocol: "OSPF",
          ...n,
          healthy: String(n.state || "").toUpperCase().startsWith("FULL"),
        }));
      const protos = (row.protocols || []).map((p) => p.toUpperCase());
      const staticCount = (row.route_summary && row.route_summary.static) || 0;
      let detail;
      if (peers.length) {
        detail = peers.map((n) => {
          const proto = n.protocol ? `${badge("info", n.protocol)} ` : "";
          const via = n.interface ? `<span>via <code>${esc(shortIfName(n.interface))}</code></span>` : "";
          return `<div class="ospf-row">${proto}<span><strong>${esc(n.neighbor_id)}</strong></span> ${routingStateBadge(n.state, n.healthy)} ${via}</div>`;
        }).join("");
      } else if (protos.includes("STATIC") || staticCount > 0) {
        detail = `<div class="ospf-row">${badge("info", "STATIC")} <span class="hint">${staticCount ? `${staticCount} static route(s) configured` : "Static routing active"}</span></div>`;
      } else if (protos.length) {
        detail = `<div class="ospf-row">${protos.map((p) => badge("muted", p)).join(" ")} <span class="hint">No dynamic neighbors</span></div>`;
      } else {
        detail = '<span class="hint">Connected / L2 switching only</span>';
      }
      return `<tr><td><strong>${esc(row.device)}</strong></td><td class="mono">${detail}</td></tr>`;
    }).join("");
    box.innerHTML = `<p class="hint">Checked ${esc(when(report.checked_at))}</p>
      <h3>ICMP ping matrix</h3><div class="table-wrap"><table><thead>${head}</thead><tbody>${body}</tbody></table></div>
      <h3>Routing &amp; adjacencies</h3><div class="table-wrap"><table><thead><tr><th>Device</th><th>Protocol / Peer / State / Interface</th></tr></thead><tbody>${neighbors}</tbody></table></div>`;
  }

  /* ----------------------------------------------------- Manual CLI / CRUD */
  let cliValidationTimer = null;

  function updateCrudPreview(validation, devices) {
    const previewEl = $("#crud-preview");
    if (!previewEl) return;
    if (!validation || !devices.length) {
      previewEl.textContent = "Select devices and enter commands to preview.";
      return;
    }
    if (!validation.valid) {
      previewEl.textContent = validation.errors.map((err) => `Line ${err.line}: ${err.message} (${err.hint})`).join("\n");
      return;
    }
    const cfg = validation.configCommands || [];
    const show = validation.showCommands || [];
    previewEl.textContent = devices.map((name) => {
      const blocks = [];
      if (cfg.length) blocks.push(`${name}# configure terminal\n${cfg.join("\n")}\nend`);
      if (show.length) blocks.push(show.map((cmd) => `${name}# ${cmd}`).join("\n"));
      return blocks.join("\n\n");
    }).join("\n\n");
  }

  async function validateManualCli() {
    const textarea = $("#crud-cli-commands");
    const feedback = $("#crud-cli-feedback");
    const pill = $("#manual-cli-mode");
    if (!textarea || !feedback) return null;
    const devices = $$("#crud-devices input:checked").map((field) => field.value);
    if (!textarea.value.trim()) {
      feedback.className = "cli-feedback info";
      feedback.textContent = "Enter IOS commands.";
      if (pill) pill.textContent = "READ-ONLY";
      updateCrudPreview(null, devices);
      return null;
    }
    if (!devices.length) {
      feedback.className = "cli-feedback error";
      feedback.textContent = "Select at least one target device.";
      updateCrudPreview(null, devices);
      return null;
    }
    try {
      const result = await api("POST", "/api/cli/validate", {
        mode: "auto",
        commands: textarea.value,
        devices,
      });
      if (pill && result.mode) pill.textContent = result.mode;
      if (!result.valid) {
        const first = result.errors[0];
        const extra = result.errors.length > 1 ? ` (+${result.errors.length - 1} more)` : "";
        feedback.className = "cli-feedback error";
        feedback.textContent = `Line ${first.line}: ${first.message} ${first.hint}${extra}`;
      } else if (result.warnings.length) {
        const first = result.warnings[0];
        feedback.className = "cli-feedback warning";
        feedback.textContent = `Line ${first.line}: ${first.message} ${first.hint}`;
      } else {
        feedback.className = "cli-feedback success";
        feedback.textContent = `Validated ${result.commands.length} command(s). Ready to execute.`;
      }
      updateCrudPreview(result, devices);
      return result;
    } catch (error) {
      feedback.className = "cli-feedback error";
      feedback.textContent = error.message;
      return null;
    }
  }

  /* --------------------------------------------------------------- Backups */
  async function loadBackups() {
    S.backups = await api("GET", "/api/backups");
    const names = Object.keys(S.backups);
    $("#bk-list").innerHTML = names.length
      ? `<table><thead><tr><th>Device</th><th>Snapshots</th><th>Latest</th></tr></thead><tbody>${names.map((n) =>
        `<tr><td><strong>${esc(n)}</strong></td><td class="mono">${S.backups[n].length}</td><td class="mono">${esc(S.backups[n][0] ? stamp(S.backups[n][0].timestamp) : "-")}</td></tr>`).join("")}</tbody></table>`
      : '<p class="empty">No backups yet. Click "Back up all devices".</p>';
    const sel = $("#bk-device"), keep = sel.value;
    sel.innerHTML = names.map((n) => `<option>${esc(n)}</option>`).join("");
    if (names.includes(keep)) sel.value = keep;
    fillBackupSelects();
  }

  function fillBackupSelects() {
    const list = S.backups[$("#bk-device").value] || [];
    const opts = list.map((b) => `<option value="${esc(b.timestamp)}">${esc(stamp(b.timestamp))}</option>`).join("");
    $("#bk-a").innerHTML = opts;
    $("#bk-b").innerHTML = opts;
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
      ? `<div class="diff-summary-bar"><p class="hint" style="margin:0">${d.changes} changed line(s) on <strong>${esc(d.device)}</strong></p>${badge("ok", `+${added}`)}${badge("bad", `-${removed}`)}</div>`
      : '<p class="hint">No differences between the selected snapshots.</p>';
    $("#bk-diff").innerHTML = summaryBar
      + `<div class="diff">${d.lines.map((l, idx) => `<div class="diff-line ${esc(l.type)}"><span class="diff-ln">${idx + 1}</span><span class="diff-text">${esc(l.type === "add" ? "+ " : l.type === "del" ? "- " : "  ")}${esc(l.text)}</span></div>`).join("")}</div>`;
  }

  function exportReport() {
    const generated = new Date();
    const topo = S.state.topology;
    const reach = S.state.reachability;
    const devices = S.inventory.map((d) => {
      const f = S.state.facts[d.name];
      return `<tr><td>${esc(d.name)}</td><td>${esc(d.role)}</td><td>${esc(d.host)}</td><td>${f ? (f.reachable ? "Reachable" : "Unreachable") : "Not checked"}</td></tr>`;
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
    }).join("")}</tbody></table>` : "<p>Reachability has not been checked.</p>";
    const routing = reach ? `<table><thead><tr><th>Device</th><th>Routing &amp; Adjacencies</th></tr></thead><tbody>${reach.rows.map((row) => {
      if (row.error) return `<tr><td>${esc(row.device)}</td><td>Error: ${esc(row.error)}</td></tr>`;
      const peers = Array.isArray(row.routing_neighbors) ? row.routing_neighbors : (row.ospf_neighbors || []).map((n) => ({ protocol: "OSPF", ...n }));
      if (peers.length) {
        return `<tr><td>${esc(row.device)}</td><td>${peers.map((p) => `${esc(p.protocol || "OSPF")} ${esc(p.neighbor_id)} (${esc(p.state)}) via ${esc(shortIfName(p.interface || "-"))}`).join("<br>")}</td></tr>`;
      }
      const protos = (row.protocols || []).map((p) => p.toUpperCase());
      return `<tr><td>${esc(row.device)}</td><td>${protos.length ? esc(protos.join(", ")) : "Connected / L2 only"}</td></tr>`;
    }).join("")}</tbody></table>` : "<p>Routing status has not been checked.</p>";
    const audit = names.map((n) => {
      const result = S.state.audit[n];
      return `<tr><td>${esc(n)}</td><td>${result && result.score !== undefined ? `${esc(result.score)}%` : "Not audited"}</td></tr>`;
    }).join("");
    const events = S.state.events.slice(0, 20).map((e) =>
      `<tr><td>${esc(when(e.time))}</td><td>${esc(eventKindLabel(e.kind))}</td><td>${esc(e.message)}</td></tr>`).join("");
    const html = `<!doctype html><html lang="en"><meta charset="utf-8"><title>LinkWatch Network Report</title>
      <style>body{font:14px -apple-system,sans-serif;color:#0f172a;max-width:960px;margin:32px auto;padding:0 20px}h1,h2{color:#0284c7}
      table{border-collapse:collapse;width:100%;margin:12px 0 24px}th,td{text-align:left;padding:7px;border:1px solid #cbd5e1}
      th{background:#f8fafc}p{color:#475569}@media print{body{margin:0;max-width:none}}</style>
      <h1>LinkWatch network report</h1><p>Generated ${esc(generated.toLocaleString())} · Mode: ${esc((S.info?.mode || "sandbox").toUpperCase())}</p>
      <h2>Devices</h2><table><thead><tr><th>Device</th><th>Role</th><th>Management IP</th><th>Status</th></tr></thead><tbody>${devices}</tbody></table>
      <h2>Topology links</h2><table><thead><tr><th>Endpoint A</th><th>Endpoint B</th><th>Status</th></tr></thead><tbody>${links}</tbody></table>
      <h2>Reachability</h2>${reachability}
      <h2>Routing &amp; adjacencies</h2>${routing}
      <h2>Compliance</h2>
      <table><thead><tr><th>Device</th><th>Score</th></tr></thead><tbody>${audit}</tbody></table>
      <h2>Recent activity</h2><table><thead><tr><th>Time</th><th>Type</th><th>Event</th></tr></thead><tbody>${events || '<tr><td colspan="3">No activity recorded</td></tr>'}</tbody></table>
      </html>`;
    const url = URL.createObjectURL(new Blob([html], { type: "text/html;charset=utf-8" }));
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `linkwatch-report-${generated.toISOString().slice(0, 10)}.html`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function syncCrudDeviceHighlight() {
    $$("#crud-devices .crud-device-option").forEach((label) => {
      const cb = $("input", label);
      label.classList.toggle("is-checked", Boolean(cb && cb.checked));
    });
  }

  function openDeviceDialog(device = null) {
    $("#device-original-name").value = device ? device.name : "";
    $("#device-dialog-title").textContent = device ? "Edit device" : "Add device";
    $("#device-name").value = device ? device.name : "";
    $("#device-host").value = device ? device.host : "";
    $("#device-role").value = device ? device.role : "router";
    $("#device-loopback").value = device ? (device.loopback || "") : "";
    $("#device-dialog").showModal();
  }

  function renderCrudDeviceList(previouslyChecked = new Set()) {
    $("#crud-devices").innerHTML = S.inventory.map((d) => `
      <label class="crud-device-option">
        <input type="checkbox" value="${esc(d.name)}"${previouslyChecked.has(d.name) ? " checked" : ""}>
        <span class="crud-device-copy"><strong>${esc(d.name)}</strong><small>${esc(d.role)}</small></span>
      </label>`).join("");
    syncCrudDeviceHighlight();
  }

  function renderLabSwitcher(catalog) {
    const sel = $("#lab-switcher");
    if (!sel) return;
    const labs = (catalog && Array.isArray(catalog.labs)) ? catalog.labs : [];
    if (!labs.length) {
      sel.hidden = true;
      return;
    }
    sel.hidden = false;
    const opts = labs.map((lab) => `<option value="${esc(lab.id)}">${esc(lab.name)} (${esc(lab.device_count)})</option>`).join("");
    sel.innerHTML = catalog.active
      ? opts
      : `<option value="">${esc(catalog.current_name || "Custom Lab")}</option>${opts}`;
    sel.value = catalog.active || "";
  }

  async function loadLabs() {
    try {
      const catalog = await api("GET", "/api/labs");
      renderLabSwitcher(catalog);
    } catch (_) {
      const sel = $("#lab-switcher");
      if (sel) sel.hidden = true;
    }
  }

  function openLabDialog() {
    $("#lab-name").value = "";
    $("#lab-dev-name").value = "";
    $("#lab-dev-host").value = "";
    $("#lab-dev-role").value = "router";
    $("#lab-dialog").showModal();
  }

  async function refreshInventoryViews(renamedFrom = null, renamedTo = null) {
    const previouslyChecked = new Set($$("#crud-devices input:checked").map((cb) => cb.value));
    if (renamedFrom && renamedTo && previouslyChecked.delete(renamedFrom)) previouslyChecked.add(renamedTo);
    S.inventory = await api("GET", "/api/inventory");
    S.deviceConfigs = {};
    if (renamedFrom && renamedTo && topoNodePositions[renamedFrom]) {
      topoNodePositions[renamedTo] = topoNodePositions[renamedFrom];
      delete topoNodePositions[renamedFrom];
    }
    if (renamedFrom && renamedTo && selectedNodeId === renamedFrom) selectedNodeId = renamedTo;
    if (selectedNodeId && !S.inventory.some((d) => d.name === selectedNodeId)) selectedNodeId = null;
    renderCrudDeviceList(previouslyChecked);
    await Promise.allSettled([refreshState(), loadLabs()]);
  }

  function wire() {
    $("#sidebar-collapse-btn")?.addEventListener("click", () => {
      applySidebarCollapsed(!document.body.classList.contains("sidebar-collapsed"));
    });
    $("#sidebar-mobile-open")?.addEventListener("click", () => setMobileDrawer(true));
    $("#sidebar-mobile-close")?.addEventListener("click", () => setMobileDrawer(false));
    $("#sidebar-backdrop")?.addEventListener("click", () => setMobileDrawer(false));

    document.addEventListener("click", (e) => {
      const t = e.target.closest("button, [data-node]");
      if (!t) return;
      if (t.id === "notice-close") $("#notice").hidden = true;
      else if (t.id === "theme-toggle") applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
      else if (t.id === "config-alerts-toggle") {
        showAllConfigAlerts = !showAllConfigAlerts;
        renderConfigMonitor();
      }
      else if (t.dataset.tab) go(t.dataset.tab);
      else if (t.dataset.inspectDevice) {
        const dev = t.dataset.inspectDevice;
        go("topology");
        if (S.state.topology) showNode(dev);
      }
      else if (t.dataset.snippet) {
        const ta = $("#crud-cli-commands");
        if (ta) {
          ta.value = t.dataset.snippet;
          ta.focus();
          void validateManualCli();
        }
      }
      else if (t.dataset.editDevice) {
        const device = S.inventory.find((item) => item.name === t.dataset.editDevice);
        if (device) openDeviceDialog(device);
      }
      else if (t.dataset.deleteDevice) busy(t, async () => {
        const name = t.dataset.deleteDevice;
        const ok = await confirmAction({
          title: "Delete device",
          message: `Delete ${name} from the inventory?`,
          confirmLabel: "Delete",
          danger: true,
        });
        if (!ok) return;
        await api("DELETE", `/api/inventory/${encodeURIComponent(name)}`);
        await refreshInventoryViews();
        void pollMonitor();
        notify(`${name} deleted.`, "success");
      });
      else if (t.dataset.copyTarget) {
        const pre = document.getElementById(t.dataset.copyTarget);
        if (pre && navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(pre.textContent).then(() => {
            const orig = t.textContent;
            t.textContent = "Copied";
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
        void validateManualCli();
      }
      else if (t.dataset.nodeOperate) {
        const dev = t.dataset.nodeOperate;
        $$("#crud-devices input[type='checkbox']").forEach((cb) => { cb.checked = cb.value === dev; });
        syncCrudDeviceHighlight();
        void validateManualCli();
        go("crud");
      }
      else if (t.dataset.nodeRefreshConfig) {
        loadNodeConfig(t.dataset.nodeRefreshConfig, true);
      }
      else if (t.id === "topo-reset-layout") {
        topoNodePositions = {};
        renderTopology();
      }
      else if (t.dataset.node) {
        if (topoSuppressClick) { topoSuppressClick = false; return; }
        showNode(t.dataset.node);
      }
      else if (t.id === "sim-link-toggle") busy(t, async () => {
        const [device, interfaceName] = $("#sim-link").value.split("|");
        await api("POST", "/api/sim/link", { device, interface: interfaceName });
        await runJob("discover", {}, $("#discover-job"));
        notify("Link state updated.", "success");
      });
      else if (t.id === "report-export") exportReport();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") setMobileDrawer(false);
      if (e.key === "Enter" && e.target?.dataset?.node) showNode(e.target.dataset.node);
    });

    $("#btn-discover2").addEventListener("click", (e) => busy(e.currentTarget, async () => {
      const j = await runJob("discover", {}, $("#discover-job"));
      notify(`Discovery finished: ${j.summary.ok}/${j.summary.devices} devices answered.`, j.summary.failed ? "info" : "success");
    }));

    $("#btn-discover-fresh")?.addEventListener("click", (e) => busy(e.currentTarget, async () => {
      topoNodePositions = {};
      selectedNodeId = null;
      S.deviceConfigs = {};
      const j = await runJob("discover", { fresh: true }, $("#discover-job"));
      notify(`Fresh discovery finished: ${j.summary.ok}/${j.summary.devices} devices answered.`, j.summary.failed ? "info" : "success");
    }));

    $("#btn-audit").addEventListener("click", (e) => busy(e.currentTarget, async () => {
      await runJob("audit", {}, $("#comp-job"));
    }));

    $("#btn-remediate").addEventListener("click", (e) => busy(e.currentTarget, async () => {
      const ok = await confirmAction({
        title: "Remediate failing policies",
        message: "Apply IOS security fixes to every failing device and save their running configuration?",
        confirmLabel: "Apply fixes",
      });
      if (!ok) return;
      await runJob("remediate", {}, $("#comp-job"));
      notify("Remediation finished and re-audited.", "success");
    }));

    $("#device-filter").addEventListener("input", (e) => {
      deviceFilterText = e.target.value.trim().toLowerCase();
      renderOverview();
    });

    $("#btn-add-device").addEventListener("click", () => openDeviceDialog());
    $("#device-cancel").addEventListener("click", () => $("#device-dialog").close());
    $("#btn-new-lab")?.addEventListener("click", () => openLabDialog());
    $("#lab-cancel")?.addEventListener("click", () => $("#lab-dialog").close());

    $("#lab-switcher")?.addEventListener("change", (event) => {
      const labId = event.currentTarget.value;
      if (!labId) return;
      busy(event.currentTarget, async () => {
        const res = await api("POST", "/api/labs/switch", { id: labId });
        topoNodePositions = {};
        selectedNodeId = null;
        S.deviceConfigs = {};
        knownConfigAlerts = null;
        $$("#discover-job,#comp-job,#crud-job,#bk-job,#bk-diff").forEach((el) => { el.innerHTML = ""; });
        renderLabSwitcher(res.catalog);
        await refreshInventoryViews();
        await loadBackups();
        void pollMonitor();
        notify(`Switched to ${res.lab.name} (${res.devices.length} device(s)).`, "success");
      });
    });

    $("#lab-form")?.addEventListener("submit", (event) => {
      event.preventDefault();
      busy($("#lab-save"), async () => {
        const payload = {
          name: $("#lab-name").value.trim(),
          device: {
            name: $("#lab-dev-name").value.trim(),
            host: $("#lab-dev-host").value.trim(),
            role: $("#lab-dev-role").value,
            loopback: "",
          },
        };
        const res = await api("POST", "/api/labs", payload);
        $("#lab-dialog").close();
        topoNodePositions = {};
        selectedNodeId = null;
        S.deviceConfigs = {};
        knownConfigAlerts = null;
        $$("#discover-job,#comp-job,#crud-job,#bk-job,#bk-diff").forEach((el) => { el.innerHTML = ""; });
        renderLabSwitcher(res.catalog);
        await refreshInventoryViews();
        await loadBackups();
        void pollMonitor();
        notify(`Created and switched to ${res.lab.name}.`, "success");
      });
    });
    $("#device-form").addEventListener("submit", (event) => {
      event.preventDefault();
      busy($("#device-save"), async () => {
        const original = $("#device-original-name").value;
        const payload = {
          name: $("#device-name").value.trim(),
          host: $("#device-host").value.trim(),
          role: $("#device-role").value,
          loopback: $("#device-loopback").value.trim(),
        };
        if (original) await api("PUT", `/api/inventory/${encodeURIComponent(original)}`, payload);
        else await api("POST", "/api/inventory", payload);
        $("#device-dialog").close();
        await refreshInventoryViews(original || null, payload.name);
        void pollMonitor();
        notify(original ? "Device updated." : "Device added.", "success");
      });
    });

    $("#crud-devices").addEventListener("change", () => {
      syncCrudDeviceHighlight();
      void validateManualCli();
    });

    const cliTextarea = $("#crud-cli-commands");
    if (cliTextarea) {
      cliTextarea.addEventListener("keydown", (event) => {
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
          event.preventDefault();
          $("#crud-form").requestSubmit();
        }
      });
      cliTextarea.addEventListener("input", () => {
        clearTimeout(cliValidationTimer);
        cliValidationTimer = setTimeout(() => void validateManualCli(), 260);
      });
    }

    $("#crud-form").addEventListener("submit", (event) => {
      event.preventDefault();
      busy($("#crud-run"), async () => {
        const devices = $$("#crud-devices input:checked").map((field) => field.value);
        const commands = $("#crud-cli-commands")?.value || "";
        if (!devices.length) throw new Error("Select at least one device.");
        if (!commands.trim()) throw new Error("Enter at least one IOS command.");
        const validation = await validateManualCli();
        if (!validation) return;
        if (!validation.valid) {
          notify("Execution blocked: fix the validation errors first.", "error");
          return;
        }
        if (validation.warnings.length) {
          const ok = await confirmAction({
            title: "Confirm risky IOS change",
            message: validation.warnings.map((w) => `${w.command}: ${w.message}`).join("\n"),
            confirmLabel: "Confirm and push",
            danger: true,
          });
          if (!ok) return;
        }
        const job = await runJob("manual_cli", { commands, devices }, $("#crud-job"));
        notify(`${job.summary.ok}/${job.summary.devices} CLI operations completed.`, job.summary.failed ? "error" : "success");
      });
    });

    $("#sim-link").addEventListener("change", () => renderSimLinkControl(S.state.topology ? S.state.topology.links : []));

    $("#btn-reachability").addEventListener("click", (e) => busy(e.currentTarget, async () => {
      const job = await runJob("reachability", {}, $("#reachability-results"));
      notify(`Ping check finished: ${job.summary.ok}/${job.summary.devices} devices checked.`, job.summary.failed ? "info" : "success");
    }));

    $("#bk-run").addEventListener("click", (e) => busy(e.currentTarget, async () => {
      await runJob("backup", {}, $("#bk-job"));
      await loadBackups();
      notify("All reachable device configurations archived.", "success");
    }));

    $("#bk-device").addEventListener("change", fillBackupSelects);
    $("#bk-restore-confirm").addEventListener("input", updateBackupRestoreButton);
    $("#bk-restore-btn").addEventListener("click", async (event) => {
      await busy(event.currentTarget, async () => {
        const device = $("#bk-device").value, timestamp = $("#bk-restore").value;
        if ($("#bk-restore-confirm").value !== "RESTORE") throw new Error("Type RESTORE to confirm.");
        if (!device || !timestamp) throw new Error("Choose a device and a saved backup first.");
        try {
          const result = await api("POST", `/api/backups/${encodeURIComponent(device)}/${encodeURIComponent(timestamp)}/restore`, { confirm: "RESTORE" });
          const job = await waitJob(result.job_id, $("#bk-restore-job"));
          await loadBackups();
          const restored = job.devices[device];
          notify(restored && restored.status === "ok" ? `${device}: ${restored.message}.` : `${device}: Restore failed.`, restored && restored.status === "ok" ? "success" : "error");
        } finally {
          $("#bk-restore-confirm").value = "";
        }
      });
      updateBackupRestoreButton();
    });

    $("#bk-diff-btn").addEventListener("click", (e) => busy(e.currentTarget, () => {
      if (!$("#bk-a").value || !$("#bk-b").value) throw new Error("Create at least two backups first.");
      return showDiff($("#bk-device").value, $("#bk-a").value, $("#bk-b").value);
    }));

    $("#sim-reset").addEventListener("click", (e) => busy(e.currentTarget, async () => {
      await api("POST", "/api/sim/reset", {});
      selectedNodeId = null;
      S.deviceConfigs = {};
      $$("#discover-job,#comp-job,#crud-job,#bk-job,#bk-diff").forEach((el) => { el.innerHTML = ""; });
      await refreshInventoryViews();
      await loadBackups();
      await pollMonitor();
      notify("Simulation reset to baseline.", "success");
    }));
  }

  async function init() {
    applyTheme(localStorage.getItem("netpilot-theme") || document.documentElement.dataset.theme || "light");
    applySidebarCollapsed(localStorage.getItem("linkwatch-sidebar-collapsed") === "true");
    initCursorEffects();
    try {
      wire();
      try {
        S.info = await api("GET", "/api/info");
      } catch (_) {
        usingLocalFallback = true;
        localApiFn = createFallbackSim();
        S.info = await api("GET", "/api/info");
      }

      [S.inventory, S.rules] = await Promise.all([
        api("GET", "/api/inventory"),
        api("GET", "/api/compliance/rules"),
      ]);
      $("#report-export").disabled = false;

      const badgeEl = $("#mode-badge");
      if (S.info.mode === "simulation") {
        badgeEl.textContent = "SIMULATION";
        badgeEl.className = "mode sim";
        $("#sim-reset").hidden = false;
      } else if (S.info.mode === "sandbox") {
        badgeEl.textContent = "SANDBOX";
        badgeEl.className = "mode sandbox";
        $("#sim-reset").hidden = false;
      } else {
        badgeEl.textContent = "LIVE LAB";
        badgeEl.className = "mode live";
        $("#sim-reset").hidden = true;
      }

      renderCrudDeviceList();
      renderKpis();
      renderOverview();
      await Promise.allSettled([refreshState(), loadBackups(), loadLabs()]);
      await pollMonitor();
      window.setInterval(pollMonitor, (Number(S.info.monitor_interval_seconds) || 10) * 1000);
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") pollMonitor();
      });
    } catch (e) {
      notify(e.message, "error");
    }
  }

  if (hasDom) {
    document.addEventListener("DOMContentLoaded", init);
  }

  if (typeof globalThis !== "undefined") {
    globalThis.__LINKWATCH_CORE__ = {
      avoidNameplate,
      radiallyOffsetMidpoint,
      extractOspfSection,
      extractRoutingSection,
      shortIfName,
      validateIosCommands,
      diffLines,
      createFallbackSim,
    };
  }
})();
