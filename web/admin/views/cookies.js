(() => {
  "use strict";

  const App = window.AdminApp;
  if (!App) return;

  let rootEl = null;
  let poolData = null;
  let loading = false;
  let addOpen = false;
  let addMode = "file"; // "file" | "paste"
  let draftFilename = "";
  let draftContent = "";
  let draftOverwrite = false;
  let savingCookie = false;

  // Tester state
  let selectedTestFile = "";
  let testUrlValue = "";
  let testUrlDirty = false;
  let testApplyToPool = false;
  let testSaveDefault = false;
  let testingCookie = false;
  let lastTestOutput = null; // { filename, result, applied }

  let cooldownTickTimer = null;

  function stopTicker() {
    if (cooldownTickTimer !== null) {
      clearInterval(cooldownTickTimer);
      cooldownTickTimer = null;
    }
  }

  function startTicker() {
    stopTicker();
    cooldownTickTimer = setInterval(() => {
      if (!rootEl || document.visibilityState !== "visible") return;
      const nowSec = Math.floor(Date.now() / 1000);
      let needReload = false;
      rootEl.querySelectorAll("[data-cooldown-until]").forEach((el) => {
        const until = Number(el.getAttribute("data-cooldown-until") || 0);
        const rem = Math.max(0, until - nowSec);
        el.textContent = rem > 0 ? App.formatDuration(rem) : "0s";
        if (rem === 0 && until > 0) {
          el.removeAttribute("data-cooldown-until");
          needReload = true;
        }
      });
      if (needReload) {
        fetchCookies({ silent: true });
      }
    }, 1000);
  }

  async function fetchCookies({ silent = false } = {}) {
    if (loading) return;
    loading = true;
    try {
      const data = await App.apiFetch("/api/cookies", { silent });
      poolData = data;
      if (!testUrlDirty && data.default_test_url) {
        testUrlValue = data.default_test_url;
      }
      const names = (data.items || []).map((it) => it.name);
      if (!names.includes(selectedTestFile)) {
        selectedTestFile = names[0] || "";
      }
      if (rootEl) renderView();
    } catch (_) {
      // apiFetch displays toast when silent=false
    } finally {
      loading = false;
    }
  }

  function statusBadgeHtml(item) {
    const st = item.status || "ACTIVE";
    if (st === "ACTIVE") {
      return `<span class="badge badge-success">${App.escapeHtml(App.t("cookies.status.ACTIVE"))}</span>`;
    }
    if (st === "COOLDOWN") {
      const untilAttr = item.cooldown_until_ts ? ` data-cooldown-until="${item.cooldown_until_ts}"` : "";
      const remText = App.formatDuration(item.cooldown_remaining_sec || 0);
      return `
        <div class="status-stack">
          <span class="badge badge-warning">${App.escapeHtml(App.t("cookies.status.COOLDOWN"))}</span>
          <span class="cooldown-timer" ${untilAttr}>${App.escapeHtml(remText)}</span>
        </div>
      `;
    }
    return `<span class="badge badge-danger">${App.escapeHtml(App.t("cookies.status.EXPIRED"))}</span>`;
  }

  function netscapeSummaryHtml(item) {
    const ns = item.netscape || {};
    const pills = [];
    pills.push(
      ns.has_auth_token
        ? `<span class="chip chip-ok">auth_token</span>`
        : `<span class="chip chip-danger">no auth_token</span>`
    );
    pills.push(
      ns.has_ct0
        ? `<span class="chip chip-ok">ct0</span>`
        : `<span class="chip chip-warning">no ct0</span>`
    );

    let expHtml = "";
    if (ns.nearest_auth_expiry_ts) {
      const expLabel = App.formatTimestamp(ns.nearest_auth_expiry_ts);
      const cls = ns.is_date_expired ? "text-danger" : "text-muted";
      expHtml = `<div class="cell-sub ${cls}">${App.escapeHtml(App.t("cookies.expiresLabel"))}: ${App.escapeHtml(expLabel)}</div>`;
    } else {
      expHtml = `<div class="cell-sub text-muted">${App.escapeHtml(App.t("cookies.countLabel", { x: ns.x_cookies ?? 0, total: ns.total_cookies ?? 0 }))}</div>`;
    }

    return `<div class="chip-row">${pills.join("")}</div>${expHtml}`;
  }

  function statsCellHtml(item) {
    const s = item.stats || {};
    const errLine = item.last_error_reason
      ? `<div class="cell-sub text-danger truncate-err" title="${App.escapeHtml(item.last_error_reason)}">${App.escapeHtml(item.last_error_reason)}</div>`
      : (item.last_used_ts
        ? `<div class="cell-sub text-muted">${App.escapeHtml(App.t("cookies.lastUsed"))}: ${App.escapeHtml(App.formatTimestamp(item.last_used_ts))}</div>`
        : `<div class="cell-sub text-muted">${App.escapeHtml(App.t("cookies.neverUsed"))}</div>`);

    return `
      <div class="chip-row">
        <span class="chip chip-ok" title="OK">✓ ${s.success ?? 0}</span>
        <span class="chip ${(s.rate_limit || 0) > 0 ? "chip-warning" : "chip-neutral"}" title="HTTP 429">429: ${s.rate_limit ?? 0}</span>
        <span class="chip ${(s.auth_error || 0) > 0 ? "chip-danger" : "chip-neutral"}" title="HTTP 401">401: ${s.auth_error ?? 0}</span>
        <span class="chip ${(s.forbidden || 0) > 0 ? "chip-neutral" : "chip-neutral"}" title="HTTP 403">403: ${s.forbidden ?? 0}</span>
      </div>
      ${errLine}
    `;
  }

  function testResultHtml() {
    if (!lastTestOutput) return "";
    const { filename, result, applied } = lastTestOutput;
    const ok = Boolean(result && result.ok);
    const st = (result && result.status) || "error";
    const badgeCls = ok
      ? "badge-success"
      : (st === "rate_limit" || st === "forbidden" ? "badge-warning" : "badge-danger");
    const statusLabel = App.t(`cookies.testStatuses.${st}`);

    const details = [];
    if (result.author_handle || result.author_name) {
      const who = result.author_handle
        ? `${result.author_name || ""} (@${result.author_handle})`.trim()
        : result.author_name;
      details.push(`<div class="stat-kv"><span class="stat-kv-key">${App.escapeHtml(App.t("cookies.testAuthor"))}</span><span class="stat-kv-val">${App.escapeHtml(who)}</span></div>`);
    }
    if (ok) {
      details.push(`<div class="stat-kv"><span class="stat-kv-key">${App.escapeHtml(App.t("cookies.testMedia"))}</span><span class="stat-kv-val">${result.media_count ?? 0}${result.quoted_media_count ? ` (+${result.quoted_media_count} quoted)` : ""}</span></div>`);
    }
    if (result.retry_after_sec) {
      details.push(`<div class="stat-kv"><span class="stat-kv-key">${App.escapeHtml(App.t("cookies.testRetryAfter"))}</span><span class="stat-kv-val">${App.escapeHtml(App.formatDuration(result.retry_after_sec))}</span></div>`);
    }
    details.push(`<div class="stat-kv"><span class="stat-kv-key">${App.escapeHtml(App.t("cookies.testLatency"))}</span><span class="stat-kv-val">${result.elapsed_ms ?? 0} ms</span></div>`);
    details.push(`<div class="stat-kv"><span class="stat-kv-key">${App.escapeHtml(App.t("cookies.testApplied"))}</span><span class="stat-kv-val">${App.escapeHtml(applied ? App.t("common.yes") : App.t("common.no"))}</span></div>`);

    const errBlock = result.error_message
      ? `<pre class="code-preview">${App.escapeHtml(result.error_message)}</pre>`
      : "";

    return `
      <div class="test-result-box ${ok ? "result-ok" : "result-fail"}">
        <div class="card-header" style="margin-bottom: 8px;">
          <div>
            <strong>${App.escapeHtml(filename)}</strong>
            <span class="cell-sub text-muted" style="margin-left: 8px;">${App.escapeHtml(result.canonical_url || "")}</span>
          </div>
          <span class="badge ${badgeCls}">${App.escapeHtml(statusLabel)}</span>
        </div>
        <div class="stat-kv-list" style="margin-top:0; padding-top:8px;">
          ${details.join("")}
        </div>
        ${errBlock}
      </div>
    `;
  }

  function renderView() {
    if (!rootEl) return;
    const summary = (poolData && poolData.summary) || { active: 0, cooldown: 0, expired: 0, skipped: 0, total: 0 };
    const items = (poolData && poolData.items) || [];
    const skipped = (poolData && poolData.skipped) || [];

    const rowsHtml = items.length
      ? items.map((item) => `
          <tr>
            <td>
              <div class="cell-title"><code>${App.escapeHtml(item.name)}</code></div>
              <div class="cell-sub text-muted">${App.escapeHtml(App.formatBytes(item.size_bytes))} · ${App.escapeHtml(App.formatTimestamp(item.mtime_ts))}</div>
            </td>
            <td>${statusBadgeHtml(item)}</td>
            <td>${netscapeSummaryHtml(item)}</td>
            <td>${statsCellHtml(item)}</td>
            <td>
              <div class="action-row">
                <button type="button" class="btn btn-secondary btn-sm" data-action="pick-test" data-name="${App.escapeHtml(item.name)}">
                  ${App.escapeHtml(App.t("cookies.btnTest"))}
                </button>
                ${item.status !== "ACTIVE" ? `
                  <button type="button" class="btn btn-warning btn-sm" data-action="reset" data-name="${App.escapeHtml(item.name)}">
                    ${App.escapeHtml(App.t("cookies.btnReset"))}
                  </button>
                ` : ""}
                <button type="button" class="btn btn-danger btn-sm" data-action="delete" data-name="${App.escapeHtml(item.name)}">
                  ${App.escapeHtml(App.t("cookies.btnDelete"))}
                </button>
              </div>
            </td>
          </tr>
        `).join("")
      : `<tr><td colspan="5" class="empty-cell">${App.escapeHtml(App.t("cookies.emptyPool"))}</td></tr>`;

    const skippedHtml = skipped.length
      ? `
        <div class="skipped-box">
          <div class="skipped-title">${App.escapeHtml(App.t("cookies.skippedTitle"))} (${skipped.length})</div>
          <ul class="skipped-list">
            ${skipped.map((s) => `<li><code>${App.escapeHtml(s.name)}</code> — ${App.escapeHtml(s.reason)}</li>`).join("")}
          </ul>
        </div>
      `
      : "";

    const selectOptionsHtml = items.length
      ? items.map((it) => `<option value="${App.escapeHtml(it.name)}"${it.name === selectedTestFile ? " selected" : ""}>${App.escapeHtml(it.name)} (${App.escapeHtml(it.status)})</option>`).join("")
      : `<option value="">${App.escapeHtml(App.t("cookies.noFilesOption"))}</option>`;

    const addSectionHtml = addOpen
      ? `
        <section class="card" id="cookie-add-card">
          <div class="card-header">
            <h2 class="card-title">${App.escapeHtml(App.t("cookies.addCardTitle"))}</h2>
            <div class="subtab-group" role="tablist">
              <button type="button" class="subtab-btn${addMode === "file" ? " active" : ""}" data-add-mode="file">${App.escapeHtml(App.t("cookies.tabUpload"))}</button>
              <button type="button" class="subtab-btn${addMode === "paste" ? " active" : ""}" data-add-mode="paste">${App.escapeHtml(App.t("cookies.tabPaste"))}</button>
            </div>
          </div>

          <form id="cookie-add-form" class="stack-form">
            ${addMode === "file" ? `
              <div class="dropzone" id="cookie-dropzone">
                <input type="file" id="cookie-file-input" accept=".txt,text/plain" hidden>
                <div class="dropzone-title">${App.escapeHtml(App.t("cookies.dropzoneTitle"))}</div>
                <div class="dropzone-hint">${App.escapeHtml(App.t("cookies.dropzoneHint"))}</div>
                <button type="button" class="btn btn-secondary btn-sm" id="cookie-browse-btn">${App.escapeHtml(App.t("cookies.chooseFile"))}</button>
                ${draftContent ? `<div class="dropzone-loaded">${App.escapeHtml(App.t("cookies.fileLoaded", { name: draftFilename || "file.txt", size: App.formatBytes(new Blob([draftContent]).size) }))}</div>` : ""}
              </div>
            ` : ""}

            <div class="form-grid">
              <div class="form-group">
                <label class="form-label" for="cookie-filename-input">${App.escapeHtml(App.t("cookies.filenameLabel"))}</label>
                <input type="text" id="cookie-filename-input" class="form-input" placeholder="account_1.txt" value="${App.escapeHtml(draftFilename)}" required>
                <span class="form-hint">${App.escapeHtml(App.t("cookies.filenameHint"))}</span>
              </div>
            </div>

            ${addMode === "paste" ? `
              <div class="form-group">
                <label class="form-label" for="cookie-content-textarea">${App.escapeHtml(App.t("cookies.contentLabel"))}</label>
                <textarea id="cookie-content-textarea" class="form-textarea mono-area" rows="7" placeholder="# Netscape HTTP Cookie File&#10;.x.com&#9;TRUE&#9;/&#9;TRUE&#9;...">${App.escapeHtml(draftContent)}</textarea>
                <span class="form-hint">${App.escapeHtml(App.t("cookies.contentHint"))}</span>
              </div>
            ` : ""}

            <div class="form-footer-row">
              <label class="checkbox-label">
                <input type="checkbox" id="cookie-overwrite-cb"${draftOverwrite ? " checked" : ""}>
                <span>${App.escapeHtml(App.t("cookies.overwriteLabel"))}</span>
              </label>

              <div class="action-row">
                <button type="button" class="btn btn-ghost" id="cookie-cancel-add">${App.escapeHtml(App.t("modals.cancel"))}</button>
                <button type="submit" class="btn btn-primary" id="cookie-save-btn"${savingCookie ? " disabled" : ""}>
                  ${App.escapeHtml(savingCookie ? App.t("cookies.saving") : App.t("cookies.saveBtn"))}
                </button>
              </div>
            </div>
          </form>
        </section>
      `
      : "";

    rootEl.innerHTML = `
      <div class="view-header">
        <div>
          <h1 class="view-title">${App.escapeHtml(App.t("cookies.title"))}</h1>
          <p class="view-subtitle">${App.escapeHtml(App.t("cookies.subtitle"))}</p>
        </div>
        <div class="action-row">
          <button type="button" class="btn btn-secondary btn-sm" id="cookies-refresh-btn">${App.escapeHtml(App.t("dashboard.refresh"))}</button>
          <button type="button" class="btn btn-primary btn-sm" id="cookies-toggle-add-btn">
            ${App.escapeHtml(addOpen ? App.t("cookies.hideAddBtn") : App.t("cookies.addBtn"))}
          </button>
        </div>
      </div>

      <div class="summary-strip">
        <span class="badge badge-success">${App.escapeHtml(App.t("dashboard.active"))}: ${summary.active ?? 0}</span>
        <span class="badge badge-warning">${App.escapeHtml(App.t("dashboard.cooldown"))}: ${summary.cooldown ?? 0}</span>
        <span class="badge badge-danger">${App.escapeHtml(App.t("dashboard.expired"))}: ${summary.expired ?? 0}</span>
        <span class="badge badge-neutral">${App.escapeHtml(App.t("dashboard.skipped"))}: ${summary.skipped ?? 0}</span>
      </div>

      ${addSectionHtml}

      <section class="card">
        <div class="card-header">
          <h2 class="card-title">${App.escapeHtml(App.t("cookies.poolTitle"))} (${items.length})</h2>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>${App.escapeHtml(App.t("cookies.colFile"))}</th>
                <th>${App.escapeHtml(App.t("cookies.colStatus"))}</th>
                <th>${App.escapeHtml(App.t("cookies.colNetscape"))}</th>
                <th>${App.escapeHtml(App.t("cookies.colStats"))}</th>
                <th>${App.escapeHtml(App.t("cookies.colActions"))}</th>
              </tr>
            </thead>
            <tbody>
              ${rowsHtml}
            </tbody>
          </table>
        </div>
        ${skippedHtml}
      </section>

      <section class="card" id="cookie-tester-card">
        <div class="card-header">
          <div>
            <h2 class="card-title">${App.escapeHtml(App.t("cookies.testerTitle"))}</h2>
            <p class="form-hint" style="margin: 2px 0 0;">${App.escapeHtml(App.t("cookies.testerHint"))}</p>
          </div>
        </div>

        <form id="cookie-test-form" class="stack-form">
          <div class="form-grid">
            <div class="form-group">
              <label class="form-label" for="tester-file-select">${App.escapeHtml(App.t("cookies.testerFileLabel"))}</label>
              <select id="tester-file-select" class="form-select"${items.length ? "" : " disabled"}>
                ${selectOptionsHtml}
              </select>
            </div>
            <div class="form-group" style="grid-column: span 2;">
              <label class="form-label" for="tester-url-input">${App.escapeHtml(App.t("cookies.testerUrlLabel"))}</label>
              <input type="url" id="tester-url-input" class="form-input" placeholder="https://x.com/username/status/1234567890" value="${App.escapeHtml(testUrlValue)}">
            </div>
          </div>

          <div class="form-footer-row">
            <div class="checkbox-stack">
              <label class="checkbox-label">
                <input type="checkbox" id="tester-apply-cb"${testApplyToPool ? " checked" : ""}>
                <span>${App.escapeHtml(App.t("cookies.testerApplyLabel"))}</span>
              </label>
              <label class="checkbox-label">
                <input type="checkbox" id="tester-save-default-cb"${testSaveDefault ? " checked" : ""}>
                <span>${App.escapeHtml(App.t("cookies.testerSaveDefaultLabel"))}</span>
              </label>
            </div>

            <button type="submit" class="btn btn-primary" id="tester-run-btn"${testingCookie || !items.length ? " disabled" : ""}>
              ${App.escapeHtml(testingCookie ? App.t("cookies.testing") : App.t("cookies.runTestBtn"))}
            </button>
          </div>
        </form>

        ${testResultHtml()}
      </section>
    `;

    bindViewEvents();
  }

  function handleSelectedFile(file) {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      draftContent = String(reader.result || "");
      let name = file.name || "cookies.txt";
      if (!name.toLowerCase().endsWith(".txt")) name += ".txt";
      draftFilename = name.replace(/[^A-Za-z0-9._-]/g, "_");
      renderView();
    };
    reader.readAsText(file);
  }

  function bindViewEvents() {
    if (!rootEl) return;

    const refreshBtn = rootEl.querySelector("#cookies-refresh-btn");
    if (refreshBtn) refreshBtn.addEventListener("click", () => fetchCookies({ silent: false }));

    const toggleAddBtn = rootEl.querySelector("#cookies-toggle-add-btn");
    if (toggleAddBtn) {
      toggleAddBtn.addEventListener("click", () => {
        addOpen = !addOpen;
        renderView();
      });
    }

    // Add form events
    rootEl.querySelectorAll("[data-add-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        addMode = btn.dataset.addMode;
        renderView();
      });
    });

    const cancelAdd = rootEl.querySelector("#cookie-cancel-add");
    if (cancelAdd) {
      cancelAdd.addEventListener("click", () => {
        addOpen = false;
        draftFilename = "";
        draftContent = "";
        draftOverwrite = false;
        renderView();
      });
    }

    const fnInput = rootEl.querySelector("#cookie-filename-input");
    if (fnInput) {
      fnInput.addEventListener("input", (ev) => { draftFilename = ev.target.value; });
    }

    const textArea = rootEl.querySelector("#cookie-content-textarea");
    if (textArea) {
      textArea.addEventListener("input", (ev) => { draftContent = ev.target.value; });
    }

    const overwriteCb = rootEl.querySelector("#cookie-overwrite-cb");
    if (overwriteCb) {
      overwriteCb.addEventListener("change", (ev) => { draftOverwrite = ev.target.checked; });
    }

    const fileInput = rootEl.querySelector("#cookie-file-input");
    const browseBtn = rootEl.querySelector("#cookie-browse-btn");
    const dropzone = rootEl.querySelector("#cookie-dropzone");
    if (browseBtn && fileInput) {
      browseBtn.addEventListener("click", () => fileInput.click());
      fileInput.addEventListener("change", () => {
        if (fileInput.files && fileInput.files[0]) handleSelectedFile(fileInput.files[0]);
      });
    }
    if (dropzone) {
      dropzone.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        dropzone.classList.add("drag-over");
      });
      dropzone.addEventListener("dragleave", () => dropzone.classList.remove("drag-over"));
      dropzone.addEventListener("drop", (ev) => {
        ev.preventDefault();
        dropzone.classList.remove("drag-over");
        if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0]) {
          handleSelectedFile(ev.dataTransfer.files[0]);
        }
      });
    }

    const addForm = rootEl.querySelector("#cookie-add-form");
    if (addForm) {
      addForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        if (savingCookie) return;
        const filename = (draftFilename || "").trim();
        const content = draftContent || "";
        if (!filename) {
          App.showToast(App.t("errors.INVALID_COOKIE_FILENAME"), "warning");
          return;
        }
        if (!content.trim()) {
          App.showToast(App.t("errors.COOKIE_EMPTY"), "warning");
          return;
        }

        savingCookie = true;
        renderView();
        try {
          const resp = await App.apiFetch("/api/cookies", {
            method: "POST",
            body: { filename, content, overwrite: draftOverwrite },
          });
          App.showToast(App.t("cookies.savedToast", { name: resp.item.name }), "success");
          if (Array.isArray(resp.warnings) && resp.warnings.length) {
            const warnText = resp.warnings.map((w) => App.t(`cookies.warnings.${w}`)).join("; ");
            App.showToast(`${App.t("cookies.warningPrefix")}: ${warnText}`, "warning", 6500);
          }
          selectedTestFile = resp.item.name;
          addOpen = false;
          draftFilename = "";
          draftContent = "";
          draftOverwrite = false;
          await fetchCookies({ silent: true });
          App.refreshStatus({ silent: true });
        } catch (_) {
          // Toast shown by apiFetch
        } finally {
          savingCookie = false;
          renderView();
        }
      });
    }

    // Table action buttons
    rootEl.querySelectorAll("[data-action='pick-test']").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedTestFile = btn.dataset.name;
        renderView();
        const testerCard = rootEl.querySelector("#cookie-tester-card");
        if (testerCard) testerCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
    });

    rootEl.querySelectorAll("[data-action='reset']").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const name = btn.dataset.name;
        btn.disabled = true;
        try {
          await App.apiFetch(`/api/cookies/${encodeURIComponent(name)}/reset`, { method: "POST" });
          App.showToast(App.t("cookies.resetToast", { name }), "success");
          await fetchCookies({ silent: true });
          App.refreshStatus({ silent: true });
        } catch (_) {
          btn.disabled = false;
        }
      });
    });

    rootEl.querySelectorAll("[data-action='delete']").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const name = btn.dataset.name;
        const ok = await App.confirmModal({
          title: App.t("cookies.deleteModalTitle"),
          message: App.t("cookies.deleteModalBody", { name }),
          confirmText: App.t("cookies.btnDelete"),
          danger: true,
        });
        if (!ok) return;
        btn.disabled = true;
        try {
          await App.apiFetch(`/api/cookies/${encodeURIComponent(name)}`, { method: "DELETE" });
          App.showToast(App.t("cookies.deletedToast", { name }), "success");
          if (lastTestOutput && lastTestOutput.filename === name) {
            lastTestOutput = null;
          }
          await fetchCookies({ silent: true });
          App.refreshStatus({ silent: true });
        } catch (_) {
          btn.disabled = false;
        }
      });
    });

    // Tester form events
    const fileSelect = rootEl.querySelector("#tester-file-select");
    if (fileSelect) {
      fileSelect.addEventListener("change", (ev) => { selectedTestFile = ev.target.value; });
    }
    const urlInput = rootEl.querySelector("#tester-url-input");
    if (urlInput) {
      urlInput.addEventListener("input", (ev) => {
        testUrlValue = ev.target.value;
        testUrlDirty = true;
      });
    }
    const applyCb = rootEl.querySelector("#tester-apply-cb");
    if (applyCb) {
      applyCb.addEventListener("change", (ev) => { testApplyToPool = ev.target.checked; });
    }
    const saveDefCb = rootEl.querySelector("#tester-save-default-cb");
    if (saveDefCb) {
      saveDefCb.addEventListener("change", (ev) => { testSaveDefault = ev.target.checked; });
    }

    const testForm = rootEl.querySelector("#cookie-test-form");
    if (testForm) {
      testForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        if (testingCookie || !selectedTestFile) return;
        testingCookie = true;
        renderView();
        try {
          const resp = await App.apiFetch(`/api/cookies/${encodeURIComponent(selectedTestFile)}/test`, {
            method: "POST",
            body: {
              url: testUrlValue.trim() || null,
              apply_to_pool: testApplyToPool,
              save_as_default_url: testSaveDefault,
            },
          });
          lastTestOutput = {
            filename: resp.filename,
            result: resp.result,
            applied: resp.applied_to_pool,
          };
          if (resp.default_test_url && testSaveDefault) {
            testUrlValue = resp.default_test_url;
            testUrlDirty = false;
          }
          await fetchCookies({ silent: true });
          App.refreshStatus({ silent: true });
        } catch (_) {
          // Toast displayed by apiFetch
        } finally {
          testingCookie = false;
          renderView();
        }
      });
    }
  }

  App.registerView("cookies", {
    render(root) {
      rootEl = root;
      renderView();
      startTicker();
      fetchCookies({ silent: false });
    },
    unmount() {
      stopTicker();
      rootEl = null;
    },
  });
})();
