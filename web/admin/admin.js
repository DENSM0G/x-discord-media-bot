(() => {
  "use strict";

  const LANG_STORAGE_KEY = "xbot_admin_lang";
  const POLL_INTERVAL_MS = 5000;
  const MODES = ["RUNNING", "PAUSED_QUEUE", "PAUSED_IGNORE", "STOPPED"];

  const dicts = {};
  let currentLang = detectInitialLang();
  let currentViewId = null;
  let currentViewDef = null;
  let lastStatus = null;
  let pollTimer = null;
  let isRestarting = false;
  let modeBusy = false;

  const views = new Map();
  const statusListeners = new Set();

  // DOM References
  const viewRoot = document.getElementById("view-root");
  const navList = document.getElementById("nav-list");
  const sidebar = document.getElementById("sidebar");
  const sidebarBackdrop = document.getElementById("sidebar-backdrop");
  const mobileMenuBtn = document.getElementById("mobile-menu-btn");
  const modeSwitcher = document.getElementById("mode-switcher");
  const restartBtn = document.getElementById("restart-btn");
  const restartBanner = document.getElementById("restart-banner");
  const restartBannerKeys = document.getElementById("restart-banner-keys");
  const restartBannerBtn = document.getElementById("restart-banner-btn");
  const botErrorBanner = document.getElementById("bot-error-banner");
  const botErrorText = document.getElementById("bot-error-text");
  const toastContainer = document.getElementById("toast-container");

  // ------------------------------------------------------------------
  // Formatting & Safety Helpers
  // ------------------------------------------------------------------

  function detectInitialLang() {
    try {
      const saved = localStorage.getItem(LANG_STORAGE_KEY);
      if (saved === "ru" || saved === "en") return saved;
    } catch (_) {}
    const navLang = (navigator.language || "en").toLowerCase();
    return navLang.startsWith("ru") ? "ru" : "en";
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatBytes(bytes) {
    const n = Math.max(0, Number(bytes) || 0);
    const units = ["B", "KB", "MB", "GB", "TB"];
    let val = n;
    for (let i = 0; i < units.length; i++) {
      if (val < 1024 || i === units.length - 1) {
        return i === 0 ? `${Math.round(val)} B` : `${val.toFixed(1)} ${units[i]}`;
      }
      val /= 1024;
    }
    return `${n} B`;
  }

  function formatDuration(totalSec) {
    if (totalSec === null || totalSec === undefined || !Number.isFinite(Number(totalSec))) {
      return "—";
    }
    let s = Math.max(0, Math.floor(Number(totalSec)));
    const days = Math.floor(s / 86400);
    s %= 86400;
    const hrs = Math.floor(s / 3600);
    s %= 3600;
    const mins = Math.floor(s / 60);
    const secs = s % 60;
    if (days > 0) return `${days}d ${hrs}h ${mins}m`;
    if (hrs > 0) return `${hrs}h ${mins}m`;
    if (mins > 0) return `${mins}m ${secs}s`;
    return `${secs}s`;
  }

  function formatTimestamp(ts) {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return "—";
    return new Intl.DateTimeFormat(currentLang === "ru" ? "ru-RU" : "en-US", {
      year: "numeric",
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    }).format(d);
  }

  // ------------------------------------------------------------------
  // i18n
  // ------------------------------------------------------------------

  function lookupKey(dict, key) {
    if (!dict) return undefined;
    const parts = String(key).split(".");
    let cur = dict;
    for (const part of parts) {
      if (cur && typeof cur === "object" && part in cur) {
        cur = cur[part];
      } else {
        return undefined;
      }
    }
    return typeof cur === "string" ? cur : undefined;
  }

  function t(key, params = null) {
    let raw = lookupKey(dicts[currentLang], key);
    if (raw === undefined) raw = lookupKey(dicts.en, key);
    if (raw === undefined) raw = key;
    if (params && typeof params === "object") {
      return raw.replace(/\{([A-Za-z0-9_]+)\}/g, (_, k) =>
        k in params ? String(params[k]) : `{${k}}`
      );
    }
    return raw;
  }

  async function loadDictionaries() {
    const loads = ["ru", "en"].map(async (lang) => {
      try {
        const resp = await fetch(`/static/i18n/${lang}.json?v=1.2.0`, { cache: "no-store" });
        if (resp.ok) dicts[lang] = await resp.json();
      } catch (_) {}
    });
    await Promise.all(loads);
  }

  function applyStaticTranslations() {
    document.documentElement.lang = currentLang;
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.getAttribute("data-i18n");
      if (key) el.textContent = t(key);
    });
    document.querySelectorAll(".lang-btn[data-lang]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.lang === currentLang);
    });
    const bc = document.getElementById("badge-cookies");
    const bq = document.getElementById("badge-queue");
    const bd = document.getElementById("badge-disk");
    if (bc) bc.title = t("topbar.cookiesTitle");
    if (bq) bq.title = t("topbar.queueTitle");
    if (bd) bd.title = t("topbar.diskTitle");
  }

  function setLang(lang) {
    if (lang !== "ru" && lang !== "en") return;
    currentLang = lang;
    try {
      localStorage.setItem(LANG_STORAGE_KEY, lang);
    } catch (_) {}
    applyStaticTranslations();
    if (lastStatus) updateTopbar(lastStatus);
    renderActiveView();
  }

  // ------------------------------------------------------------------
  // Toast & Confirm Modal
  // ------------------------------------------------------------------

  function showToast(message, type = "info", durationMs = 4200) {
    if (!toastContainer) return;
    const el = document.createElement("div");
    el.className = `toast toast-${type}`;
    el.textContent = message;
    toastContainer.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, durationMs);
  }

  function confirmModal({ title, message, confirmText, cancelText, danger = false }) {
    const modal = document.getElementById("confirm-modal");
    const titleEl = document.getElementById("modal-title");
    const msgEl = document.getElementById("modal-message");
    const okBtn = document.getElementById("modal-confirm-btn");
    const cancelBtn = document.getElementById("modal-cancel-btn");
    const closeBtn = document.getElementById("modal-close-btn");

    titleEl.textContent = title || t("modals.confirm");
    msgEl.textContent = message || "";
    okBtn.textContent = confirmText || t("modals.confirm");
    cancelBtn.textContent = cancelText || t("modals.cancel");
    okBtn.className = danger ? "btn btn-danger" : "btn btn-primary";

    modal.hidden = false;

    return new Promise((resolve) => {
      function cleanup(result) {
        modal.hidden = true;
        okBtn.removeEventListener("click", onOk);
        cancelBtn.removeEventListener("click", onCancel);
        closeBtn.removeEventListener("click", onCancel);
        modal.removeEventListener("click", onBackdrop);
        document.removeEventListener("keydown", onKey);
        resolve(result);
      }
      function onOk() { cleanup(true); }
      function onCancel() { cleanup(false); }
      function onBackdrop(ev) { if (ev.target === modal) cleanup(false); }
      function onKey(ev) { if (ev.key === "Escape") cleanup(false); }

      okBtn.addEventListener("click", onOk);
      cancelBtn.addEventListener("click", onCancel);
      closeBtn.addEventListener("click", onCancel);
      modal.addEventListener("click", onBackdrop);
      document.addEventListener("keydown", onKey);
    });
  }

  // ------------------------------------------------------------------
  // Centralized API Client
  // ------------------------------------------------------------------

  async function apiFetch(path, options = {}) {
    const { method = "GET", body = undefined, headers = {}, silent = false } = options;
    const reqHeaders = {
      Accept: "application/json",
      "X-Requested-With": "XMLHttpRequest",
      ...headers,
    };

    let reqBody = body;
    if (body !== undefined && body !== null && !(body instanceof FormData) && typeof body !== "string") {
      reqHeaders["Content-Type"] = "application/json";
      reqBody = JSON.stringify(body);
    }

    let resp;
    try {
      resp = await fetch(path, {
        method,
        headers: reqHeaders,
        body: reqBody,
        cache: "no-store",
        credentials: "same-origin",
      });
    } catch (netErr) {
      const err = new Error(t("toasts.networkError"));
      err.error_code = "NETWORK_ERROR";
      if (!silent) showToast(err.message, "danger");
      throw err;
    }

    let data = null;
    const ct = resp.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      try {
        data = await resp.json();
      } catch (_) {}
    }

    if (!resp.ok) {
      const errorCode = (data && data.error_code) || `HTTP_${resp.status}`;
      const localized = lookupKey(dicts[currentLang], `errors.${errorCode}`) ||
        lookupKey(dicts.en, `errors.${errorCode}`);
      const message = localized || (data && data.detail) || t("errors.UNKNOWN_ERROR");
      const err = new Error(message);
      err.status = resp.status;
      err.error_code = errorCode;
      err.detail = data && data.detail;
      err.payload = data;
      if (!silent) showToast(message, "danger");
      throw err;
    }

    return data;
  }

  // ------------------------------------------------------------------
  // Topbar & Global Status Sync
  // ------------------------------------------------------------------

  function updateTopbar(status) {
    if (!status) return;
    const bot = status.bot || {};
    const cookies = status.cookies || {};
    const queue = status.queue || {};
    const disk = status.disk || {};

    // Status dot & text
    const dot = document.getElementById("bot-status-dot");
    const connText = document.getElementById("bot-conn-text");
    const pingPill = document.getElementById("bot-ping-pill");

    dot.className = "brand-dot";
    if (bot.connected) {
      if (bot.mode === "RUNNING") dot.classList.add("dot-online");
      else dot.classList.add("dot-warning");
      connText.textContent = bot.bot_user || t("status.online");
    } else if (bot.connecting) {
      dot.classList.add("dot-warning");
      connText.textContent = t("status.connecting");
    } else {
      dot.classList.add("dot-danger");
      connText.textContent = bot.token_configured ? t("status.offline") : t("status.notConfigured");
    }

    if (bot.connected && bot.latency_ms !== null && bot.latency_ms !== undefined) {
      pingPill.textContent = `${bot.latency_ms} ms`;
      pingPill.hidden = false;
    } else {
      pingPill.hidden = true;
    }

    // Mode buttons
    modeSwitcher.querySelectorAll(".mode-pill[data-mode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === bot.mode);
      btn.disabled = modeBusy || isRestarting;
    });

    // Summary badges
    document.getElementById("badge-cookies").textContent = `🍪 ${cookies.active ?? 0}/${cookies.total ?? 0}`;
    document.getElementById("badge-queue").textContent =
      `⏳ ${queue.pending_count ?? 0}${queue.active_count ? ` (${queue.active_count})` : ""}`;
    document.getElementById("badge-disk").textContent = `💾 ${formatBytes(disk.free_bytes)}`;

    // Admin user & sidebar metadata
    document.getElementById("admin-user-pill").textContent = status.admin_user || "—";
    document.getElementById("service-version").textContent = status.version || "—";
    document.getElementById("service-uptime").textContent = formatDuration(status.service_uptime_sec);

    // Restart required banner
    if (status.restart_required) {
      restartBannerKeys.textContent = (status.pending_restart_keys || []).join(", ");
      restartBanner.hidden = false;
    } else {
      restartBanner.hidden = true;
    }

    // Bot error banner
    if (bot.last_error) {
      botErrorText.textContent = bot.last_error;
      botErrorBanner.hidden = false;
    } else {
      botErrorBanner.hidden = true;
    }
  }

  async function refreshStatus({ silent = true } = {}) {
    if (isRestarting) return null;
    try {
      const data = await apiFetch("/api/status", { silent });
      lastStatus = data;
      updateTopbar(data);
      statusListeners.forEach((fn) => {
        try { fn(data); } catch (_) {}
      });
      if (currentViewDef && typeof currentViewDef.onStatus === "function") {
        currentViewDef.onStatus(data, viewRoot);
      }
      return data;
    } catch (_) {
      return null;
    }
  }

  async function handleModeClick(targetMode) {
    if (modeBusy || isRestarting) return;
    if (lastStatus && lastStatus.bot && lastStatus.bot.mode === targetMode) return;

    if (targetMode === "PAUSED_IGNORE") {
      const ok = await confirmModal({
        title: t("modals.modeTitle"),
        message: t("modals.modeIgnoreBody"),
        confirmText: t("modes.PAUSED_IGNORE"),
        danger: false,
      });
      if (!ok) return;
    } else if (targetMode === "STOPPED") {
      const ok = await confirmModal({
        title: t("modals.modeTitle"),
        message: t("modals.modeStopBody"),
        confirmText: t("modes.STOPPED"),
        danger: true,
      });
      if (!ok) return;
    }

    modeBusy = true;
    updateTopbar(lastStatus);
    try {
      const updated = await apiFetch("/api/bot/mode", {
        method: "POST",
        body: { mode: targetMode },
      });
      lastStatus = updated;
      updateTopbar(updated);
      if (currentViewDef && typeof currentViewDef.onStatus === "function") {
        currentViewDef.onStatus(updated, viewRoot);
      }
      showToast(t("toasts.modeChanged", { mode: t(`modes.${targetMode}`) }), "success");
    } catch (_) {
      // Toast already displayed by apiFetch
    } finally {
      modeBusy = false;
      if (lastStatus) updateTopbar(lastStatus);
    }
  }

  async function handleServiceRestart() {
    if (isRestarting) return;
    const ok = await confirmModal({
      title: t("modals.restartTitle"),
      message: t("modals.restartBody"),
      confirmText: t("banners.restartNow"),
      danger: true,
    });
    if (!ok) return;

    isRestarting = true;
    if (restartBtn) restartBtn.disabled = true;
    if (restartBannerBtn) restartBannerBtn.disabled = true;
    if (lastStatus) updateTopbar(lastStatus);

    try {
      await apiFetch("/api/service/restart", { method: "POST" });
      showToast(t("toasts.restarting"), "warning", 7000);
      pollUntilBackOnline();
    } catch (_) {
      isRestarting = false;
      if (restartBtn) restartBtn.disabled = false;
      if (restartBannerBtn) restartBannerBtn.disabled = false;
      if (lastStatus) updateTopbar(lastStatus);
    }
  }

  function pollUntilBackOnline() {
    let attempts = 0;
    const maxAttempts = 25;
    const check = async () => {
      attempts += 1;
      try {
        const data = await apiFetch("/api/status", { silent: true });
        isRestarting = false;
        if (restartBtn) restartBtn.disabled = false;
        if (restartBannerBtn) restartBannerBtn.disabled = false;
        lastStatus = data;
        updateTopbar(data);
        renderActiveView();
        showToast(t("toasts.reconnected"), "success");
        return;
      } catch (_) {}
      if (attempts < maxAttempts) {
        setTimeout(check, 2000);
      } else {
        isRestarting = false;
        if (restartBtn) restartBtn.disabled = false;
        if (restartBannerBtn) restartBannerBtn.disabled = false;
        showToast(t("toasts.networkError"), "danger");
      }
    };
    setTimeout(check, 2500);
  }

  // ------------------------------------------------------------------
  // View Registry & Hash Router
  // ------------------------------------------------------------------

  function registerView(viewId, definition) {
    views.set(viewId, definition);
    if (currentViewId === viewId) {
      renderActiveView();
    }
  }

  function closeMobileDrawer() {
    sidebar.classList.remove("open");
    sidebarBackdrop.hidden = true;
  }

  function renderActiveView() {
    if (!viewRoot) return;
    if (currentViewDef && typeof currentViewDef.unmount === "function") {
      try { currentViewDef.unmount(); } catch (_) {}
    }

    const def = views.get(currentViewId) || views.get("dashboard");
    currentViewDef = def || null;
    viewRoot.innerHTML = "";

    if (def && typeof def.render === "function") {
      def.render(viewRoot, lastStatus);
    }
  }

  function navigate(viewId) {
    const normalized = views.has(viewId) ? viewId : "dashboard";
    currentViewId = normalized;

    navList.querySelectorAll(".nav-item[data-view]").forEach((el) => {
      el.classList.toggle("active", el.dataset.view === normalized);
    });

    if (location.hash !== `#${normalized}`) {
      history.replaceState(null, "", `#${normalized}`);
    }
    closeMobileDrawer();
    renderActiveView();
  }

  // ------------------------------------------------------------------
  // Built-in Stage 1 Views: Dashboard + Stage 2–4 Placeholders
  // ------------------------------------------------------------------

  function renderDashboardHtml(status) {
    const bot = (status && status.bot) || {};
    const cookies = (status && status.cookies) || {};
    const queue = (status && status.queue) || {};
    const disk = (status && status.disk) || {};

    const totalBytes = Number(disk.total_bytes) || 0;
    const freeBytes = Number(disk.free_bytes) || 0;
    const usedPct = totalBytes > 0 ? Math.min(100, Math.max(0, Math.round(((totalBytes - freeBytes) / totalBytes) * 100))) : 0;
    const fillClass = usedPct >= 90 ? "fill-danger" : usedPct >= 75 ? "fill-warning" : "";

    const botBadgeClass = bot.connected
      ? (bot.mode === "RUNNING" ? "badge-success" : "badge-warning")
      : (bot.connecting ? "badge-info" : "badge-danger");
    const botBadgeText = bot.connected
      ? t("status.online")
      : (bot.connecting ? t("status.connecting") : t("status.offline"));

    const cookieBadgeClass = (cookies.active || 0) > 0
      ? "badge-success"
      : ((cookies.cooldown || 0) > 0 ? "badge-warning" : "badge-danger");

    const modeCardsHtml = MODES.map((m) => `
      <button type="button" class="mode-choice${bot.mode === m ? " active" : ""}" data-dash-mode="${m}">
        <span class="mode-choice-title">${escapeHtml(t(`modes.${m}`))}</span>
        <span class="mode-choice-desc">${escapeHtml(t(`modes.desc.${m}`))}</span>
      </button>
    `).join("");

    return `
      <div class="view-header">
        <div>
          <h1 class="view-title">${escapeHtml(t("dashboard.title"))}</h1>
          <p class="view-subtitle">${escapeHtml(t("dashboard.subtitle"))}</p>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" id="dash-refresh-btn">
          ${escapeHtml(t("dashboard.refresh"))}
        </button>
      </div>

      <section class="card-grid">
        <article class="card stat-card">
          <div class="card-header">
            <span class="stat-label">${escapeHtml(t("dashboard.botCard"))}</span>
            <span class="badge ${botBadgeClass}">${escapeHtml(botBadgeText)}</span>
          </div>
          <div class="stat-value">${escapeHtml(bot.mode ? t(`modes.${bot.mode}`) : "—")}</div>
          <div class="stat-sub">${escapeHtml(bot.bot_user || t("status.unknown"))}</div>
          <div class="stat-kv-list">
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.tokenState"))}</span>
              <span class="stat-kv-val">${escapeHtml(bot.token_configured ? t("dashboard.tokenOk") : t("dashboard.tokenMissing"))}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.guilds"))}</span>
              <span class="stat-kv-val">${escapeHtml(bot.guilds_count ?? 0)}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.latency"))}</span>
              <span class="stat-kv-val">${bot.latency_ms !== null && bot.latency_ms !== undefined ? `${bot.latency_ms} ms` : "—"}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.botUptime"))}</span>
              <span class="stat-kv-val">${escapeHtml(formatDuration(bot.uptime_sec))}</span>
            </div>
          </div>
          ${bot.token_configured === false ? `
            <div style="margin-top: 8px;">
              <button type="button" class="btn btn-primary btn-sm" id="dash-setup-token-btn">
                ${escapeHtml(t("dashboard.configureTokenBtn"))}
              </button>
            </div>
          ` : ""}
        </article>

        <article class="card stat-card">
          <div class="card-header">
            <span class="stat-label">${escapeHtml(t("dashboard.cookiesCard"))}</span>
            <span class="badge ${cookieBadgeClass}">${cookies.active ?? 0} / ${cookies.total ?? 0}</span>
          </div>
          <div class="stat-value">${cookies.active ?? 0}</div>
          <div class="stat-sub">${escapeHtml(t("dashboard.active"))}</div>
          <div class="stat-kv-list">
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.cooldown"))}</span>
              <span class="stat-kv-val">${cookies.cooldown ?? 0}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.expired"))}</span>
              <span class="stat-kv-val">${cookies.expired ?? 0}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.skipped"))}</span>
              <span class="stat-kv-val">${cookies.skipped ?? 0}</span>
            </div>
          </div>
        </article>

        <article class="card stat-card">
          <div class="card-header">
            <span class="stat-label">${escapeHtml(t("dashboard.queueCard"))}</span>
            <span class="badge ${(queue.pending_count || 0) > 0 ? "badge-info" : "badge-neutral"}">
              ${queue.pending_count ?? 0}
            </span>
          </div>
          <div class="stat-value">${queue.active_count ?? 0}</div>
          <div class="stat-sub">${escapeHtml(t("dashboard.runningNow"))}</div>
          <div class="stat-kv-list">
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.pendingQueue"))}</span>
              <span class="stat-kv-val">${queue.pending_count ?? 0}</span>
            </div>
          </div>
        </article>

        <article class="card stat-card">
          <div class="card-header">
            <span class="stat-label">${escapeHtml(t("dashboard.diskCard"))}</span>
            <span class="badge badge-neutral">${usedPct}%</span>
          </div>
          <div class="stat-value">${escapeHtml(formatBytes(freeBytes))}</div>
          <div class="stat-sub">${escapeHtml(t("dashboard.freeSpace"))} / ${escapeHtml(formatBytes(totalBytes))}</div>
          <div class="progress-track">
            <div class="progress-fill ${fillClass}" style="width: ${usedPct}%"></div>
          </div>
          <div class="stat-kv-list">
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.postsStored"))}</span>
              <span class="stat-kv-val">${disk.posts_count ?? 0}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.postsSize"))}</span>
              <span class="stat-kv-val">${escapeHtml(formatBytes(disk.used_by_posts_bytes))}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.fifoReserve"))}</span>
              <span class="stat-kv-val">${escapeHtml(formatBytes(disk.headroom_bytes))}</span>
            </div>
            <div class="stat-kv">
              <span class="stat-kv-key">${escapeHtml(t("dashboard.fifoThreshold"))}</span>
              <span class="stat-kv-val">${escapeHtml(formatBytes(disk.min_free_bytes))}</span>
            </div>
          </div>
        </article>
      </section>

      <section class="card">
        <div class="card-header">
          <h2 class="card-title">${escapeHtml(t("dashboard.modeCard"))}</h2>
        </div>
        <div class="mode-cards">
          ${modeCardsHtml}
        </div>
      </section>

      ${(() => {
        const sys = (status && status.system) || null;
        const errs = (status && Array.isArray(status.recent_errors)) ? status.recent_errors : [];
        const sysHtml = sys ? `
          <article class="card">
            <div class="card-header">
              <h2 class="card-title">${escapeHtml(t("dashboard.systemMiniCard"))}</h2>
              <button type="button" class="btn btn-ghost btn-sm" id="dash-go-mon-btn">${escapeHtml(t("nav.monitoring"))} →</button>
            </div>
            <div class="stat-kv-list" style="margin-top:0; padding-top:0; border-top:none;">
              <div class="stat-kv">
                <span class="stat-kv-key">CPU</span>
                <span class="stat-kv-val">${Number(sys.cpu_pct || 0).toFixed(1)}% (bot: ${Number(sys.proc_cpu_pct || 0).toFixed(1)}%)</span>
              </div>
              <div class="stat-kv">
                <span class="stat-kv-key">RAM</span>
                <span class="stat-kv-val">${escapeHtml(formatBytes(sys.ram_used_bytes || 0))} / ${escapeHtml(formatBytes(sys.ram_total_bytes || 0))}</span>
              </div>
              <div class="stat-kv">
                <span class="stat-kv-key">VmRSS</span>
                <span class="stat-kv-val">${escapeHtml(formatBytes(sys.proc_rss_bytes || 0))}</span>
              </div>
              <div class="stat-kv">
                <span class="stat-kv-key">ffmpeg</span>
                <span class="stat-kv-val">${sys.active_encodes ?? 0}</span>
              </div>
            </div>
          </article>
        ` : "";

        const errRows = errs.length
          ? errs.slice().reverse().map((e) => `
              <div class="mini-err-row">
                <span class="badge ${e.level === "ERROR" || e.level === "CRITICAL" ? "badge-danger" : "badge-warning"}">${escapeHtml(e.level)}</span>
                <span class="mini-err-msg" title="${escapeHtml(e.message)}">${escapeHtml(e.message)}</span>
                <span class="cell-sub text-muted" style="margin:0; white-space:nowrap;">${escapeHtml(formatTimestamp(e.ts))}</span>
              </div>
            `).join("")
          : `<div class="text-muted" style="font-size:0.86rem;">${escapeHtml(t("dashboard.noRecentErrors"))}</div>`;

        return `
          <section class="card-grid">
            ${sysHtml}
            <article class="card">
              <div class="card-header">
                <h2 class="card-title">${escapeHtml(t("dashboard.recentErrorsCard"))}</h2>
                <button type="button" class="btn btn-ghost btn-sm" id="dash-go-logs-btn">${escapeHtml(t("nav.logs"))} →</button>
              </div>
              <div class="mini-err-list">${errRows}</div>
            </article>
          </section>
        `;
      })()}
    `;
  }

  function mountDashboard(root, status) {
    root.innerHTML = renderDashboardHtml(status);
    const btn = root.querySelector("#dash-refresh-btn");
    if (btn) {
      btn.addEventListener("click", () => refreshStatus({ silent: false }));
    }
    root.querySelectorAll("[data-dash-mode]").forEach((el) => {
      el.addEventListener("click", () => handleModeClick(el.dataset.dashMode));
    });
    const setupTokenBtn = root.querySelector("#dash-setup-token-btn");
    if (setupTokenBtn) {
      setupTokenBtn.addEventListener("click", () => navigate("settings"));
    }
    const goMonBtn = root.querySelector("#dash-go-mon-btn");
    if (goMonBtn) goMonBtn.addEventListener("click", () => navigate("monitoring"));
    const goLogsBtn = root.querySelector("#dash-go-logs-btn");
    if (goLogsBtn) goLogsBtn.addEventListener("click", () => navigate("logs"));
  }

  registerView("dashboard", {
    render: mountDashboard,
    onStatus: (status, root) => mountDashboard(root, status),
  });

  function registerPlaceholder(id, navKey, descKey, stageNum) {
    registerView(id, {
      render(root) {
        root.innerHTML = `
          <div class="view-header">
            <h1 class="view-title">${escapeHtml(t(`nav.${navKey}`))}</h1>
          </div>
          <section class="card placeholder-card">
            <span class="badge badge-info">${escapeHtml(t("placeholders.stageTag", { stage: stageNum }))}</span>
            <h2>${escapeHtml(t(`nav.${navKey}`))}</h2>
            <p>${escapeHtml(t(`placeholders.${descKey}`))}</p>
          </section>
        `;
      },
    });
  }

  registerPlaceholder("cookies", "cookies", "cookiesDesc", 2);
  registerPlaceholder("queue", "queue", "queueDesc", 3);
  registerPlaceholder("monitoring", "monitoring", "monitoringDesc", 4);
  registerPlaceholder("users", "users", "usersDesc", 4);
  registerPlaceholder("settings", "settings", "settingsDesc", 3);
  registerPlaceholder("logs", "logs", "logsDesc", 4);

  // ------------------------------------------------------------------
  // Public Global API for Stages 2–4
  // ------------------------------------------------------------------

  window.AdminApp = {
    registerView,
    navigate,
    apiFetch,
    t,
    setLang,
    getLang: () => currentLang,
    showToast,
    confirmModal,
    refreshStatus,
    getLastStatus: () => lastStatus,
    onStatusUpdate(fn) {
      statusListeners.add(fn);
      return () => statusListeners.delete(fn);
    },
    formatBytes,
    formatDuration,
    formatTimestamp,
    escapeHtml,
  };

  // ------------------------------------------------------------------
  // Event Binding & Boot
  // ------------------------------------------------------------------

  function bindEvents() {
    navList.querySelectorAll(".nav-item[data-view]").forEach((link) => {
      link.addEventListener("click", (ev) => {
        ev.preventDefault();
        navigate(link.dataset.view);
      });
    });

    modeSwitcher.querySelectorAll(".mode-pill[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => handleModeClick(btn.dataset.mode));
    });

    document.querySelectorAll(".lang-btn[data-lang]").forEach((btn) => {
      btn.addEventListener("click", () => setLang(btn.dataset.lang));
    });

    if (restartBtn) restartBtn.addEventListener("click", handleServiceRestart);
    if (restartBannerBtn) restartBannerBtn.addEventListener("click", handleServiceRestart);

    if (mobileMenuBtn) {
      mobileMenuBtn.addEventListener("click", () => {
        const opening = !sidebar.classList.contains("open");
        sidebar.classList.toggle("open", opening);
        sidebarBackdrop.hidden = !opening;
      });
    }
    if (sidebarBackdrop) {
      sidebarBackdrop.addEventListener("click", closeMobileDrawer);
    }

    window.addEventListener("hashchange", () => {
      const target = (location.hash || "#dashboard").replace(/^#/, "");
      if (target && target !== currentViewId) navigate(target);
    });

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        refreshStatus({ silent: true });
      }
    });
  }

  async function boot() {
    bindEvents();
    await loadDictionaries();
    applyStaticTranslations();

    const initialHash = (location.hash || "#dashboard").replace(/^#/, "");
    navigate(views.has(initialHash) ? initialHash : "dashboard");

    await refreshStatus({ silent: false });
    pollTimer = setInterval(() => {
      if (document.visibilityState === "visible" && !isRestarting) {
        refreshStatus({ silent: true });
      }
    }, POLL_INTERVAL_MS);
  }

  boot();
})();
