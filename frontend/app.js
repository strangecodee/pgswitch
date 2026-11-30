/**
 * pgSwitch Control Center Frontend Application
 * Phase 1: Task-Specific Page Experiences & Strategy-Aware Recovery
 */
(function () {
  "use strict";

  const NAV_ITEMS = [
    { id: "overview", label: "Overview", subtitle: "Database Backup & Recovery Control Center", icon: "M3 12l2-2m0 0l7-7 7 7M5 10v10a1 1 0 001 1h3m10-11l2 2m-2-2v10a1 1 0 01-1 1h-3m-6 0a1 1 0 001-1v-4a1 1 0 011-1h2a1 1 0 011 1v4a1 1 0 001 1m-6 0h6" },
    { id: "databases", label: "Databases", subtitle: "Live PostgreSQL HA & MySQL Instance Health", icon: "M4 7v10c0 2.21 3.582 4 8 4s8-1.79 8-4V7M4 7c0 2.21 3.582 4 8 4s8-1.79 8-4M4 7c0-2.21 3.582-4 8-4s8 1.79 8 4" },
    { id: "backups", label: "Backups", subtitle: "Backup Catalog, Checksums & Sandbox Verification", icon: "M5 8h14M5 8a2 2 0 110-4h14a2 2 0 110 4M5 8v10a2 2 0 002 2h10a2 2 0 002-2V8m-9 4h4" },
    { id: "recovery", label: "Recovery", subtitle: "Select HOT, WARM PITR, or COLD DR Strategy", icon: "M13 10V3L4 14h7v7l9-11h-7z" },
    { id: "hot", label: "HOT Failover", subtitle: "HA Topology, Primary Fencing & Controlled Promotion", icon: "M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z" },
    { id: "warm", label: "WARM PITR", subtitle: "PostgreSQL WAL & MySQL Binlog Point-in-Time Recovery", icon: "M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" },
    { id: "cold", label: "COLD DR", subtitle: "Isolated Recovery Containers, Volumes & Readiness", icon: "M20 7l-8-4-8 4m16 0l-8 4m8-4v10l-8 4m0-10L4 7m8 4v10M4 7v10l8 4" },
    { id: "audit", label: "Audit Logs", subtitle: "Measured RTO History & HA Fencing Audit Trail", icon: "M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2" },
  ];

  let activeSection = (window.location.hash || "#overview").replace("#", "") || "overview";
  let cachedDatabases = [];
  let cachedBackups = [];
  let cachedTimeline = [];
  let cachedColdEnvs = [];
  let cachedRecoveries = [];
  let cachedHaHealth = null;
  let cachedHaAudits = [];
  let autoPolicyEnabled = false;
  let stopwatchInterval = null;
  let pendingConfirmCb = null;
  let isPolling = false;
  let selectedTimelineId = null;
  const expandedRecoveryIds = new Set();
  const inFlightOps = new Set();
  const lastSnapshots = {
    databases: "",
    backups: "",
    timeline: "",
    coldEnvs: "",
    recoveries: "",
    ha: "",
    policy: "",
  };

  const SPINNER_SVG = '<svg class="animate-spin w-3.5 h-3.5 inline-block shrink-0" viewBox="0 0 24 24" fill="none"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="3"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v3a5 5 0 00-5 5H4z"></path></svg>';

  async function withActionLock(key, btnEl, busyLabel, fn) {
    if (inFlightOps.has(key)) return;
    inFlightOps.add(key);
    const origHtml = btnEl ? btnEl.innerHTML : "";
    const origDisabled = btnEl ? btnEl.disabled : false;
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.classList.add("opacity-70", "cursor-not-allowed");
      btnEl.innerHTML = `<span class="inline-flex items-center gap-1.5">${SPINNER_SVG}<span>${busyLabel}</span></span>`;
    }
    try {
      return await fn();
    } finally {
      inFlightOps.delete(key);
      if (btnEl) {
        btnEl.disabled = origDisabled;
        btnEl.classList.remove("opacity-70", "cursor-not-allowed");
        btnEl.innerHTML = origHtml;
      }
    }
  }

  function showToast(msg, type = "info") {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.className = "fixed bottom-5 right-5 z-50 max-w-md px-4 py-3 rounded-xl border shadow-2xl text-sm font-medium ";
    if (type === "error") el.className += "bg-rose-950/95 border-rose-500/50 text-rose-200";
    else if (type === "success") el.className += "bg-emerald-950/95 border-emerald-500/50 text-emerald-200";
    else el.className += "bg-panel/95 border-blue-500/40 text-slate-100";
    el.classList.remove("hidden");
    setTimeout(() => el.classList.add("hidden"), 4500);
  }

  function fmtBytes(bytes) {
    if (!bytes) return "0 B";
    const k = 1024;
    const sizes = ["B", "KB", "MB", "GB"];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + " " + sizes[i];
  }

  function fmtRto(ms) {
    if (ms === null || ms === undefined) return "--";
    return `${ms.toLocaleString()} ms (${(ms / 1000).toFixed(2)} s)`;
  }

  function preserveScroll(elId, renderFn) {
    const el = document.getElementById(elId);
    if (!el) return;
    const top = el.scrollTop;
    renderFn(el);
    el.scrollTop = top;
  }

  async function fetchJSON(url, options = {}) {
    const res = await fetch(url, options);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Request failed");
    return data;
  }

  function renderSidebar() {
    const nav = document.getElementById("sidebar-nav");
    nav.innerHTML = NAV_ITEMS.map((item) => {
      const isActive = activeSection === item.id;
      const cls = isActive
        ? "bg-blue-600/15 text-white border-l-2 border-l-sky-400 border-y border-r border-blue-500/30 font-semibold"
        : "text-slate-400 hover:text-slate-100 hover:bg-elevated/70 border border-transparent";
      return `
        <a href="#${item.id}" onclick="setSection('${item.id}'); return false;" class="flex items-center gap-3 px-3 py-2 rounded-lg text-[13px] transition ${cls}">
          <svg class="w-4 h-4 shrink-0 ${isActive ? "text-sky-400" : "text-slate-400"}" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" d="${item.icon}"></path>
          </svg>
          <span>${item.label}</span>
        </a>`;
    }).join("");
  }

  function setSection(sectionId) {
    const found = NAV_ITEMS.find((n) => n.id === sectionId) || NAV_ITEMS[0];
    activeSection = found.id;
    window.history.replaceState(null, "", "#" + activeSection);
    document.getElementById("page-title").textContent = found.label;
    document.getElementById("page-subtitle").textContent = found.subtitle;
    const bc = document.getElementById("page-breadcrumb");
    if (bc) bc.textContent = found.label;

    document.querySelectorAll("main section[data-section]").forEach((sec) => {
      const tags = (sec.getAttribute("data-section") || "").split(/\s+/);
      sec.classList.toggle("hidden", !tags.includes(activeSection));
    });

    renderSidebar();
    toggleMobileSidebar(false);
  }

  function toggleMobileSidebar(open) {
    const sb = document.getElementById("sidebar");
    const bd = document.getElementById("sidebar-backdrop");
    if (open) {
      sb.classList.remove("-translate-x-full");
      bd.classList.remove("hidden");
    } else {
      sb.classList.add("-translate-x-full");
      bd.classList.add("hidden");
    }
  }

  function statusBadgeHtml(status) {
    if (status === "healthy") return '<span class="px-2 py-0.5 rounded-full text-[11px] font-medium bg-emerald-500/15 text-emerald-300 border border-emerald-500/40">Healthy</span>';
    if (status === "degraded") return '<span class="px-2 py-0.5 rounded-full text-[11px] font-medium bg-amber-500/15 text-amber-300 border border-amber-500/40">Warning</span>';
    if (status === "down") return '<span class="px-2 py-0.5 rounded-full text-[11px] font-medium bg-rose-500/15 text-rose-300 border border-rose-500/40">Critical</span>';
    return '<span class="px-2 py-0.5 rounded-full text-[11px] font-medium bg-slate-800 text-slate-300 border border-borderc">Unavailable</span>';
  }

  // ================= OVERVIEW & DATABASES =================
  function renderOverviewDbCards() {
    const container = document.getElementById("overview-db-cards");
    const drSummary = document.getElementById("overview-dr-summary");
    if (!container) return;
    if (!cachedDatabases.length) {
      container.innerHTML = '<div class="col-span-2 rounded-xl border border-borderc bg-panel p-5 text-center text-xs text-slate-500">No databases discovered.</div>';
      if (drSummary) drSummary.innerHTML = '<div class="text-slate-500">Unavailable</div>';
      return;
    }

    const dbIcon = '<svg class="w-4 h-4 text-sky-400 shrink-0" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/><path d="M3 12c0 1.66 4 3 9 3s9-1.34 9-3"/></svg>';
    const serverIcon = '<svg class="w-3.5 h-3.5 text-slate-400 shrink-0" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><rect x="2" y="3" width="20" height="8" rx="2"/><rect x="2" y="13" width="20" height="8" rx="2"/><line x1="6" y1="7" x2="6.01" y2="7"/><line x1="6" y1="17" x2="6.01" y2="17"/></svg>';

    container.innerHTML = cachedDatabases.map((db) => {
      const p = (db.nodes && db.nodes.primary) || {};
      const s = (db.nodes && db.nodes.standby) || null;
      const pStatus = p.reachable ? (p.role || "PRIMARY") : "DOWN";
      const sStatus = s ? (s.reachable ? (s.role || "STANDBY") : "DOWN") : null;
      const lagText = db.engine === "postgresql"
        ? `${db.rpo_lag_sec}s (${db.rpo_lag_bytes ?? 0} B)`
        : `${db.rpo_lag_sec}s (${db.replication_state})`;

      const bkpStatus = !db.last_backup
        ? '<span class="text-slate-400">No backup yet</span>'
        : db.last_backup.verified
          ? `<span class="inline-flex items-center gap-1 text-emerald-300 font-medium"><svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M22 11.08V12a10 10 0 11-5.93-9.14"/><path stroke-linecap="round" stroke-linejoin="round" d="M22 4L12 14.01l-3-3"/></svg>Verified (${db.last_backup.assurance_score}%)</span>`
          : '<span class="inline-flex items-center gap-1 text-amber-300 font-medium"><svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>Unverified</span>';

      const secondNodeCell = s
        ? `<div class="py-2 flex items-center justify-between gap-2">
             <span class="text-slate-400">Standby Node</span>
             <span class="font-mono text-xs ${s.reachable ? "text-slate-200" : "text-rose-400"}">${sStatus}</span>
           </div>`
        : `<div class="py-2 flex items-center justify-between gap-2">
             <span class="text-slate-400">Binlog</span>
             <span class="font-mono text-xs text-slate-200 truncate">${p.latest_binlog || "ROW"}</span>
           </div>`;

      return `
        <div class="rounded-lg border border-borderc bg-panel p-4 space-y-2">
          <div class="flex items-center justify-between gap-2 pb-2 border-b border-borderc">
            <div class="flex items-center gap-2 min-w-0">
              ${dbIcon}
              <div class="min-w-0">
                <h3 class="text-sm font-semibold text-white truncate">${db.name}</h3>
                <p class="text-xs text-slate-500 font-mono truncate">${db.engine} · ${db.db_name} · ${db.table_count} tables</p>
              </div>
            </div>
            ${statusBadgeHtml(db.status)}
          </div>
          <div class="divide-y divide-borderc/60 text-xs">
            <div class="py-2 flex items-center justify-between gap-2">
              <span class="text-slate-400">Primary Node</span>
              <span class="font-mono ${p.reachable ? "text-emerald-400" : "text-rose-400"}">${pStatus}</span>
            </div>
            ${secondNodeCell}
            <div class="py-2 flex items-center justify-between gap-2">
              <span class="text-slate-400">Replication Lag</span>
              <span class="font-mono text-slate-200 truncate">${lagText}</span>
            </div>
            <div class="py-2 flex items-center justify-between gap-2">
              <span class="text-slate-400">Latest Backup</span>
              ${bkpStatus}
            </div>
          </div>
        </div>`;
    }).join("");

    if (drSummary) {
      drSummary.innerHTML = cachedDatabases.map((db) => {
        const cr = db.cold_readiness;
        const score = cr ? `${cr.score}%` : "--%";
        const ok = cr && cr.ready;
        return `
          <div class="rounded-lg bg-elevated/70 border border-borderc px-3 py-2.5 flex items-center justify-between gap-2">
            <div class="min-w-0">
              <div class="font-medium text-slate-200 truncate">${db.name}</div>
              <div class="text-[11px] text-slate-400">${db.strategies.join(" / ")}</div>
            </div>
            <span class="px-2 py-0.5 rounded-full text-[11px] font-semibold ${ok ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/40" : "bg-amber-500/15 text-amber-300 border border-amber-500/40"}">${score}</span>
          </div>`;
      }).join("");
    }
  }

  function renderOverviewRecentActivity() {
    const box = document.getElementById("overview-recent-activity");
    if (!box) return;
    const events = [];
    for (const r of cachedRecoveries.slice(0, 3)) {
      events.push({
        ts: r.created_at,
        kind: r.status === "SUCCESS" || r.status === "NOOP" ? "ok" : "err",
        title: `${r.strategy} recovery (${r.db_id}) — ${r.status}`,
        detail: `Measured RTO: ${fmtRto(r.rto_ms)}`,
      });
    }
    for (const b of cachedBackups.slice(0, 3)) {
      events.push({
        ts: b.created_at,
        kind: b.verified ? "ok" : "warn",
        title: `Backup ${b.id} (${b.engine})`,
        detail: b.verified ? `Verified (${b.assurance_score}%) • ${fmtBytes(b.size_bytes)}` : `Completed (${fmtBytes(b.size_bytes)})`,
      });
    }
    events.sort((a, b) => (b.ts || "").localeCompare(a.ts || ""));
    const top3 = events.slice(0, 3);
    if (!top3.length) {
      box.innerHTML = '<div class="py-5 text-center text-slate-500">No recent backup or recovery activity recorded yet.</div>';
      return;
    }
    const iconFor = (k) => {
      if (k === "ok") return '<svg class="w-4 h-4 text-emerald-400 shrink-0" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M22 11.08V12a10 10 0 11-5.93-9.14"/><path stroke-linecap="round" stroke-linejoin="round" d="M22 4L12 14.01l-3-3"/></svg>';
      if (k === "warn") return '<svg class="w-4 h-4 text-amber-400 shrink-0" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>';
      return '<svg class="w-4 h-4 text-rose-400 shrink-0" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>';
    };
    box.innerHTML = top3.map((ev) => `
      <div class="py-2.5 flex items-center justify-between gap-3">
        <div class="flex items-center gap-2.5 min-w-0">
          ${iconFor(ev.kind)}
          <div class="min-w-0">
            <div class="text-slate-200 font-medium truncate">${ev.title}</div>
            <div class="text-[11px] text-slate-400 truncate">${ev.detail}</div>
          </div>
        </div>
        <span class="font-mono text-[11px] text-slate-500 shrink-0">${ev.ts}</span>
      </div>`).join("");
  }

  function renderRecoveryModes() {
    const grid = document.getElementById("recovery-modes-grid");
    if (!grid) return;
    const pg = cachedDatabases.find((d) => d.id === "pg-cluster");
    const my = cachedDatabases.find((d) => d.id === "mysql-prod");
    const runningCold = cachedColdEnvs.filter((e) => e.status === "RUNNING").length;
    const pgState = pg ? (pg.ha_state || "UNKNOWN") : "Unavailable";
    const pgLag = pg ? `${pg.rpo_lag_sec}s (${pg.rpo_lag_bytes ?? 0} B)` : "--";
    const coldScore = pg && pg.cold_readiness ? `${pg.cold_readiness.score}%` : "--";

    grid.innerHTML = `
      <div class="rounded-xl border border-blue-500/30 bg-panel p-4 flex flex-col justify-between space-y-4">
        <div class="space-y-2">
          <div class="flex items-center justify-between">
            <span class="px-2 py-0.5 rounded text-[11px] font-semibold bg-blue-600/20 text-sky-300 border border-blue-500/40">HOT • HA FAILOVER</span>
            <span class="text-xs font-mono text-slate-400">${pgState}</span>
          </div>
          <h3 class="text-base font-semibold text-white">High Availability Promotion</h3>
          <p class="text-xs text-slate-400 leading-relaxed">Fences the original primary before promoting the streaming PostgreSQL standby, preventing split-brain.</p>
          <div class="text-xs text-slate-300 pt-1">Replication Lag: <span class="font-mono text-sky-300">${pgLag}</span></div>
        </div>
        <button onclick="setSection('hot')" class="w-full px-3 py-2 rounded-lg text-xs font-semibold bg-blue-600 hover:bg-blue-500 text-white transition">Open HOT Failover Console →</button>
      </div>

      <div class="rounded-xl border border-sky-500/30 bg-panel p-4 flex flex-col justify-between space-y-4">
        <div class="space-y-2">
          <div class="flex items-center justify-between">
            <span class="px-2 py-0.5 rounded text-[11px] font-semibold bg-sky-500/15 text-sky-300 border border-sky-500/40">WARM • PITR</span>
            <span class="text-xs text-slate-400">PG WAL + MySQL Binlog</span>
          </div>
          <h3 class="text-base font-semibold text-white">Point-in-Time Recovery</h3>
          <p class="text-xs text-slate-400 leading-relaxed">Restores a base backup into an isolated container and replays WAL segments or MySQL binlogs to a target timestamp.</p>
          <div class="text-xs text-slate-300 pt-1">Supported: <span class="text-slate-200">${pg ? "PG16" : "--"} • ${my ? "MySQL8" : "--"}</span></div>
        </div>
        <button onclick="setSection('warm')" class="w-full px-3 py-2 rounded-lg text-xs font-semibold bg-elevated hover:bg-blue-600/25 text-sky-300 border border-blue-500/40 transition">Open WARM PITR Workbench →</button>
      </div>

      <div class="rounded-xl border border-indigo-500/30 bg-panel p-4 flex flex-col justify-between space-y-4">
        <div class="space-y-2">
          <div class="flex items-center justify-between">
            <span class="px-2 py-0.5 rounded text-[11px] font-semibold bg-indigo-500/15 text-indigo-300 border border-indigo-500/40">COLD • ISOLATED DR</span>
            <span class="text-xs font-mono text-slate-300">Readiness: ${coldScore}</span>
          </div>
          <h3 class="text-base font-semibold text-white">Independent Cold Recovery</h3>
          <p class="text-xs text-slate-400 leading-relaxed">Provisions a fresh isolated container and dedicated volume from MinIO S3 and validates schema and row counts.</p>
          <div class="text-xs text-slate-300 pt-1">Active Environments: <span class="font-mono text-indigo-300">${runningCold}</span></div>
        </div>
        <button onclick="setSection('cold')" class="w-full px-3 py-2 rounded-lg text-xs font-semibold bg-elevated hover:bg-indigo-600/25 text-indigo-300 border border-indigo-500/40 transition">Open COLD DR Console →</button>
      </div>
    `;
  }

  // ================= DEDICATED: COLD READINESS & ENVS =================
  function renderReadinessPanel() {
    const sel = document.getElementById("readiness-db-select");
    const box = document.getElementById("readiness-factors");
    if (!sel || !box) return;
    const db = cachedDatabases.find((d) => d.id === sel.value);
    if (!db || !db.cold_readiness) {
      box.innerHTML = '<div class="text-slate-500 py-3">Readiness data unavailable for selected database.</div>';
      return;
    }
    const r = db.cold_readiness;
    const rows = (r.factors || []).map((f) => {
      const pct = f.max ? Math.min(100, Math.round((f.points / f.max) * 100)) : 0;
      return `
      <div class="rounded-lg bg-elevated border border-borderc px-3 py-2.5 space-y-1.5" title="${f.detail}">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 min-w-0">
            <span class="w-2 h-2 rounded-full shrink-0 ${f.ok ? "bg-emerald-400" : "bg-rose-400"}"></span>
            <span class="text-slate-200 font-medium capitalize">${f.factor.replace(/_/g, " ")}</span>
            <span class="text-xs text-slate-400 truncate hidden sm:inline">(${f.detail})</span>
          </div>
          <span class="font-mono text-xs shrink-0 ${f.ok ? "text-emerald-300" : "text-slate-400"}">${f.points}/${f.max}</span>
        </div>
        <div class="h-1.5 w-full rounded-full bg-navy overflow-hidden">
          <div class="h-full rounded-full ${f.ok ? "bg-emerald-500" : "bg-amber-500"}" style="width: ${pct}%"></div>
        </div>
      </div>`;
    }).join("");
    box.innerHTML = `
      <div class="flex items-center justify-between pb-1">
        <span class="text-slate-300">Overall Score: <strong class="text-lg text-white">${r.score}%</strong></span>
        <span class="px-2.5 py-0.5 rounded-full text-xs font-semibold ${r.ready ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/40" : "bg-amber-500/15 text-amber-300 border border-amber-500/40"}">${r.ready ? "DR Ready" : "Needs Attention"}</span>
      </div>
      ${rows}`;
  }

  function populateColdBackups() {
    const dbSel = document.getElementById("cold-db");
    const bkpSel = document.getElementById("cold-backup");
    if (!dbSel || !bkpSel) return;
    const curVal = bkpSel.value;
    const matching = cachedBackups.filter((b) => b.db_id === dbSel.value);
    bkpSel.innerHTML = '<option value="">Latest backup</option>' +
      matching.map((b) => `<option value="${b.id}">${b.id} (${b.verified ? "Verified" : "Unverified"})</option>`).join("");
    if (curVal && matching.some((b) => b.id === curVal)) bkpSel.value = curVal;
  }

  async function previewColdPlan(btnEl = null) {
    const btn = btnEl || document.getElementById("btn-cold-preview");
    return withActionLock("cold-preview", btn, "Checking...", async () => {
      const box = document.getElementById("cold-plan-box");
      box.classList.remove("hidden");
      box.innerHTML = '<div class="text-slate-400">Validating backup integrity and environment name...</div>';
      try {
        const res = await fetchJSON("/api/recover/plan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            db_id: document.getElementById("cold-db").value,
            strategy: "COLD",
            backup_id: document.getElementById("cold-backup").value || null,
            env_name: document.getElementById("cold-env-name").value || null,
          }),
        });
        const p = res.plan;
        const badge = p.can_proceed
          ? '<span class="px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 font-semibold">READY</span>'
          : '<span class="px-2 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/40 font-semibold">BLOCKED</span>';
        const blockers = p.blockers && p.blockers.length ? `<div class="text-rose-300">Blockers: ${p.blockers.join("; ")}</div>` : '<div class="text-emerald-300">Backup integrity and prerequisites verified.</div>';
        box.innerHTML = `
          <div class="flex items-center justify-between"><span class="font-semibold text-sky-300">COLD Plan (${p.engine})</span>${badge}</div>
          <div class="text-slate-300">Backup: <code>${p.selected_backup || "None"}</code> (${fmtBytes(p.backup_size_bytes)}) • ${p.verification_status}</div>
          ${blockers}`;
      } catch (err) {
        box.innerHTML = `<div class="text-rose-400">Plan check failed: ${err.message}</div>`;
      }
    });
  }

  async function executeColdFromPage(btnEl = null) {
    const btn = btnEl || document.getElementById("btn-cold-execute");
    return withActionLock("cold-exec", btn, "Provisioning...", async () => {
      const logEl = document.getElementById("cold-exec-log");
      const dbId = document.getElementById("cold-db").value;
      logEl.innerHTML = `<div class="text-sky-300">[START] Provisioning isolated COLD environment for ${dbId}...</div>`;
      try {
        const res = await fetchJSON("/api/recover", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            db_id: dbId,
            strategy: "COLD",
            backup_id: document.getElementById("cold-backup").value || null,
            env_name: document.getElementById("cold-env-name").value || null,
          }),
        });
        const rec = res.recovery;
        logEl.innerHTML = rec.steps.map((s) => `<div class="text-emerald-300">${s}</div>`).join("");
        showToast(`COLD environment provisioned in ${fmtRto(rec.rto_ms)}`, "success");
        await refreshAll();
      } catch (err) {
        logEl.innerHTML += `<div class="text-rose-400">ERROR: ${err.message}</div>`;
        showToast(err.message, "error");
      }
    });
  }

  function renderColdEnvsTable() {
    const tbody = document.getElementById("cold-envs-table");
    const filterEl = document.getElementById("cold-filter-status");
    if (!tbody) return;
    const stFilter = filterEl ? filterEl.value : "all";
    const items = cachedColdEnvs.filter((e) => stFilter === "all" || e.status === stFilter);
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="py-4 text-center text-slate-500">No COLD recovery environments match the selected filter.</td></tr>';
      return;
    }
    tbody.innerHTML = items.map((e) => {
      const stCls = e.status === "RUNNING"
        ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/40"
        : e.status === "CLEANED_UP"
          ? "bg-elevated text-slate-400 border-borderc"
          : "bg-rose-500/15 text-rose-300 border-rose-500/40";
      const valText = e.validation && e.validation.table_count !== undefined
        ? `${e.validation.table_count} tables / ${e.validation.total_rows} rows`
        : (e.validation && e.validation.error ? "Failed" : "--");
      const cleanupBtn = e.status === "RUNNING"
        ? `<button onclick="confirmAction('Cleanup COLD Environment', 'Remove isolated container ${e.container_name} and volume ${e.volume_name}?', () => cleanupColdEnv('${e.id}', this))" class="px-2.5 py-1 rounded text-xs font-medium bg-rose-600/20 hover:bg-rose-600/35 text-rose-300 border border-rose-500/40">Cleanup</button>`
        : '<span class="text-slate-500">—</span>';
      return `
        <tr class="hover:bg-elevated/50">
          <td class="py-2.5 px-3 font-medium text-slate-200">${e.env_name}</td>
          <td class="py-2.5 px-3 text-slate-300">${e.engine} ${e.engine_version}</td>
          <td class="py-2.5 px-3 font-mono text-slate-400">${e.container_name}<br/><span class="text-xs text-slate-500">vol: ${e.volume_name}</span></td>
          <td class="py-2.5 px-3 font-mono text-sky-300">127.0.0.1:${e.host_port}<br/><span class="text-xs text-slate-400">${e.backup_id}</span></td>
          <td class="py-2.5 px-3 text-slate-300">${valText}</td>
          <td class="py-2.5 px-3"><span class="px-2 py-0.5 rounded-full text-xs border ${stCls}">${e.status}</span></td>
          <td class="py-2.5 px-3 text-right">${cleanupBtn}</td>
        </tr>`;
    }).join("");
  }

  // ================= DEDICATED: HOT FAILOVER PAGE =================
  function renderHotTopology() {
    const panel = document.getElementById("hot-topology-panel");
    if (!panel || !cachedHaHealth) return;
    const h = cachedHaHealth;
    const cs = h.cluster_state || {};
    const p = h.primary || {};
    const s = h.standby || {};
    const rep = p.replication || {};
    const fencedText = (cs.fenced_nodes && cs.fenced_nodes.length) ? cs.fenced_nodes.join(", ") : "None";
    const splitBanner = h.split_brain_detected
      ? `<div class="rounded-lg border border-rose-500/50 bg-rose-950/40 px-3 py-2 text-xs text-rose-200">Split-Brain Detected: writable primaries = ${h.writable_primaries.join(", ")}. Run Preflight &amp; Failover or Failback.</div>`
      : "";

    panel.innerHTML = `
      <div class="flex items-center justify-between flex-wrap gap-2">
        <div>
          <h2 class="text-base font-semibold text-white">PostgreSQL HA Topology &amp; Replication Health</h2>
          <p class="text-xs text-slate-400">Live state from <code class="text-slate-300">/api/ha/status</code> • Threshold: ${fmtBytes(h.max_acceptable_lag_bytes)} / ${h.max_acceptable_lag_sec}s</p>
        </div>
        <div class="flex items-center gap-2 text-xs">
          <span class="px-2.5 py-1 rounded-full font-mono bg-elevated border border-borderc text-sky-300">State: ${cs.state || "UNKNOWN"}</span>
          <span class="px-2.5 py-1 rounded-full font-mono bg-elevated border border-borderc text-slate-300">Fenced: ${fencedText}</span>
        </div>
      </div>
      ${splitBanner}
      <div class="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
        <div class="rounded-lg border border-borderc bg-elevated/70 p-3.5 space-y-2">
          <div class="flex items-center justify-between">
            <span class="font-semibold text-white">Active Primary: <code class="text-sky-300">${p.container || cs.active_primary}</code></span>
            <span class="px-2 py-0.5 rounded-full text-[11px] ${p.writable ? "bg-emerald-500/15 text-emerald-300 border border-emerald-500/40" : "bg-rose-500/15 text-rose-300 border border-rose-500/40"}">${p.writable ? "Writable" : (p.running ? "Read-Only" : "Stopped / Fenced")}</span>
          </div>
          <div class="grid grid-cols-2 gap-1.5 text-slate-300 font-mono text-[11px]">
            <div>current_lsn: ${p.current_lsn || "N/A"}</div>
            <div>sync_state: ${rep.sync_state || "N/A"}</div>
            <div>sent_lsn: ${rep.sent_lsn || "N/A"}</div>
            <div>replay_lsn: ${rep.replay_lsn || "N/A"}</div>
          </div>
        </div>
        <div class="rounded-lg border border-borderc bg-elevated/70 p-3.5 space-y-2">
          <div class="flex items-center justify-between">
            <span class="font-semibold text-white">Target Standby: <code class="text-indigo-300">${s.container || cs.standby_node}</code></span>
            <span class="px-2 py-0.5 rounded-full text-[11px] ${s.in_recovery ? "bg-sky-500/15 text-sky-300 border border-sky-500/40" : "bg-amber-500/15 text-amber-300 border border-amber-500/40"}">${s.reachable ? (s.in_recovery ? "In Recovery (Replica)" : "Promoted / Writable") : "Unreachable"}</span>
          </div>
          <div class="grid grid-cols-2 gap-1.5 text-slate-300 font-mono text-[11px]">
            <div>receive_lsn: ${s.receive_lsn || "N/A"}</div>
            <div>replay_lsn: ${s.replay_lsn || "N/A"}</div>
            <div>wal_receiver: ${s.wal_receiver_status || "N/A"}</div>
            <div>lag: ${h.lag_bytes} B / ${h.lag_sec}s</div>
          </div>
        </div>
      </div>`;
  }

  async function previewHotPreflight(btnEl = null) {
    const btn = btnEl || document.getElementById("btn-hot-preflight");
    return withActionLock("hot-preflight", btn, "Checking...", async () => {
      const box = document.getElementById("hot-preflight-box");
      box.classList.remove("hidden");
      box.innerHTML = '<div class="text-slate-400">Evaluating primary fencing and standby replication health...</div>';
      try {
        const res = await fetchJSON("/api/recover/plan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            db_id: "pg-cluster",
            strategy: "HOT",
            allow_data_loss: document.getElementById("hot-allow-loss").checked,
          }),
        });
        const p = res.plan;
        const h = p.ha_preflight || {};
        const badge = p.can_proceed
          ? '<span class="px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 font-semibold">READY</span>'
          : '<span class="px-2 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/40 font-semibold">BLOCKED</span>';
        const blockers = p.blockers && p.blockers.length ? `<div class="text-rose-300">Blockers: ${p.blockers.join("; ")}</div>` : '<div class="text-emerald-300">Fencing &amp; standby checks passed.</div>';
        const warnings = p.warnings && p.warnings.length ? `<div class="text-amber-300">${p.warnings.join(" | ")}</div>` : "";
        box.innerHTML = `
          <div class="flex items-center justify-between"><span class="font-semibold text-sky-300">Preflight Readiness (${p.validation_status})</span>${badge}</div>
          <div class="text-slate-300">Est. Potential Data Loss: ${h.estimated_potential_data_loss || "0 bytes"} • Fencing Required: ${h.fencing_required ? "YES" : "No"}</div>
          ${warnings}${blockers}`;
      } catch (err) {
        box.innerHTML = `<div class="text-rose-400">Preflight failed: ${err.message}</div>`;
      }
    });
  }

  async function executeHotFromPage(btnEl = null) {
    const btn = btnEl || document.getElementById("btn-hot-execute");
    return withActionLock("hot-exec", btn, "Failing over...", async () => {
      const logEl = document.getElementById("hot-exec-log");
      logEl.innerHTML = '<div class="text-sky-300">[START] Running fencing &amp; promotion workflow...</div>';
      try {
        const res = await fetchJSON("/api/recover", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            db_id: "pg-cluster",
            strategy: "HOT",
            allow_data_loss: document.getElementById("hot-allow-loss").checked,
          }),
        });
        const rec = res.recovery;
        logEl.innerHTML = rec.steps.map((s) => `<div class="text-emerald-300">${s}</div>`).join("");
        showToast(`HOT failover ${rec.status} in ${fmtRto(rec.rto_ms)}`, "success");
        await refreshAll();
      } catch (err) {
        logEl.innerHTML += `<div class="text-rose-400">ERROR: ${err.message}</div>`;
        showToast(err.message, "error");
      }
    });
  }

  // ================= DEDICATED: WARM PITR PAGE =================
  function onWarmDbChange() {
    const dbId = document.getElementById("warm-db").value;
    document.getElementById("warm-mysql-positions").classList.toggle("hidden", dbId !== "mysql-prod");
    populateWarmBackups();
  }

  function populateWarmBackups() {
    const dbSel = document.getElementById("warm-db");
    const bkpSel = document.getElementById("warm-backup");
    if (!dbSel || !bkpSel) return;
    const dbId = dbSel.value;
    const cur = bkpSel.value;
    const pitrType = dbId === "pg-cluster" ? "pg_basebackup" : "mysql_pitr_full";
    const matching = cachedBackups.filter((b) => b.db_id === dbId && b.backup_type === pitrType);
    bkpSel.innerHTML = '<option value="">Auto-select latest PITR base backup</option>' +
      matching.map((b) => `<option value="${b.id}">${b.id} (${b.created_at})</option>`).join("");
    if (cur && matching.some((b) => b.id === cur)) bkpSel.value = cur;
  }

  function useTimelineForWarm(dbId, ts, eventId = null, logRef = "") {
    selectedTimelineId = eventId;
    document.getElementById("warm-db").value = dbId;
    onWarmDbChange();
    document.getElementById("warm-target").value = ts;
    const badge = document.getElementById("warm-selected-badge");
    if (badge) {
      badge.textContent = `Selected target: ${ts}${logRef ? " (" + logRef + ")" : ""}`;
      badge.classList.remove("hidden");
    }
    renderTimelineList();
    setSection("warm");
    showToast(`Populated WARM PITR target: ${ts}`, "info");
  }

  async function previewWarmPlan(btnEl = null) {
    const btn = btnEl || document.getElementById("btn-warm-preview");
    return withActionLock("warm-preview", btn, "Checking...", async () => {
      const box = document.getElementById("warm-plan-box");
      box.classList.remove("hidden");
      box.innerHTML = '<div class="text-slate-400">Checking base backup, SHA-256, and WAL/Binlog continuity...</div>';
      const sp = document.getElementById("warm-start-pos").value;
      const ep = document.getElementById("warm-stop-pos").value;
      try {
        const res = await fetchJSON("/api/recover/plan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            db_id: document.getElementById("warm-db").value,
            strategy: "WARM",
            backup_id: document.getElementById("warm-backup").value || null,
            target_point: document.getElementById("warm-target").value || null,
            start_position: sp ? parseInt(sp, 10) : null,
            stop_position: ep ? parseInt(ep, 10) : null,
          }),
        });
        const p = res.plan;
        const badge = p.can_proceed
          ? '<span class="px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 font-semibold">READY</span>'
          : '<span class="px-2 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/40 font-semibold">BLOCKED</span>';
        const blockers = p.blockers && p.blockers.length ? `<div class="text-rose-300">Blockers: ${p.blockers.join("; ")}</div>` : '<div class="text-emerald-300">WAL/Binlog continuity verified.</div>';
        box.innerHTML = `
          <div class="flex items-center justify-between"><span class="font-semibold text-sky-300">PITR Plan (${p.engine})</span>${badge}</div>
          <div class="text-slate-300">Base: <code>${p.selected_backup || "None"}</code> • Logs: ${p.log_availability} (${(p.required_logs || []).length})</div>
          ${blockers}`;
      } catch (err) {
        box.innerHTML = `<div class="text-rose-400">Plan check failed: ${err.message}</div>`;
      }
    });
  }

  async function executeWarmFromPage(btnEl = null) {
    const btn = btnEl || document.getElementById("btn-warm-execute");
    return withActionLock("warm-exec", btn, "Restoring...", async () => {
      const logEl = document.getElementById("warm-exec-log");
      const dbId = document.getElementById("warm-db").value;
      const sp = document.getElementById("warm-start-pos").value;
      const ep = document.getElementById("warm-stop-pos").value;
      logEl.innerHTML = `<div class="text-sky-300">[START] Provisioning isolated PITR container for ${dbId}...</div>`;
      try {
        const res = await fetchJSON("/api/recover", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            db_id: dbId,
            strategy: "WARM",
            backup_id: document.getElementById("warm-backup").value || null,
            target_point: document.getElementById("warm-target").value || null,
            start_position: sp ? parseInt(sp, 10) : null,
            stop_position: ep ? parseInt(ep, 10) : null,
          }),
        });
        const rec = res.recovery;
        logEl.innerHTML = rec.steps.map((s) => `<div class="text-emerald-300">${s}</div>`).join("");
        showToast(`WARM PITR ${rec.status} in ${fmtRto(rec.rto_ms)}`, "success");
        await refreshAll();
      } catch (err) {
        logEl.innerHTML += `<div class="text-rose-400">ERROR: ${err.message}</div>`;
        showToast(err.message, "error");
      }
    });
  }

  // ================= LOADERS & TABLES =================
  async function loadDatabases() {
    const data = await fetchJSON("/api/databases");
    const snap = JSON.stringify(data);
    if (snap === lastSnapshots.databases) return;
    lastSnapshots.databases = snap;
    cachedDatabases = data.databases || [];
    const kpis = data.kpis;
    const healthyCount = cachedDatabases.filter((d) => d.status === "healthy").length;
    const readinessScores = cachedDatabases.map((d) => d.cold_readiness && d.cold_readiness.score).filter((v) => typeof v === "number");
    const avgReadiness = readinessScores.length ? Math.round(readinessScores.reduce((a, b) => a + b, 0) / readinessScores.length) : null;

    document.getElementById("kpi-total-dbs").textContent = kpis.total_databases ?? "--";
    document.getElementById("kpi-healthy-dbs").textContent = `${healthyCount} / ${kpis.total_databases}`;
    document.getElementById("kpi-healthy-dbs-sub").textContent = `Max replication lag: ${kpis.current_rpo_sec}s`;
    document.getElementById("kpi-verified-bkps").textContent = `${kpis.verified_backups} / ${kpis.total_backups}`;
    document.getElementById("kpi-verified-bkps-sub").textContent = `${kpis.verified_backups} verified of ${kpis.total_backups} total • Score: ${kpis.verification_score}%`;
    document.getElementById("kpi-readiness").textContent = avgReadiness !== null ? `${avgReadiness}%` : "--%";
    document.getElementById("kpi-readiness-sub").textContent = kpis.last_rto_ms !== null
      ? `5-factor DR avg • Last RTO: ${fmtRto(kpis.last_rto_ms)}`
      : "5-factor DR avg • No recovery run yet";

    const allHealthy = healthyCount === cachedDatabases.length && cachedDatabases.length > 0;
    const pill = document.getElementById("system-health-pill");
    const sideDot = document.getElementById("sidebar-health-dot");
    if (allHealthy) {
      pill.innerHTML = '<span class="w-2 h-2 rounded-full bg-emerald-400"></span> All Systems Operational';
      sideDot.innerHTML = '<span class="w-2 h-2 rounded-full bg-emerald-400"></span> Healthy';
    } else {
      pill.innerHTML = '<span class="w-2 h-2 rounded-full bg-amber-400"></span> Degraded / Attention';
      sideDot.innerHTML = '<span class="w-2 h-2 rounded-full bg-amber-400"></span> Degraded';
    }

    const minioBadge = document.getElementById("minio-badge");
    minioBadge.innerHTML = kpis.minio_connected
      ? '<span class="w-2 h-2 rounded-full bg-emerald-400"></span> MinIO S3: Online'
      : '<span class="w-2 h-2 rounded-full bg-amber-400"></span> MinIO S3: Local Mirror';

    document.getElementById("db-matrix").innerHTML = cachedDatabases.map((db) => {
      const nodeRows = Object.entries(db.nodes || {}).map(([roleLabel, n]) => {
        const actualRole = n.role || "DOWN";
        const roleTag = actualRole === "PRIMARY"
          ? '<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-blue-600/20 text-sky-300 border border-blue-500/40">PRIMARY • Read-Write</span>'
          : actualRole === "STANDBY"
            ? '<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-indigo-500/15 text-indigo-300 border border-indigo-500/40">STANDBY • Read-Only</span>'
            : '<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-rose-500/15 text-rose-300 border border-rose-500/40">DOWN</span>';
        return `
          <div class="flex items-center justify-between text-xs bg-elevated border border-borderc rounded-lg px-3 py-2">
            <div class="flex items-center gap-2">
              <span class="w-2 h-2 rounded-full ${n.reachable ? "bg-emerald-400" : "bg-rose-500"}"></span>
              <span class="font-semibold text-slate-200 uppercase">${roleLabel}</span>
              <span class="text-slate-400 font-mono">${n.host}:${n.port}</span>
            </div>
            ${roleTag}
          </div>`;
      }).join("");

      const lagDisplay = db.engine === "postgresql"
        ? `${db.rpo_lag_sec}s (${db.rpo_lag_bytes ?? 0} B)`
        : `${db.rpo_lag_sec}s (${db.replication_state})`;

      const bkpBadge = !db.last_backup
        ? '<span class="px-2 py-0.5 rounded-full text-[10px] font-medium bg-elevated text-slate-400 border border-borderc">No Backup</span>'
        : db.last_backup.verified
          ? `<span class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-500/15 text-emerald-300 border border-emerald-500/40">VERIFIED (${db.last_backup.assurance_score}%)</span>`
          : '<span class="px-2 py-0.5 rounded-full text-[10px] font-medium bg-amber-500/15 text-amber-300 border border-amber-500/40">UNVERIFIED</span>';

      const rejoinBtn = (db.ha_state === "REJOIN_REQUIRED" || db.split_brain_detected)
        ? `<button onclick="confirmAction('Rejoin Old Primary', 'Safely rejoin the fenced primary as a read-only standby?', () => rejoinOldPrimary(this))" class="px-2.5 py-1.5 rounded-lg text-xs font-semibold bg-amber-600/25 hover:bg-amber-600/40 text-amber-300 border border-amber-500/40">Rejoin Old Primary</button>`
        : "";

      return `
        <div class="rounded-xl border border-borderc bg-panel p-4 flex flex-col justify-between gap-3.5 h-full">
          <div class="space-y-3">
            <div class="flex items-start justify-between gap-2">
              <div>
                <div class="flex items-center gap-2 flex-wrap">
                  <h3 class="text-base font-semibold text-white">${db.name}</h3>
                  ${statusBadgeHtml(db.status)}
                  ${db.ha_state ? `<span class="px-2 py-0.5 rounded text-[10px] font-mono bg-elevated text-sky-300 border border-borderc">${db.ha_state}</span>` : ""}
                </div>
                <p class="text-xs text-slate-400 mt-0.5">Engine: ${db.engine} • DB: <code class="text-slate-300">${db.db_name}</code> • ${db.table_count} tables</p>
              </div>
            </div>
            <div class="space-y-2">${nodeRows}</div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
              <div class="rounded-lg bg-elevated/70 border border-borderc px-3 py-2 flex items-center justify-between gap-2">
                <span class="text-slate-400">Replication Lag</span>
                <strong class="text-sky-300 font-mono truncate">${lagDisplay}</strong>
              </div>
              <div class="rounded-lg bg-elevated/70 border border-borderc px-3 py-2 flex items-center justify-between gap-2">
                <span class="text-slate-400 truncate" title="${db.last_backup ? db.last_backup.id : "None"}">Last Backup</span>
                ${bkpBadge}
              </div>
            </div>
          </div>
          <div class="flex flex-wrap items-center justify-end gap-2 pt-3 border-t border-borderc mt-auto">
            ${rejoinBtn}
            <button onclick="triggerBackup('${db.id}', 'COLD', 'auto', this)" class="px-2.5 py-1.5 rounded-lg text-xs font-medium bg-elevated hover:bg-blue-600/20 text-sky-300 border border-borderc transition">Backup</button>
            <button onclick="triggerBackup('${db.id}', 'WARM', 'pitr', this)" class="px-2.5 py-1.5 rounded-lg text-xs font-medium bg-elevated hover:bg-blue-600/20 text-indigo-300 border border-borderc transition">PITR Backup</button>
            <button onclick="openRecoverModal('${db.id}', '${db.strategies[0]}')" class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-blue-600 hover:bg-blue-500 text-white transition">Recover</button>
          </div>
        </div>`;
    }).join("");

    renderOverviewDbCards();
    renderRecoveryModes();
    renderReadinessPanel();
  }

  function clearBackupFilters() {
    const s = document.getElementById("bkp-search");
    const e = document.getElementById("bkp-filter-engine");
    const t = document.getElementById("bkp-filter-type");
    const v = document.getElementById("bkp-filter-verified");
    if (s) s.value = "";
    if (e) e.value = "all";
    if (t) t.value = "all";
    if (v) v.value = "all";
    renderBackupsTable();
  }

  function renderBackupsTable() {
    const tbody = document.getElementById("backups-table");
    if (!tbody) return;
    const query = (document.getElementById("bkp-search")?.value || "").trim().toLowerCase();
    const engF = document.getElementById("bkp-filter-engine")?.value || "all";
    const typeF = document.getElementById("bkp-filter-type")?.value || "all";
    const verF = document.getElementById("bkp-filter-verified")?.value || "all";
    const items = cachedBackups.filter((b) => {
      if (query && !(b.id || "").toLowerCase().includes(query) && !(b.db_id || "").toLowerCase().includes(query)) return false;
      if (engF !== "all" && b.engine !== engF) return false;
      if (typeF !== "all" && (b.backup_type || "") !== typeF) return false;
      if (verF === "verified" && !b.verified) return false;
      if (verF === "unverified" && b.verified) return false;
      return true;
    });

    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="py-8 text-center text-slate-500">No backups match the current search or filter criteria.</td></tr>';
      return;
    }

    tbody.innerHTML = items.map((b) => {
      const badge = b.verified
        ? `<span class="px-2 py-0.5 rounded-full text-[11px] font-medium bg-emerald-500/15 text-emerald-300 border border-emerald-500/40">VERIFIED (${b.assurance_score}%)</span>`
        : '<span class="px-2 py-0.5 rounded-full text-[11px] font-medium bg-elevated text-slate-300 border border-borderc">UNVERIFIED</span>';
      const coords = b.start_lsn
        ? `${b.start_lsn}..${b.stop_lsn || ""}`
        : b.binlog_file
          ? `${b.binlog_file}:${b.binlog_pos}`
          : "Logical Dump";
      return `
        <tr class="hover:bg-elevated/50">
          <td class="py-2.5 px-3 font-mono text-slate-200">${b.id}</td>
          <td class="py-2.5 px-3 text-slate-300">${b.engine}<br/><span class="text-xs text-slate-500">${b.backup_type}</span></td>
          <td class="py-2.5 px-3 font-mono text-xs text-slate-400">${coords}</td>
          <td class="py-2.5 px-3 text-slate-300 whitespace-nowrap">${fmtBytes(b.size_bytes)}</td>
          <td class="py-2.5 px-3 font-mono text-slate-400">${b.sha256.slice(0, 10)}…</td>
          <td class="py-2.5 px-3 whitespace-nowrap">${badge}</td>
          <td class="py-2.5 px-3 text-right">
            <button onclick="verifyBackup('${b.id}', this)" class="pg-btn-secondary px-2.5 py-1 text-xs">Verify</button>
          </td>
        </tr>`;
    }).join("");
  }

  async function loadBackups() {
    const data = await fetchJSON("/api/backups");
    const snap = JSON.stringify(data);
    if (snap === lastSnapshots.backups) return;
    lastSnapshots.backups = snap;
    cachedBackups = data.backups || [];
    renderBackupsTable();
    populateWarmBackups();
    populateColdBackups();
  }

  function clearTimelineFilters() {
    const s = document.getElementById("tl-search");
    const ts = document.getElementById("tl-filter-ts");
    const e = document.getElementById("tl-filter-engine");
    if (s) s.value = "";
    if (ts) ts.value = "";
    if (e) e.value = "all";
    renderTimelineList();
  }

  function renderTimelineList() {
    const query = (document.getElementById("tl-search")?.value || "").trim().toLowerCase();
    const tsQuery = (document.getElementById("tl-filter-ts")?.value || "").trim().toLowerCase();
    const engF = document.getElementById("tl-filter-engine")?.value || "all";
    const events = cachedTimeline.filter((e) => {
      if (engF !== "all" && e.engine !== engF) return false;
      if (query && !(e.log_ref || "").toLowerCase().includes(query) && !(e.description || "").toLowerCase().includes(query) && !(e.event_type || "").toLowerCase().includes(query)) return false;
      if (tsQuery && !(e.created_at || "").toLowerCase().includes(tsQuery)) return false;
      return true;
    });
    preserveScroll("timeline-list", (list) => {
      if (!events.length) {
        list.innerHTML = '<div class="text-xs text-slate-500 py-6 text-center">No WAL or Binlog events match the current search or filter criteria.</div>';
        return;
      }
      list.innerHTML = events.map((ev) => {
        const isSel = selectedTimelineId !== null && String(selectedTimelineId) === String(ev.id);
        const cardCls = isSel
          ? "rounded-lg border border-sky-400/70 bg-blue-600/15 p-2.5 text-xs space-y-1 ring-1 ring-sky-400/40"
          : "rounded-lg border border-borderc bg-elevated p-2.5 text-xs space-y-1";
        const safeRef = (ev.log_ref || "").replace(/'/g, "\\'");
        return `
        <div class="${cardCls}">
          <div class="flex items-center justify-between gap-2">
            <span class="px-1.5 py-0.5 rounded border border-blue-500/30 bg-blue-600/15 text-sky-300 text-[10px] font-semibold">${ev.event_type}</span>
            <span class="text-[11px] text-slate-500 font-mono">${ev.created_at}</span>
          </div>
          <div class="text-slate-300">${ev.description}</div>
          <div class="flex items-center justify-between pt-0.5">
            <span class="font-mono text-[11px] text-slate-500 truncate max-w-[260px]" title="${ev.log_ref || ""}">${ev.log_ref}</span>
            <button onclick="useTimelineForWarm('${ev.db_id}', '${ev.created_at}', '${ev.id}', '${safeRef}')" class="text-[11px] ${isSel ? "text-emerald-300 font-semibold" : "text-sky-400 hover:text-sky-300 font-medium"}">${isSel ? "Selected" : "Use Timestamp →"}</button>
          </div>
        </div>`;
      }).join("");
    });
  }

  async function loadTimeline() {
    const data = await fetchJSON("/api/logs/timeline");
    const snap = JSON.stringify(data);
    if (snap === lastSnapshots.timeline) return;
    lastSnapshots.timeline = snap;
    cachedTimeline = data.events || [];
    renderTimelineList();
  }

  async function loadColdEnvironments() {
    const data = await fetchJSON("/api/cold/environments");
    const snap = JSON.stringify(data);
    if (snap === lastSnapshots.coldEnvs) return;
    lastSnapshots.coldEnvs = snap;
    cachedColdEnvs = data.environments || [];
    renderColdEnvsTable();
    renderRecoveryModes();
  }

  function clearAuditFilters() {
    const s = document.getElementById("audit-search");
    const st = document.getElementById("audit-filter-strategy");
    const e = document.getElementById("audit-filter-engine");
    const v = document.getElementById("audit-filter-status");
    if (s) s.value = "";
    if (st) st.value = "all";
    if (e) e.value = "all";
    if (v) v.value = "all";
    renderRecoveryHistoryTable();
  }

  function toggleRecoveryExpand(id) {
    const key = String(id);
    if (expandedRecoveryIds.has(key)) expandedRecoveryIds.delete(key);
    else expandedRecoveryIds.add(key);
    renderRecoveryHistoryTable();
  }

  function renderRecoveryHistoryTable() {
    const tbody = document.getElementById("recovery-history-table");
    if (!tbody) return;
    const query = (document.getElementById("audit-search")?.value || "").trim().toLowerCase();
    const stratF = document.getElementById("audit-filter-strategy")?.value || "all";
    const engF = document.getElementById("audit-filter-engine")?.value || "all";
    const statusF = document.getElementById("audit-filter-status")?.value || "all";

    const items = cachedRecoveries.filter((r) => {
      if (stratF !== "all" && r.strategy !== stratF) return false;
      if (engF !== "all" && r.engine !== engF) return false;
      if (statusF !== "all" && r.status !== statusF) return false;
      if (query && !(r.id || "").toLowerCase().includes(query) && !(r.db_id || "").toLowerCase().includes(query) && !(r.backup_id || "").toLowerCase().includes(query)) return false;
      return true;
    });

    preserveScroll("recovery-audit-scroll", () => {
      if (!items.length) {
        tbody.innerHTML = '<tr><td colspan="5" class="py-6 text-center text-slate-500">No recovery executions match the current search or filter criteria.</td></tr>';
        return;
      }
      tbody.innerHTML = items.map((r) => {
        const isOpen = expandedRecoveryIds.has(String(r.id));
        const rpt = r.report || {};
        const val = rpt.validation_results || {};
        const stepsHtml = Array.isArray(r.steps) && r.steps.length
          ? r.steps.map((s) => `<div class="text-slate-300 font-mono text-[11px]">• ${s}</div>`).join("")
          : '<div class="text-slate-500 text-[11px]">No execution steps recorded.</div>';
        const valSummary = Object.keys(val).length
          ? Object.entries(val).map(([k, v]) => `<span class="px-1.5 py-0.5 rounded bg-navy border border-borderc text-[11px] font-mono text-slate-300">${k}: ${typeof v === "object" ? JSON.stringify(v) : v}</span>`).join(" ")
          : '<span class="text-slate-500 text-[11px]">N/A</span>';
        const detailRow = isOpen ? `
          <tr class="bg-elevated/40">
            <td colspan="5" class="p-3 border-t border-borderc/60 space-y-2 text-xs">
              <div class="grid grid-cols-1 sm:grid-cols-3 gap-2 text-[11px]">
                <div><span class="text-slate-500">Recovery ID:</span> <code class="text-sky-300">${r.id}</code></div>
                <div><span class="text-slate-500">Engine:</span> <span class="text-slate-200">${r.engine || "N/A"}</span></div>
                <div><span class="text-slate-500">Backup ID:</span> <code class="text-slate-200">${r.backup_id || "N/A"}</code></div>
                <div><span class="text-slate-500">Start:</span> <code class="text-slate-300">${rpt.start_time || r.created_at}</code></div>
                <div><span class="text-slate-500">End:</span> <code class="text-slate-300">${rpt.end_time || "N/A"}</code></div>
                <div><span class="text-slate-500">Integrity:</span> <span class="text-emerald-300">${rpt.integrity_verification || "N/A"}</span></div>
              </div>
              ${rpt.wal_replay_status ? `<div class="text-[11px]"><span class="text-slate-500">WAL/Binlog Replay:</span> <span class="text-sky-300">${rpt.wal_replay_status}</span></div>` : ""}
              <div class="space-y-1">
                <div class="text-[11px] font-semibold text-slate-400">Validation Results</div>
                <div class="flex flex-wrap gap-1.5">${valSummary}</div>
              </div>
              <div class="space-y-1">
                <div class="text-[11px] font-semibold text-slate-400">Execution Steps (${(r.steps || []).length})</div>
                <div class="rounded bg-navy/80 border border-borderc p-2 space-y-0.5 max-h-36 overflow-y-auto">${stepsHtml}</div>
              </div>
            </td>
          </tr>` : "";

        return `
        <tr onclick="toggleRecoveryExpand('${r.id}')" class="hover:bg-elevated/50 cursor-pointer transition">
          <td class="py-2.5 px-2.5 font-mono text-slate-400 whitespace-nowrap">
            <span class="inline-block w-3 text-slate-500">${isOpen ? "▾" : "▸"}</span> ${r.created_at}
          </td>
          <td class="py-2.5 px-2.5 text-slate-200">${r.db_id}</td>
          <td class="py-2.5 px-2.5"><span class="px-2 py-0.5 rounded bg-elevated border border-borderc font-semibold text-xs text-slate-200">${r.strategy}</span></td>
          <td class="py-2.5 px-2.5 ${r.status === "SUCCESS" ? "text-emerald-400" : r.status === "NOOP" ? "text-sky-400" : "text-rose-400"} font-medium">${r.status}</td>
          <td class="py-2.5 px-2.5 text-right font-mono text-sky-300 font-semibold whitespace-nowrap">${fmtRto(r.rto_ms)}</td>
        </tr>${detailRow}`;
      }).join("");
    });
  }

  function clearHaAuditFilters() {
    const s = document.getElementById("ha-audit-search");
    const st = document.getElementById("ha-audit-filter-state");
    if (s) s.value = "";
    if (st) st.value = "all";
    renderHaAuditLists();
  }

  function renderHaAuditLists() {
    const query = (document.getElementById("ha-audit-search")?.value || "").trim().toLowerCase();
    const stateF = document.getElementById("ha-audit-filter-state")?.value || "all";

    const filtered = cachedHaAudits.filter((a) => {
      if (stateF !== "all" && (a.state || "") !== stateF) return false;
      if (query && !(a.event_type || "").toLowerCase().includes(query) && !(a.container_name || "").toLowerCase().includes(query) && !(a.error || "").toLowerCase().includes(query)) return false;
      return true;
    });

    const renderHtml = (listItems) => !listItems.length
      ? '<div class="text-slate-500 py-4 text-center">No HA failover/fencing audit events match the current filter.</div>'
      : listItems.map((a) => `
        <div class="rounded-lg border border-borderc bg-elevated px-3 py-2 flex items-center justify-between gap-2">
          <div class="min-w-0">
            <span class="font-semibold text-sky-300">${a.event_type}</span>
            <span class="text-slate-400 ml-1">(${a.state})</span>
            ${a.container_name ? `<span class="text-slate-400 font-mono ml-1">${a.container_name}</span>` : ""}
            ${a.error ? `<div class="text-rose-400 mt-0.5 truncate">${a.error}</div>` : ""}
          </div>
          <span class="font-mono text-[11px] text-slate-500 shrink-0">${a.created_at}</span>
        </div>`).join("");

    preserveScroll("ha-audit-list", (el) => { el.innerHTML = renderHtml(filtered); });
    preserveScroll("hot-ha-audit-list", (el) => { el.innerHTML = renderHtml(cachedHaAudits); });
  }

  async function loadRecoveryHistoryAndHA() {
    const [histData, haData] = await Promise.all([
      fetchJSON("/api/recover/history"),
      fetchJSON("/api/ha/status"),
    ]);
    const recSnap = JSON.stringify(histData);
    const haSnap = JSON.stringify(haData);
    if (recSnap !== lastSnapshots.recoveries) {
      lastSnapshots.recoveries = recSnap;
      cachedRecoveries = histData.recoveries || [];
      renderRecoveryHistoryTable();
    }
    if (haSnap !== lastSnapshots.ha) {
      lastSnapshots.ha = haSnap;
      cachedHaHealth = haData.health || null;
      cachedHaAudits = haData.audit_events || [];
      renderHaAuditLists();
      renderHotTopology();
    }
  }

  async function loadAutoPolicy() {
    try {
      const data = await fetchJSON("/api/policy/auto-backup");
      const snap = JSON.stringify(data);
      if (snap === lastSnapshots.policy) return;
      lastSnapshots.policy = snap;
      autoPolicyEnabled = Boolean(data.policy.enabled);
      const btn = document.getElementById("btn-auto-policy");
      if (autoPolicyEnabled) {
        btn.innerHTML = `<span class="w-2 h-2 rounded-full bg-emerald-400"></span> Auto-Backup: ON (${data.policy.interval_sec}s)`;
        btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium bg-emerald-500/15 text-emerald-300 border border-emerald-500/40 transition";
      } else {
        btn.innerHTML = '<span class="w-2 h-2 rounded-full bg-slate-400"></span> Auto-Backup: OFF';
        btn.className = "inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium bg-panel/85 hover:bg-elevated text-slate-300 border border-borderc backdrop-blur transition";
      }
    } catch (_) {}
  }

  async function toggleAutoPolicy() {
    try {
      const res = await fetchJSON("/api/policy/auto-backup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !autoPolicyEnabled, interval_sec: 60, auto_verify: true }),
      });
      showToast(`Auto-Backup & Verify ${res.policy.enabled ? "ENABLED (60s)" : "DISABLED"}`, "success");
      await loadAutoPolicy();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function triggerBackup(dbId, storageTier = "COLD", backupMode = "auto", btnEl = null) {
    return withActionLock(`backup-${dbId}-${backupMode}`, btnEl, "Backing up...", async () => {
      showToast(`Starting ${backupMode.toUpperCase()} backup for ${dbId}...`);
      try {
        const res = await fetchJSON("/api/backups/trigger", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ db_id: dbId, storage_tier: storageTier, backup_mode: backupMode }),
        });
        showToast(`Backup ${res.backup.id} stored in MinIO!`, "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  async function verifyBackup(backupId, btnEl = null) {
    return withActionLock(`verify-${backupId}`, btnEl, "Verifying...", async () => {
      showToast(`Running sandbox restore verification for ${backupId}...`);
      try {
        const res = await fetchJSON(`/api/backups/${backupId}/verify`, { method: "POST" });
        showToast(`Verification complete: score ${res.backup.assurance_score}%`, "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  async function cleanupColdEnv(envId, btnEl = null) {
    return withActionLock(`cleanup-${envId}`, btnEl, "Cleaning...", async () => {
      showToast(`Cleaning up COLD environment ${envId}...`);
      try {
        await fetchJSON(`/api/cold/environments/${envId}/cleanup`, { method: "POST" });
        showToast(`COLD environment ${envId} cleaned up.`, "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  async function rejoinOldPrimary(btnEl = null) {
    const btn = btnEl || document.getElementById("hot-rejoin-btn");
    return withActionLock("hot-rejoin", btn, "Rejoining...", async () => {
      showToast("Safely rejoining old primary as read-only standby...");
      try {
        const res = await fetchJSON("/api/ha/failback", { method: "POST" });
        showToast(`Failback complete via ${res.failback.details.method} (${fmtRto(res.failback.rto_ms)})`, "success");
        await refreshAll();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  async function triggerChaos(action, dbId) {
    showToast(`Executing chaos action: ${action}...`);
    try {
      const res = await fetchJSON("/api/chaos/simulate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, db_id: dbId }),
      });
      showToast(res.message, "info");
      await refreshAll();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function resetChaos() {
    showToast("Resetting sandbox environment...");
    try {
      const res = await fetchJSON("/api/chaos/reset", { method: "POST" });
      showToast(res.message, "success");
      await refreshAll();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function runAdvisor() {
    const db_id = document.getElementById("adv-db").value;
    const incident_type = document.getElementById("adv-incident").value;
    const rto_sla_sec = parseInt(document.getElementById("adv-sla").value, 10);
    const box = document.getElementById("adv-result");
    try {
      const res = await fetchJSON("/api/advisor/recommend", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ db_id, incident_type, rto_sla_sec }),
      });
      const r = res.recommendation;
      const targetPage = r.recommended_strategy.toLowerCase();
      box.classList.remove("hidden");
      box.innerHTML = `
        <div class="flex items-center justify-between flex-wrap gap-2">
          <span class="font-semibold text-sky-300">Recommended: <span class="px-2 py-0.5 rounded bg-blue-600/30 border border-blue-400/40 text-white">${r.recommended_strategy}</span> (${r.confidence}% confidence)</span>
          <span class="text-slate-400">Est. RTO: <strong class="text-emerald-300">${r.estimated_rto}</strong> • RPO: <strong class="text-sky-300">${r.estimated_rpo}</strong></span>
        </div>
        <p class="text-slate-300">${r.reason}</p>
        <button onclick="setSection('${targetPage}')" class="px-3 py-1 rounded-md text-xs font-semibold bg-blue-600 hover:bg-blue-500 text-white">Go to ${r.recommended_strategy} Workspace →</button>`;
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ================= STRATEGY-AWARE RECOVERY MODAL =================
  function syncModalFields() {
    const dbId = document.getElementById("rec-db").value;
    const strategy = document.getElementById("rec-strategy").value;
    document.getElementById("modal-hot-group").classList.toggle("hidden", strategy !== "HOT");
    document.getElementById("modal-backup-group").classList.toggle("hidden", strategy === "HOT");
    document.getElementById("modal-warm-group").classList.toggle("hidden", strategy !== "WARM");
    document.getElementById("modal-mysql-pos-group").classList.toggle("hidden", !(strategy === "WARM" && dbId === "mysql-prod"));
    document.getElementById("modal-cold-group").classList.toggle("hidden", strategy !== "COLD");
    populateBackupOptions();
  }

  function populateBackupOptions() {
    const dbId = document.getElementById("rec-db").value;
    const sel = document.getElementById("rec-backup");
    const cur = sel.value;
    const matching = cachedBackups.filter((b) => b.db_id === dbId);
    sel.innerHTML = '<option value="">Auto-select latest compatible backup</option>' +
      matching.map((b) => `<option value="${b.id}">${b.id} (${b.backup_type})</option>`).join("");
    if (cur && matching.some((b) => b.id === cur)) sel.value = cur;
  }

  function openRecoverModal(dbId = "pg-cluster", strategy = "HOT", targetPoint = "") {
    document.getElementById("rec-db").value = dbId;
    document.getElementById("rec-strategy").value = strategy;
    document.getElementById("rec-target").value = targetPoint;
    document.getElementById("rec-start-pos").value = "";
    document.getElementById("rec-stop-pos").value = "";
    document.getElementById("rec-env-name").value = "";
    document.getElementById("rec-allow-loss").checked = false;
    document.getElementById("rec-plan-box").classList.add("hidden");
    document.getElementById("rto-stopwatch").textContent = "0 ms";
    document.getElementById("rec-status-pill").textContent = "Ready";
    document.getElementById("rec-logs").innerHTML = '<div class="text-slate-500">Awaiting recovery execution...</div>';
    syncModalFields();
    document.getElementById("recover-modal").classList.remove("hidden");
  }

  function closeRecoverModal() {
    if (stopwatchInterval) clearInterval(stopwatchInterval);
    document.getElementById("recover-modal").classList.add("hidden");
  }

  function _recoverPayload() {
    const strategy = document.getElementById("rec-strategy").value;
    const payload = {
      db_id: document.getElementById("rec-db").value,
      strategy,
    };
    if (strategy === "HOT") {
      payload.allow_data_loss = document.getElementById("rec-allow-loss").checked;
    } else if (strategy === "WARM") {
      const sp = document.getElementById("rec-start-pos").value;
      const ep = document.getElementById("rec-stop-pos").value;
      payload.backup_id = document.getElementById("rec-backup").value || null;
      payload.target_point = document.getElementById("rec-target").value || null;
      payload.start_position = sp ? parseInt(sp, 10) : null;
      payload.stop_position = ep ? parseInt(ep, 10) : null;
    } else if (strategy === "COLD") {
      payload.backup_id = document.getElementById("rec-backup").value || null;
      payload.env_name = document.getElementById("rec-env-name").value || null;
    }
    return payload;
  }

  async function previewRecoveryPlan(btnEl = null) {
    return withActionLock("modal-plan", btnEl, "Checking...", async () => {
      const box = document.getElementById("rec-plan-box");
      box.classList.remove("hidden");
      box.innerHTML = '<div class="text-slate-400">Validating backup, fencing, and replication health...</div>';
      try {
        const res = await fetchJSON("/api/recover/plan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(_recoverPayload()),
        });
        const p = res.plan;
        const badge = p.can_proceed
          ? '<span class="px-2 py-0.5 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 font-semibold">READY</span>'
          : '<span class="px-2 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/40 font-semibold">BLOCKED</span>';
        const blockersHtml = p.blockers && p.blockers.length
          ? `<div class="text-rose-300">Blockers: ${p.blockers.join("; ")}</div>`
          : '<div class="text-emerald-300">All prerequisites verified</div>';
        const warningsHtml = p.warnings && p.warnings.length
          ? `<div class="text-amber-300">${p.warnings.join(" | ")}</div>`
          : "";
        if (p.ha_preflight) {
          const h = p.ha_preflight;
          box.innerHTML = `
            <div class="flex items-center justify-between"><span class="font-semibold text-sky-300">HOT Preflight (${h.cluster_state.state})</span>${badge}</div>
            <div class="grid grid-cols-2 gap-1 text-slate-300">
              <div>Primary: <code>${h.primary.container}</code> (writable=${h.primary.writable})</div>
              <div>Standby: <code>${h.standby.container}</code> (in_recovery=${h.standby.in_recovery})</div>
              <div>Last LSN: <code class="text-sky-300">${h.last_replayed_lsn || "N/A"}</code></div>
              <div>Lag: <code class="text-amber-300">${h.lag_bytes} B / ${h.lag_sec}s</code></div>
            </div>
            ${warningsHtml}${blockersHtml}`;
        } else {
          box.innerHTML = `
            <div class="flex items-center justify-between"><span class="font-semibold text-sky-300">Dry-Run Plan (${p.engine})</span>${badge}</div>
            <div class="text-slate-300">Backup: <code class="text-white">${p.selected_backup || "None"}</code> • Target: <code class="text-amber-300">${p.requested_target || "latest"}</code></div>
            <div class="text-slate-400">Logs: ${p.log_availability || "N/A"} (${(p.required_logs || []).length}) • Est: ~${p.estimated_duration_sec}s</div>
            ${warningsHtml}${blockersHtml}`;
        }
      } catch (err) {
        box.innerHTML = `<div class="text-rose-400">Plan check failed: ${err.message}</div>`;
      }
    });
  }

  async function runRecovery(btnEl = null) {
    return withActionLock("modal-exec", btnEl, "Running...", async () => {
      const payload = _recoverPayload();
      const logsEl = document.getElementById("rec-logs");
      const statusPill = document.getElementById("rec-status-pill");
      const stopwatchEl = document.getElementById("rto-stopwatch");
      const t0 = performance.now();
      statusPill.textContent = "Running...";
      logsEl.innerHTML = `<div class="text-sky-300">[START] Initiating ${payload.strategy} recovery for ${payload.db_id}...</div>`;

      if (stopwatchInterval) clearInterval(stopwatchInterval);
      stopwatchInterval = setInterval(() => {
        stopwatchEl.textContent = `${Math.round(performance.now() - t0)} ms`;
      }, 50);

      try {
        const res = await fetchJSON("/api/recover", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        clearInterval(stopwatchInterval);
        const rec = res.recovery;
        stopwatchEl.textContent = fmtRto(rec.rto_ms);
        statusPill.textContent = rec.status;
        logsEl.innerHTML = rec.steps.map((s) => `<div class="text-emerald-300">${s}</div>`).join("");
        showToast(`${payload.strategy} recovery ${rec.status} in ${fmtRto(rec.rto_ms)}`, "success");
        await refreshAll();
      } catch (err) {
        clearInterval(stopwatchInterval);
        statusPill.textContent = "FAILED";
        logsEl.innerHTML += `<div class="text-rose-400">ERROR: ${err.message}</div>`;
        showToast(err.message, "error");
      }
    });
  }

  // ================= CONFIRMATION DIALOG & POLLING =================
  function confirmAction(title, message, onConfirm) {
    document.getElementById("confirm-title").textContent = title;
    document.getElementById("confirm-message").textContent = message;
    pendingConfirmCb = onConfirm;
    document.getElementById("confirm-modal").classList.remove("hidden");
  }

  function closeConfirmModal() {
    pendingConfirmCb = null;
    document.getElementById("confirm-modal").classList.add("hidden");
  }

  document.getElementById("confirm-ok-btn").addEventListener("click", () => {
    const cb = pendingConfirmCb;
    closeConfirmModal();
    if (typeof cb === "function") cb();
  });

  async function refreshAll(manual = false) {
    if (isPolling) return;
    isPolling = true;
    const errBanner = document.getElementById("error-banner");
    try {
      const prevRec = lastSnapshots.recoveries;
      await Promise.all([
        loadDatabases(),
        loadBackups(),
        loadTimeline(),
        loadColdEnvironments(),
        loadRecoveryHistoryAndHA(),
        loadAutoPolicy(),
      ]);
      if (lastSnapshots.recoveries !== prevRec || manual) {
        renderOverviewRecentActivity();
      }
      errBanner.classList.add("hidden");
      if (manual) showToast("Dashboard refreshed", "success");
    } catch (err) {
      document.getElementById("error-banner-text").textContent = `Backend error: ${err.message}`;
      errBanner.classList.remove("hidden");
    } finally {
      isPolling = false;
    }
  }

  Object.assign(window, {
    setSection,
    toggleMobileSidebar,
    refreshAll,
    toggleAutoPolicy,
    triggerBackup,
    verifyBackup,
    cleanupColdEnv,
    rejoinOldPrimary,
    triggerChaos,
    resetChaos,
    runAdvisor,
    syncModalFields,
    populateBackupOptions,
    openRecoverModal,
    closeRecoverModal,
    previewRecoveryPlan,
    runRecovery,
    renderReadinessPanel,
    renderBackupsTable,
    clearBackupFilters,
    renderTimelineList,
    clearTimelineFilters,
    renderColdEnvsTable,
    renderRecoveryHistoryTable,
    toggleRecoveryExpand,
    clearAuditFilters,
    renderHaAuditLists,
    clearHaAuditFilters,
    previewHotPreflight,
    executeHotFromPage,
    onWarmDbChange,
    useTimelineForWarm,
    previewWarmPlan,
    executeWarmFromPage,
    populateColdBackups,
    previewColdPlan,
    executeColdFromPage,
    confirmAction,
    closeConfirmModal,
    toggleTheme,
  });

  function toggleTheme() {
    const root = document.documentElement;
    const isDark = root.classList.toggle("dark");
    try { localStorage.setItem("pgswitch-theme", isDark ? "dark" : "light"); } catch (_) {}
    const lbl = document.getElementById("theme-toggle-label");
    if (lbl) lbl.textContent = isDark ? "Paper Light" : "Paper Dark";
  }

  (function initTheme() {
    try {
      const saved = localStorage.getItem("pgswitch-theme");
      if (saved === "dark") document.documentElement.classList.add("dark");
      else document.documentElement.classList.remove("dark");
    } catch (_) {}
    const lbl = document.getElementById("theme-toggle-label");
    if (lbl) lbl.textContent = document.documentElement.classList.contains("dark") ? "Paper Light" : "Paper Dark";
  })();

  setSection(activeSection);
  refreshAll();
  setInterval(() => refreshAll(false), 5000);
})();
