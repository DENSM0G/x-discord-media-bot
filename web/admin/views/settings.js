(() => {
  "use strict";

  const App = window.AdminApp;
  if (!App) return;

  let rootEl = null;

  // Token card state (Stage 2)
  let tokenInfo = null;
  let tokenInputValue = "";
  let revealToken = false;
  let autoReconnect = true;
  let submittingToken = false;
  let lastVerifyResult = null;

  // General settings state (Stage 3)
  let settingsPayload = null; // { values, schema, hot_reload_keys, restart_required_keys, pending_restart_keys, restart_required }
  let draftValues = {};
  let savingSettings = false;
  let loadingSettings = false;

  const SETTING_GROUPS = [
    {
      id: "media",
      titleKey: "settings.groups.media",
      descKey: "settings.groups.mediaDesc",
      fields: [
        { key: "VIDEO_CODEC", kind: "select_codec" },
        { key: "VIDEO_PRESET", kind: "select_preset" },
        { key: "PREVIEW_QUALITY", kind: "number", min: 1, max: 100, step: 1 },
        { key: "DEFAULT_VIEW_MODE", kind: "select_view" },
      ],
    },
    {
      id: "resources",
      titleKey: "settings.groups.resources",
      descKey: "settings.groups.resourcesDesc",
      fields: [
        { key: "MIN_FREE_SPACE_GB", kind: "number", min: 0, max: 10000, step: 0.1 },
        { key: "MIN_FREE_RAM_MB", kind: "number", min: 0, max: 65536, step: 32 },
        { key: "MAX_CONCURRENT_JOBS", kind: "number", min: 1, max: 32, step: 1 },
        { key: "MAX_CONCURRENT_ENCODES", kind: "number", min: 1, max: 16, step: 1 },
      ],
    },
    {
      id: "behavior",
      titleKey: "settings.groups.behavior",
      descKey: "settings.groups.behaviorDesc",
      fields: [
        { key: "PUBLIC_BASE_URL", kind: "text", wide: true },
        { key: "MAX_COMMENT_LENGTH", kind: "number", min: 0, max: 2000, step: 1 },
        { key: "COOKIE_COOLDOWN_SEC", kind: "number", min: 1, max: 86400, step: 1 },
        { key: "COOKIE_TEST_URL", kind: "text", wide: true },
        { key: "BOT_IGNORE_NOTICE_TEXT", kind: "text", wide: true },
        { key: "ALLOW_ANONYMOUS_FALLBACK", kind: "bool" },
        { key: "DELETE_ORIGINAL_MESSAGE", kind: "bool" },
        { key: "ADD_DELETE_REACTION", kind: "bool" },
        { key: "ADD_LIKE_REACTION", kind: "bool" },
        { key: "DELETE_FILES_ON_RETRACT", kind: "bool" },
      ],
    },
    {
      id: "network",
      titleKey: "settings.groups.network",
      descKey: "settings.groups.networkDesc",
      restartGroup: true,
      fields: [
        { key: "PROXY_URL", kind: "text", wide: true },
        { key: "WEB_HOST", kind: "text" },
        { key: "WEB_PORT", kind: "number", min: 1, max: 65535, step: 1 },
        { key: "ADMIN_HOST", kind: "text" },
        { key: "ADMIN_PORT", kind: "number", min: 1, max: 65535, step: 1 },
        { key: "ADMIN_TRUSTED_PROXIES", kind: "csv", wide: true },
        { key: "ADMIN_AUTH_HEADER", kind: "text" },
        { key: "ADMIN_ALLOWED_USERS", kind: "csv" },
        { key: "DATA_DIR", kind: "text" },
        { key: "TEMP_DIR", kind: "text" },
        { key: "COOKIES_DIR", kind: "text" },
      ],
    },
  ];

  function toEditableValue(key, rawVal) {
    if (Array.isArray(rawVal)) return rawVal.join(", ");
    if (rawVal === null || rawVal === undefined) return "";
    return rawVal;
  }

  function cloneDraftFromPayload(payload) {
    const out = {};
    const vals = (payload && payload.values) || {};
    Object.keys(vals).forEach((k) => {
      out[k] = toEditableValue(k, vals[k]);
    });
    return out;
  }

  function getDirtyUpdates() {
    if (!settingsPayload || !settingsPayload.values) return {};
    const orig = settingsPayload.values;
    const fieldsMeta = (settingsPayload.schema && settingsPayload.schema.fields) || {};
    const dirty = {};

    Object.keys(draftValues).forEach((key) => {
      if (!(key in orig)) return;
      const meta = fieldsMeta[key] || {};
      const origVal = orig[key];
      const curVal = draftValues[key];

      if (meta.type === "bool") {
        if (Boolean(curVal) !== Boolean(origVal)) {
          dirty[key] = Boolean(curVal);
        }
      } else if (meta.type === "int") {
        const parsed = curVal === "" ? "" : Number(curVal);
        if (parsed !== Number(origVal)) {
          dirty[key] = curVal;
        }
      } else if (meta.type === "float") {
        const parsed = curVal === "" ? "" : Number(curVal);
        if (parsed !== Number(origVal)) {
          dirty[key] = curVal;
        }
      } else if (meta.type === "csv") {
        const normCur = String(curVal || "")
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean)
          .join(",");
        const normOrig = (Array.isArray(origVal) ? origVal : [])
          .map((s) => String(s).trim())
          .filter(Boolean)
          .join(",");
        if (normCur !== normOrig) {
          dirty[key] = normCur;
        }
      } else {
        const normCur = String(curVal ?? "").trim();
        const normOrig = String(origVal ?? "").trim();
        if (normCur !== normOrig) {
          dirty[key] = normCur;
        }
      }
    });

    return dirty;
  }

  async function fetchAll({ silent = false } = {}) {
    if (loadingSettings) return;
    loadingSettings = true;
    try {
      const [tok, cfg] = await Promise.all([
        App.apiFetch("/api/bot/token", { silent }),
        App.apiFetch("/api/settings", { silent }),
      ]);
      tokenInfo = tok;
      settingsPayload = cfg;
      draftValues = cloneDraftFromPayload(cfg);
      if (rootEl) renderView();
    } catch (_) {
      // apiFetch handles toast
    } finally {
      loadingSettings = false;
    }
  }

  function renderResultBanner() {
    if (!lastVerifyResult) return "";
    if (lastVerifyResult.ok) {
      const bot = lastVerifyResult.bot || {};
      const handle = bot.username ? `${bot.username} (ID: ${bot.id})` : bot.id || "Bot";
      return `
        <div class="test-result-box result-ok" style="margin-top: 14px;">
          <strong>${App.escapeHtml(App.t("settings.tokenSavedTitle"))}</strong>
          <div class="cell-sub" style="margin-top: 4px;">
            ${App.escapeHtml(App.t("settings.tokenVerifiedAs", { bot: handle }))}
            ${lastVerifyResult.reconnected ? ` · ${App.escapeHtml(App.t("settings.tokenReconnected"))}` : ""}
          </div>
        </div>
      `;
    }
    return `
      <div class="test-result-box result-fail" style="margin-top: 14px;">
        <strong>${App.escapeHtml(App.t("settings.tokenFailedTitle"))}</strong>
        <div class="cell-sub text-danger" style="margin-top: 4px;">
          ${App.escapeHtml(lastVerifyResult.error || App.t("errors.UNKNOWN_ERROR"))}
        </div>
      </div>
    `;
  }

  function renderSettingField(field, dirtyKeys) {
    const key = field.key;
    const schema = (settingsPayload && settingsPayload.schema) || {};
    const fieldMeta = (schema.fields && schema.fields[key]) || {};
    const restartRequired = Boolean(fieldMeta.requires_restart);
    const pendingRestart = (settingsPayload && settingsPayload.pending_restart_keys || []).includes(key);
    const isDirty = dirtyKeys.has(key);
    const val = draftValues[key];
    const inputId = `cfg-${key}`;

    const labelText = App.t(`settings.fields.${key}.label`);
    const hintText = App.t(`settings.fields.${key}.hint`);

    const badges = [];
    if (restartRequired) {
      badges.push(`<span class="chip ${pendingRestart ? "chip-warning" : "chip-neutral"}">${App.escapeHtml(App.t("settings.restartBadge"))}</span>`);
    }
    if (isDirty) {
      badges.push(`<span class="chip chip-ok">${App.escapeHtml(App.t("settings.modifiedBadge"))}</span>`);
    }

    const wrapClass = `form-group${field.wide ? " form-group-wide" : ""}${isDirty ? " field-dirty" : ""}`;

    if (field.kind === "bool") {
      return `
        <div class="${wrapClass} toggle-field">
          <label class="toggle-row" for="${inputId}">
            <div class="toggle-text">
              <div class="form-label-row">
                <span class="form-label">${App.escapeHtml(labelText)}</span>
                ${badges.join("")}
              </div>
              <span class="form-hint">${App.escapeHtml(hintText)}</span>
            </div>
            <input type="checkbox" class="toggle-checkbox" id="${inputId}" data-cfg-key="${key}" data-cfg-kind="bool"${val ? " checked" : ""}>
          </label>
        </div>
      `;
    }

    let controlHtml = "";
    if (field.kind === "select_codec") {
      const codecs = schema.video_codecs || ["libsvtav1", "libvpx-vp9", "libx265"];
      controlHtml = `
        <select id="${inputId}" class="form-select" data-cfg-key="${key}" data-cfg-kind="select_codec">
          ${codecs.map((c) => `<option value="${App.escapeHtml(c)}"${String(val) === c ? " selected" : ""}>${App.escapeHtml(c)}</option>`).join("")}
        </select>
      `;
    } else if (field.kind === "select_preset") {
      const activeCodec = String(draftValues.VIDEO_CODEC || "libsvtav1");
      const presetsMap = schema.video_presets || {};
      const choices = presetsMap[activeCodec] || [];
      controlHtml = `
        <select id="${inputId}" class="form-select" data-cfg-key="${key}" data-cfg-kind="select_preset">
          ${choices.map((p) => `<option value="${App.escapeHtml(p)}"${String(val) === p ? " selected" : ""}>${App.escapeHtml(p)}</option>`).join("")}
        </select>
      `;
    } else if (field.kind === "select_view") {
      const modes = schema.view_modes || ["carousel", "comic", "masonry", "grid"];
      controlHtml = `
        <select id="${inputId}" class="form-select" data-cfg-key="${key}" data-cfg-kind="text">
          ${modes.map((m) => `<option value="${App.escapeHtml(m)}"${String(val) === m ? " selected" : ""}>${App.escapeHtml(m)}</option>`).join("")}
        </select>
      `;
    } else if (field.kind === "number") {
      controlHtml = `
        <input
          type="number"
          id="${inputId}"
          class="form-input"
          data-cfg-key="${key}"
          data-cfg-kind="number"
          value="${App.escapeHtml(val)}"
          ${field.min !== undefined ? `min="${field.min}"` : ""}
          ${field.max !== undefined ? `max="${field.max}"` : ""}
          ${field.step !== undefined ? `step="${field.step}"` : ""}
        >
      `;
    } else {
      controlHtml = `
        <input
          type="text"
          id="${inputId}"
          class="form-input"
          data-cfg-key="${key}"
          data-cfg-kind="${field.kind}"
          value="${App.escapeHtml(val)}"
          spellcheck="false"
        >
      `;
    }

    return `
      <div class="${wrapClass}">
        <div class="form-label-row">
          <label class="form-label" for="${inputId}">${App.escapeHtml(labelText)}</label>
          <code class="env-key-tag">${key}</code>
          ${badges.join("")}
        </div>
        ${controlHtml}
        <span class="form-hint">${App.escapeHtml(hintText)}</span>
      </div>
    `;
  }

  function renderGeneralSettingsHtml() {
    if (!settingsPayload) {
      return `<section class="card"><div class="empty-state">${App.escapeHtml(App.t("status.loading"))}</div></section>`;
    }

    const dirtyUpdates = getDirtyUpdates();
    const dirtyKeys = new Set(Object.keys(dirtyUpdates));
    const dirtyCount = dirtyKeys.size;

    const groupsHtml = SETTING_GROUPS.map((grp) => `
      <section class="card">
        <div class="card-header">
          <div>
            <h2 class="card-title">${App.escapeHtml(App.t(grp.titleKey))}</h2>
            <p class="form-hint" style="margin: 2px 0 0;">${App.escapeHtml(App.t(grp.descKey))}</p>
          </div>
          ${grp.restartGroup ? `<span class="badge badge-warning">${App.escapeHtml(App.t("settings.restartBadge"))}</span>` : `<span class="badge badge-success">${App.escapeHtml(App.t("settings.hotReloadBadge"))}</span>`}
        </div>
        <div class="form-grid">
          ${grp.fields.map((f) => renderSettingField(f, dirtyKeys)).join("")}
        </div>
      </section>
    `).join("");

    return `
      <form id="general-settings-form" class="stack-form">
        ${groupsHtml}

        <div class="save-bar card ${dirtyCount > 0 ? "save-bar-dirty" : ""}">
          <div class="save-bar-info">
            ${dirtyCount > 0
              ? `<strong>${App.escapeHtml(App.t("settings.unsavedCount", { count: dirtyCount }))}</strong>`
              : `<span class="text-muted">${App.escapeHtml(App.t("settings.noUnsavedChanges"))}</span>`}
          </div>
          <div class="action-row">
            <button type="button" class="btn btn-secondary" id="cfg-reset-btn"${dirtyCount === 0 || savingSettings ? " disabled" : ""}>
              ${App.escapeHtml(App.t("settings.resetFormBtn"))}
            </button>
            <button type="submit" class="btn btn-primary" id="cfg-save-btn"${dirtyCount === 0 || savingSettings ? " disabled" : ""}>
              ${App.escapeHtml(savingSettings ? App.t("cookies.saving") : App.t("settings.saveChangesBtn"))}
            </button>
          </div>
        </div>
      </form>
    `;
  }

  function renderView() {
    if (!rootEl) return;
    const info = tokenInfo || {};
    const configured = Boolean(info.configured);

    rootEl.innerHTML = `
      <div class="view-header">
        <div>
          <h1 class="view-title">${App.escapeHtml(App.t("nav.settings"))}</h1>
          <p class="view-subtitle">${App.escapeHtml(App.t("settings.subtitle"))}</p>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" id="settings-refresh-btn">
          ${App.escapeHtml(App.t("dashboard.refresh"))}
        </button>
      </div>

      <section class="card">
        <div class="card-header">
          <div>
            <h2 class="card-title">${App.escapeHtml(App.t("settings.tokenCardTitle"))}</h2>
            <p class="form-hint" style="margin: 2px 0 0;">${App.escapeHtml(App.t("settings.tokenCardHint"))}</p>
          </div>
          <span class="badge ${configured ? "badge-success" : "badge-danger"}">
            ${App.escapeHtml(configured ? App.t("dashboard.tokenOk") : App.t("dashboard.tokenMissing"))}
          </span>
        </div>

        <div class="stat-kv-list" style="margin-bottom: 16px;">
          <div class="stat-kv">
            <span class="stat-kv-key">${App.escapeHtml(App.t("settings.currentMask"))}</span>
            <span class="stat-kv-val">${configured ? `<code>${App.escapeHtml(info.masked || "***")}</code>` : "—"}</span>
          </div>
          <div class="stat-kv">
            <span class="stat-kv-key">${App.escapeHtml(App.t("dashboard.account"))}</span>
            <span class="stat-kv-val">${App.escapeHtml(info.bot_user || App.t("status.offline"))}</span>
          </div>
          <div class="stat-kv">
            <span class="stat-kv-key">${App.escapeHtml(App.t("dashboard.mode"))}</span>
            <span class="stat-kv-val">${App.escapeHtml(info.mode ? App.t(`modes.${info.mode}`) : "—")}</span>
          </div>
        </div>

        <form id="token-update-form" class="stack-form" autocomplete="off">
          <div class="form-group">
            <label class="form-label" for="discord-token-input">${App.escapeHtml(App.t("settings.newTokenLabel"))}</label>
            <div class="input-with-btn">
              <input
                type="${revealToken ? "text" : "password"}"
                id="discord-token-input"
                class="form-input"
                placeholder="${App.escapeHtml(App.t("settings.newTokenPlaceholder"))}"
                value="${App.escapeHtml(tokenInputValue)}"
                autocomplete="new-password"
                spellcheck="false"
                required
              >
              <button type="button" class="btn btn-secondary btn-sm" id="token-reveal-btn">
                ${App.escapeHtml(revealToken ? App.t("settings.hide") : App.t("settings.show"))}
              </button>
            </div>
            <span class="form-hint">${App.escapeHtml(App.t("settings.newTokenHint"))}</span>
          </div>

          <div class="form-footer-row">
            <label class="checkbox-label">
              <input type="checkbox" id="token-reconnect-cb"${autoReconnect ? " checked" : ""}>
              <span>${App.escapeHtml(App.t("settings.autoReconnectLabel"))}</span>
            </label>

            <button type="submit" class="btn btn-primary" id="token-submit-btn"${submittingToken ? " disabled" : ""}>
              ${App.escapeHtml(submittingToken ? App.t("settings.verifying") : App.t("settings.verifyAndSaveBtn"))}
            </button>
          </div>
        </form>

        ${renderResultBanner()}
      </section>

      ${renderGeneralSettingsHtml()}
    `;

    bindEvents();
  }

  function updateSaveBarOnly() {
    if (!rootEl) return;
    const dirtyUpdates = getDirtyUpdates();
    const dirtyKeys = new Set(Object.keys(dirtyUpdates));
    const dirtyCount = dirtyKeys.size;

    const saveBar = rootEl.querySelector(".save-bar");
    if (saveBar) {
      saveBar.classList.toggle("save-bar-dirty", dirtyCount > 0);
      const infoEl = saveBar.querySelector(".save-bar-info");
      if (infoEl) {
        infoEl.innerHTML = dirtyCount > 0
          ? `<strong>${App.escapeHtml(App.t("settings.unsavedCount", { count: dirtyCount }))}</strong>`
          : `<span class="text-muted">${App.escapeHtml(App.t("settings.noUnsavedChanges"))}</span>`;
      }
      const resetBtn = rootEl.querySelector("#cfg-reset-btn");
      const saveBtn = rootEl.querySelector("#cfg-save-btn");
      if (resetBtn) resetBtn.disabled = dirtyCount === 0 || savingSettings;
      if (saveBtn) saveBtn.disabled = dirtyCount === 0 || savingSettings;
    }

    rootEl.querySelectorAll("[data-cfg-key]").forEach((el) => {
      const k = el.getAttribute("data-cfg-key");
      const group = el.closest(".form-group");
      if (group) group.classList.toggle("field-dirty", dirtyKeys.has(k));
    });
  }

  function bindEvents() {
    if (!rootEl) return;

    const refreshBtn = rootEl.querySelector("#settings-refresh-btn");
    if (refreshBtn) refreshBtn.addEventListener("click", () => fetchAll({ silent: false }));

    // --- Token form events ---
    const input = rootEl.querySelector("#discord-token-input");
    if (input) input.addEventListener("input", (ev) => { tokenInputValue = ev.target.value; });

    const revealBtn = rootEl.querySelector("#token-reveal-btn");
    if (revealBtn) {
      revealBtn.addEventListener("click", () => {
        revealToken = !revealToken;
        renderView();
      });
    }

    const reconnectCb = rootEl.querySelector("#token-reconnect-cb");
    if (reconnectCb) {
      reconnectCb.addEventListener("change", (ev) => { autoReconnect = ev.target.checked; });
    }

    const tokenForm = rootEl.querySelector("#token-update-form");
    if (tokenForm) {
      tokenForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        if (submittingToken) return;
        const candidate = tokenInputValue.trim();
        if (!candidate) return;

        if (tokenInfo && tokenInfo.configured) {
          const ok = await App.confirmModal({
            title: App.t("settings.tokenModalTitle"),
            message: App.t("settings.tokenModalBody"),
            confirmText: App.t("settings.verifyAndSaveBtn"),
            danger: true,
          });
          if (!ok) return;
        }

        submittingToken = true;
        lastVerifyResult = null;
        renderView();

        try {
          const resp = await App.apiFetch("/api/bot/token", {
            method: "POST",
            body: { token: candidate, auto_reconnect: autoReconnect },
          });
          tokenInputValue = "";
          revealToken = false;
          lastVerifyResult = { ok: true, bot: resp.verified_bot, reconnected: resp.reconnected };
          App.showToast(App.t("settings.tokenSavedToast"), "success");
          tokenInfo = await App.apiFetch("/api/bot/token", { silent: true });
          App.refreshStatus({ silent: true });
        } catch (err) {
          lastVerifyResult = { ok: false, error: err.message };
        } finally {
          submittingToken = false;
          renderView();
        }
      });
    }

    // --- General settings form events ---
    rootEl.querySelectorAll("[data-cfg-key]").forEach((el) => {
      const key = el.getAttribute("data-cfg-key");
      const kind = el.getAttribute("data-cfg-kind");

      if (kind === "bool") {
        el.addEventListener("change", (ev) => {
          draftValues[key] = Boolean(ev.target.checked);
          updateSaveBarOnly();
        });
      } else if (kind === "select_codec") {
        el.addEventListener("change", (ev) => {
          const newCodec = ev.target.value;
          draftValues.VIDEO_CODEC = newCodec;
          const schema = (settingsPayload && settingsPayload.schema) || {};
          const allowedPresets = (schema.video_presets && schema.video_presets[newCodec]) || [];
          if (!allowedPresets.includes(String(draftValues.VIDEO_PRESET))) {
            const defPreset = (schema.default_video_presets && schema.default_video_presets[newCodec]) || allowedPresets[0] || "";
            draftValues.VIDEO_PRESET = defPreset;
          }
          renderView();
        });
      } else if (kind === "select_preset") {
        el.addEventListener("change", (ev) => {
          draftValues[key] = ev.target.value;
          updateSaveBarOnly();
        });
      } else {
        const evtName = el.tagName === "SELECT" ? "change" : "input";
        el.addEventListener(evtName, (ev) => {
          draftValues[key] = ev.target.value;
          updateSaveBarOnly();
        });
      }
    });

    const resetBtn = rootEl.querySelector("#cfg-reset-btn");
    if (resetBtn) {
      resetBtn.addEventListener("click", () => {
        draftValues = cloneDraftFromPayload(settingsPayload);
        renderView();
      });
    }

    const genForm = rootEl.querySelector("#general-settings-form");
    if (genForm) {
      genForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        if (savingSettings) return;
        const updates = getDirtyUpdates();
        const keys = Object.keys(updates);
        if (!keys.length) return;

        savingSettings = true;
        updateSaveBarOnly();

        try {
          const resp = await App.apiFetch("/api/settings", {
            method: "PATCH",
            body: { updates },
          });
          settingsPayload = resp;
          draftValues = cloneDraftFromPayload(resp);
          const changed = resp.changed_keys || keys;
          App.showToast(
            App.t("settings.savedToast", { count: changed.length }),
            resp.restart_required ? "warning" : "success",
            5200
          );
          App.refreshStatus({ silent: true });
        } catch (_) {
          // apiFetch shows localized error toast
        } finally {
          savingSettings = false;
          renderView();
        }
      });
    }
  }

  App.registerView("settings", {
    render(root) {
      rootEl = root;
      renderView();
      fetchAll({ silent: false });
    },
    onStatus(status) {
      if (status && status.bot && tokenInfo) {
        tokenInfo.bot_user = status.bot.bot_user;
        tokenInfo.connected = status.bot.connected;
        tokenInfo.mode = status.bot.mode;
      }
    },
    unmount() {
      rootEl = null;
    },
  });
})();
