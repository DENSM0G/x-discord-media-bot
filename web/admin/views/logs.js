(() => {
  "use strict";

  const App = window.AdminApp;
  if (!App) return;

  const MAX_RENDERED_LINES = 800;

  let rootEl = null;
  let activeTab = "live"; // "live" | "audit"

  // Live log state
  let logEntries = [];
  let levelFilter = "INFO";
  let moduleFilter = "";
  let searchFilter = "";
  let scrollPaused = false;
  let sseSource = null;
  let sseConnected = false;

  // Audit log state
  let auditData = null;
  let auditSearch = "";
  let auditAction = "";
  let auditPage = 1;
  let auditTimer = null;

  function closeStream() {
    if (sseSource) {
      try { sseSource.close(); } catch (_) {}
      sseSource = null;
    }
    sseConnected = false;
  }

  function formatLogLineHtml(entry) {
    const lvl = (entry.level || "INFO").toUpperCase();
    const cls = lvl === "ERROR" || lvl === "CRITICAL"
      ? "log-lvl-error"
      : (lvl === "WARNING" ? "log-lvl-warn" : (lvl === "DEBUG" ? "log-lvl-debug" : "log-lvl-info"));
    return `
      <div class="log-line ${cls}">
        <span class="log-ts">${App.escapeHtml(App.formatTimestamp(entry.ts))}</span>
        <span class="log-lvl">${App.escapeHtml(lvl)}</span>
        <span class="log-mod">${App.escapeHtml(entry.logger || "")}</span>
        <span class="log-msg">${App.escapeHtml(entry.message || "")}</span>
      </div>
    `;
  }

  function matchesLocalSearch(entry) {
    const q = searchFilter.trim().toLowerCase();
    if (!q) return true;
    return (
      String(entry.message || "").toLowerCase().includes(q) ||
      String(entry.logger || "").toLowerCase().includes(q)
    );
  }

  function renderLogViewportOnly() {
    if (!rootEl || activeTab !== "live") return;
    const box = rootEl.querySelector("#log-viewport");
    if (!box) return;
    const filtered = logEntries.filter(matchesLocalSearch);
    if (!filtered.length) {
      box.innerHTML = `<div class="log-empty">${App.escapeHtml(App.t("logs.empty"))}</div>`;
      return;
    }
    box.innerHTML = filtered.map(formatLogLineHtml).join("");
    if (!scrollPaused) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function updateSseBadgeOnly() {
    if (!rootEl || activeTab !== "live") return;
    const badge = rootEl.querySelector("#sse-status-badge");
    if (!badge) return;
    badge.className = `badge ${sseConnected ? "badge-success" : "badge-warning"}`;
    badge.textContent = sseConnected ? App.t("logs.sseConnected") : App.t("logs.sseReconnecting");
  }

  function connectStream() {
    closeStream();
    if (activeTab !== "live" || !rootEl) return;

    const params = new URLSearchParams({ level: levelFilter, module: moduleFilter });
    const src = new EventSource(`/api/logs/stream?${params.toString()}`);
    sseSource = src;

    src.addEventListener("connected", () => {
      sseConnected = true;
      updateSseBadgeOnly();
    });

    src.addEventListener("log", (ev) => {
      sseConnected = true;
      updateSseBadgeOnly();
      try {
        const entry = JSON.parse(ev.data);
        if (logEntries.length && entry.seq <= logEntries[logEntries.length - 1].seq) {
          return;
        }
        logEntries.push(entry);
        if (logEntries.length > MAX_RENDERED_LINES) {
          logEntries.splice(0, logEntries.length - MAX_RENDERED_LINES);
        }
        if (matchesLocalSearch(entry) && rootEl && activeTab === "live") {
          const box = rootEl.querySelector("#log-viewport");
          if (box) {
            const emptyEl = box.querySelector(".log-empty");
            if (emptyEl) box.innerHTML = "";
            box.insertAdjacentHTML("beforeend", formatLogLineHtml(entry));
            while (box.children.length > MAX_RENDERED_LINES) {
              box.removeChild(box.firstElementChild);
            }
            if (!scrollPaused) {
              box.scrollTop = box.scrollHeight;
            }
          }
        }
      } catch (_) {}
    });

    src.onerror = () => {
      sseConnected = false;
      updateSseBadgeOnly();
    };
  }

  async function loadInitialLogs({ silent = false } = {}) {
    const params = new URLSearchParams({
      level: levelFilter,
      module: moduleFilter,
      search: searchFilter,
      limit: "400",
    });
    try {
      const resp = await App.apiFetch(`/api/logs?${params.toString()}`, { silent });
      logEntries = Array.isArray(resp.items) ? resp.items : [];
      renderLogViewportOnly();
      connectStream();
    } catch (_) {}
  }

  async function fetchAudit({ silent = false } = {}) {
    const params = new URLSearchParams({
      search: auditSearch,
      action: auditAction,
      page: String(auditPage),
      per_page: "50",
    });
    try {
      auditData = await App.apiFetch(`/api/audit?${params.toString()}`, { silent });
      if (auditData && auditData.page) auditPage = auditData.page;
      if (rootEl && activeTab === "audit") renderView();
    } catch (_) {}
  }

  function buildDownloadUrl() {
    const params = new URLSearchParams({
      level: levelFilter,
      module: moduleFilter,
      search: searchFilter,
    });
    return `/api/logs/download?${params.toString()}`;
  }

  function renderLiveTabHtml() {
    return `
      <section class="card archive-toolbar-card">
        <div class="archive-toolbar">
          <select id="log-level-select" class="form-select" style="width:auto; min-width:130px;">
            ${["DEBUG", "INFO", "WARNING", "ERROR"].map((lvl) => `
              <option value="${lvl}"${levelFilter === lvl ? " selected" : ""}>${lvl}+</option>
            `).join("")}
          </select>
          <input
            type="text"
            id="log-module-input"
            class="form-input"
            style="width:180px;"
            placeholder="${App.escapeHtml(App.t("logs.modulePlaceholder"))}"
            value="${App.escapeHtml(moduleFilter)}"
          >
          <input
            type="search"
            id="log-search-input"
            class="form-input archive-search"
            placeholder="${App.escapeHtml(App.t("logs.searchPlaceholder"))}"
            value="${App.escapeHtml(searchFilter)}"
          >
          <div class="action-row">
            <span id="sse-status-badge" class="badge ${sseConnected ? "badge-success" : "badge-warning"}">
              ${App.escapeHtml(sseConnected ? App.t("logs.sseConnected") : App.t("logs.sseReconnecting"))}
            </span>
            <button type="button" class="btn btn-secondary btn-sm" id="log-pause-btn">
              ${App.escapeHtml(scrollPaused ? App.t("logs.resumeScroll") : App.t("logs.pauseScroll"))}
            </button>
            <button type="button" class="btn btn-ghost btn-sm" id="log-clear-btn">
              ${App.escapeHtml(App.t("logs.clearBtn"))}
            </button>
            <a class="btn btn-secondary btn-sm" id="log-download-link" href="${App.escapeHtml(buildDownloadUrl())}" download>
              ⬇ .log
            </a>
          </div>
        </div>
      </section>

      <section class="card log-card">
        <div class="log-viewport" id="log-viewport"></div>
      </section>
    `;
  }

  function renderAuditTabHtml() {
    const data = auditData || { items: [], total: 0, page: 1, total_pages: 1, actions: [] };
    const items = data.items || [];
    const actions = data.actions || [];

    const rowsHtml = items.length
      ? items.map((row) => {
          const detailsStr = row.details && Object.keys(row.details).length
            ? JSON.stringify(row.details)
            : "—";
          return `
            <tr>
              <td style="white-space:nowrap;">${App.escapeHtml(App.formatTimestamp(row.ts))}</td>
              <td><strong>${App.escapeHtml(row.admin_user)}</strong><div class="cell-sub text-muted">${App.escapeHtml(row.client_ip)}</div></td>
              <td><code>${App.escapeHtml(row.action)}</code></td>
              <td>${App.escapeHtml(row.target || "—")}</td>
              <td><span class="audit-details" title="${App.escapeHtml(detailsStr)}">${App.escapeHtml(detailsStr)}</span></td>
            </tr>
          `;
        }).join("")
      : `<tr><td colspan="5" class="empty-cell">${App.escapeHtml(App.t("logs.auditEmpty"))}</td></tr>`;

    const paginationHtml = data.total_pages > 1
      ? `
        <div class="pagination-bar">
          <button type="button" class="btn btn-secondary btn-sm" id="audit-prev-btn"${data.page <= 1 ? " disabled" : ""}>← ${App.escapeHtml(App.t("archive.prevPage"))}</button>
          <span class="text-muted">${App.escapeHtml(App.t("archive.pageOf", { page: data.page, total: data.total_pages }))}</span>
          <button type="button" class="btn btn-secondary btn-sm" id="audit-next-btn"${data.page >= data.total_pages ? " disabled" : ""}>${App.escapeHtml(App.t("archive.nextPage"))} →</button>
        </div>
      `
      : "";

    return `
      <section class="card archive-toolbar-card">
        <div class="archive-toolbar">
          <input
            type="search"
            id="audit-search-input"
            class="form-input archive-search"
            placeholder="${App.escapeHtml(App.t("logs.auditSearchPlaceholder"))}"
            value="${App.escapeHtml(auditSearch)}"
          >
          <select id="audit-action-select" class="form-select archive-sort">
            <option value="">${App.escapeHtml(App.t("logs.allActions"))}</option>
            ${actions.map((act) => `<option value="${App.escapeHtml(act)}"${auditAction === act ? " selected" : ""}>${App.escapeHtml(act)}</option>`).join("")}
          </select>
          <button type="button" class="btn btn-secondary btn-sm" id="audit-refresh-btn">
            ${App.escapeHtml(App.t("dashboard.refresh"))}
          </button>
        </div>
      </section>

      <section class="card">
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>${App.escapeHtml(App.t("logs.colTime"))}</th>
                <th>${App.escapeHtml(App.t("logs.colAdmin"))}</th>
                <th>${App.escapeHtml(App.t("logs.colAction"))}</th>
                <th>${App.escapeHtml(App.t("logs.colTarget"))}</th>
                <th>${App.escapeHtml(App.t("logs.colDetails"))}</th>
              </tr>
            </thead>
            <tbody>
              ${rowsHtml}
            </tbody>
          </table>
        </div>
      </section>

      ${paginationHtml}
    `;
  }

  function renderView() {
    if (!rootEl) return;

    rootEl.innerHTML = `
      <div class="view-header">
        <div>
          <h1 class="view-title">${App.escapeHtml(App.t("nav.logs"))}</h1>
          <p class="view-subtitle">${App.escapeHtml(App.t("logs.subtitle"))}</p>
        </div>
        <div class="subtab-group" role="tablist">
          <button type="button" class="subtab-btn${activeTab === "live" ? " active" : ""}" data-log-tab="live">
            ${App.escapeHtml(App.t("logs.tabLive"))}
          </button>
          <button type="button" class="subtab-btn${activeTab === "audit" ? " active" : ""}" data-log-tab="audit">
            ${App.escapeHtml(App.t("logs.tabAudit"))}
          </button>
        </div>
      </div>

      ${activeTab === "live" ? renderLiveTabHtml() : renderAuditTabHtml()}
    `;

    bindEvents();
    if (activeTab === "live") {
      renderLogViewportOnly();
    }
  }

  function bindEvents() {
    if (!rootEl) return;

    rootEl.querySelectorAll("[data-log-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.dataset.logTab;
        if (next === activeTab) return;
        activeTab = next;
        closeStream();
        renderView();
        if (activeTab === "live") loadInitialLogs({ silent: false });
        else fetchAudit({ silent: false });
      });
    });

    if (activeTab === "live") {
      const lvlSel = rootEl.querySelector("#log-level-select");
      const modInp = rootEl.querySelector("#log-module-input");
      const searchInp = rootEl.querySelector("#log-search-input");
      const pauseBtn = rootEl.querySelector("#log-pause-btn");
      const clearBtn = rootEl.querySelector("#log-clear-btn");
      const dlLink = rootEl.querySelector("#log-download-link");

      const updateDlHref = () => { if (dlLink) dlLink.href = buildDownloadUrl(); };

      if (lvlSel) {
        lvlSel.addEventListener("change", (ev) => {
          levelFilter = ev.target.value;
          updateDlHref();
          loadInitialLogs({ silent: true });
        });
      }
      if (modInp) {
        let modTimer = null;
        modInp.addEventListener("input", (ev) => {
          moduleFilter = ev.target.value;
          updateDlHref();
          clearTimeout(modTimer);
          modTimer = setTimeout(() => loadInitialLogs({ silent: true }), 350);
        });
      }
      if (searchInp) {
        searchInp.addEventListener("input", (ev) => {
          searchFilter = ev.target.value;
          updateDlHref();
          renderLogViewportOnly();
        });
      }
      if (pauseBtn) {
        pauseBtn.addEventListener("click", () => {
          scrollPaused = !scrollPaused;
          pauseBtn.textContent = scrollPaused ? App.t("logs.resumeScroll") : App.t("logs.pauseScroll");
        });
      }
      if (clearBtn) {
        clearBtn.addEventListener("click", () => {
          logEntries = [];
          renderLogViewportOnly();
        });
      }
    } else {
      const sInp = rootEl.querySelector("#audit-search-input");
      const actSel = rootEl.querySelector("#audit-action-select");
      const refBtn = rootEl.querySelector("#audit-refresh-btn");
      const prevBtn = rootEl.querySelector("#audit-prev-btn");
      const nextBtn = rootEl.querySelector("#audit-next-btn");

      if (sInp) {
        sInp.addEventListener("input", (ev) => {
          auditSearch = ev.target.value;
          auditPage = 1;
          clearTimeout(auditTimer);
          auditTimer = setTimeout(() => fetchAudit({ silent: true }), 260);
        });
      }
      if (actSel) {
        actSel.addEventListener("change", (ev) => {
          auditAction = ev.target.value;
          auditPage = 1;
          fetchAudit({ silent: false });
        });
      }
      if (refBtn) refBtn.addEventListener("click", () => fetchAudit({ silent: false }));
      if (prevBtn) {
        prevBtn.addEventListener("click", () => {
          if (auditPage > 1) { auditPage -= 1; fetchAudit({ silent: false }); }
        });
      }
      if (nextBtn) {
        nextBtn.addEventListener("click", () => {
          if (auditData && auditPage < auditData.total_pages) { auditPage += 1; fetchAudit({ silent: false }); }
        });
      }
    }
  }

  App.registerView("logs", {
    render(root) {
      rootEl = root;
      renderView();
      if (activeTab === "live") loadInitialLogs({ silent: false });
      else fetchAudit({ silent: false });
    },
    unmount() {
      closeStream();
      clearTimeout(auditTimer);
      rootEl = null;
    },
  });
})();
