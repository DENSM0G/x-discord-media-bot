(() => {
  "use strict";

  const App = window.AdminApp;
  if (!App) return;

  const QUEUE_POLL_MS = 4000;

  let rootEl = null;
  let activeTab = "queue"; // "queue" | "archive"
  let pollTimer = null;

  // Queue state
  let queueData = null;
  let queueLoading = false;

  // Archive state
  let archiveData = null;
  let archiveLoading = false;
  let searchQuery = "";
  let sortMode = "newest";
  let currentPage = 1;
  let searchDebounce = null;

  // Delete post choice modal state
  let deleteTargetPost = null; // post item object
  let deletingPost = false;

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(() => {
      if (!rootEl || document.visibilityState !== "visible") return;
      if (activeTab === "queue" && !deleteTargetPost) {
        fetchQueue({ silent: true });
      }
    }, QUEUE_POLL_MS);
  }

  async function fetchQueue({ silent = false } = {}) {
    if (queueLoading) return;
    queueLoading = true;
    try {
      queueData = await App.apiFetch("/api/queue", { silent });
      if (rootEl && activeTab === "queue") renderView();
    } catch (_) {
    } finally {
      queueLoading = false;
    }
  }

  async function fetchArchive({ silent = false } = {}) {
    if (archiveLoading) return;
    archiveLoading = true;
    try {
      const params = new URLSearchParams({
        search: searchQuery,
        sort: sortMode,
        page: String(currentPage),
        per_page: "24",
      });
      archiveData = await App.apiFetch(`/api/posts?${params.toString()}`, { silent });
      if (archiveData && archiveData.page) {
        currentPage = archiveData.page;
      }
      if (rootEl && activeTab === "archive") renderView();
    } catch (_) {
    } finally {
      archiveLoading = false;
    }
  }

  function renderStageBadge(stage) {
    const key = `queue.stages.${stage || "starting"}`;
    const clsMap = {
      starting: "badge-neutral",
      extracting: "badge-info",
      probing: "badge-info",
      encoding: "badge-warning",
      uploading: "badge-success",
    };
    const cls = clsMap[stage] || "badge-info";
    return `<span class="badge ${cls}">${App.escapeHtml(App.t(key))}</span>`;
  }

  function renderQueueTabHtml() {
    const data = queueData || { active: [], pending: [], counts: { active: 0, pending: 0 } };
    const activeJobs = data.active || [];
    const pendingJobs = data.pending || [];

    const activeCardsHtml = activeJobs.length
      ? `<div class="card-grid">
          ${activeJobs.map((job) => {
            const urls = Array.isArray(job.urls) ? job.urls : [];
            const curIdx = Math.min(urls.length, Number(job.current_url_index || 0) + 1);
            const curUrl = urls[Number(job.current_url_index || 0)] || urls[0] || "";
            return `
              <article class="card stat-card active-job-card">
                <div class="card-header" style="margin-bottom: 6px;">
                  <strong>${App.escapeHtml(job.author_display_name || "User")}</strong>
                  ${renderStageBadge(job.stage)}
                </div>
                <div class="cell-sub text-muted">
                  ID: <code>${App.escapeHtml(job.message_id)}</code> · Ch: <code>${App.escapeHtml(job.channel_id)}</code>
                </div>
                <div class="job-url-line">
                  ${curUrl ? `<a href="${App.escapeHtml(curUrl)}" target="_blank" rel="noopener noreferrer">${App.escapeHtml(curUrl)}</a>` : "—"}
                </div>
                <div class="stat-kv-list" style="margin-top: 4px; padding-top: 8px;">
                  <div class="stat-kv">
                    <span class="stat-kv-key">${App.escapeHtml(App.t("queue.colProgress"))}</span>
                    <span class="stat-kv-val">${curIdx} / ${urls.length}</span>
                  </div>
                  <div class="stat-kv">
                    <span class="stat-kv-key">${App.escapeHtml(App.t("queue.elapsed"))}</span>
                    <span class="stat-kv-val">${App.escapeHtml(App.formatDuration(job.elapsed_sec))}</span>
                  </div>
                </div>
              </article>
            `;
          }).join("")}
        </div>`
      : `<div class="empty-state text-muted">${App.escapeHtml(App.t("queue.noActiveJobs"))}</div>`;

    const pendingRowsHtml = pendingJobs.length
      ? pendingJobs.map((job) => {
          const urls = Array.isArray(job.urls) ? job.urls : [];
          const firstUrl = urls[0] || "";
          const moreCount = Math.max(0, urls.length - 1);
          return `
            <tr>
              <td>
                <div class="cell-title">${App.escapeHtml(job.author_display_name || "User")}</div>
                <div class="cell-sub text-muted">Msg: <code>${App.escapeHtml(job.message_id)}</code></div>
              </td>
              <td>
                <div class="truncate-url">
                  ${firstUrl ? `<a href="${App.escapeHtml(firstUrl)}" target="_blank" rel="noopener noreferrer">${App.escapeHtml(firstUrl)}</a>` : "—"}
                </div>
                ${moreCount > 0 ? `<div class="cell-sub text-muted">${App.escapeHtml(App.t("queue.moreLinks", { count: moreCount }))}</div>` : ""}
                ${job.user_comment ? `<div class="cell-sub text-muted">“${App.escapeHtml(job.user_comment)}”</div>` : ""}
              </td>
              <td>${Number(job.next_url_index || 0)} / ${urls.length}</td>
              <td>
                <div>${App.escapeHtml(App.formatTimestamp(job.created_at_ts))}</div>
                <div class="cell-sub text-muted">${App.escapeHtml(App.formatDuration(job.wait_sec))}</div>
              </td>
              <td>
                <button type="button" class="btn btn-danger btn-sm" data-cancel-job="${App.escapeHtml(job.message_id)}">
                  ${App.escapeHtml(App.t("queue.btnCancelJob"))}
                </button>
              </td>
            </tr>
          `;
        }).join("")
      : `<tr><td colspan="5" class="empty-cell">${App.escapeHtml(App.t("queue.noPendingJobs"))}</td></tr>`;

    return `
      <section class="card">
        <div class="card-header">
          <h2 class="card-title">${App.escapeHtml(App.t("queue.activeTitle"))} (${activeJobs.length})</h2>
          <span class="badge ${activeJobs.length ? "badge-info" : "badge-neutral"}">
            ${App.escapeHtml(data.mode ? App.t(`modes.${data.mode}`) : "—")}
          </span>
        </div>
        ${activeCardsHtml}
      </section>

      <section class="card">
        <div class="card-header">
          <h2 class="card-title">${App.escapeHtml(App.t("queue.pendingTitle"))} (${pendingJobs.length})</h2>
          <button type="button" class="btn btn-danger btn-sm" id="clear-queue-btn"${pendingJobs.length ? "" : " disabled"}>
            ${App.escapeHtml(App.t("queue.btnClearQueue"))}
          </button>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>${App.escapeHtml(App.t("queue.colAuthor"))}</th>
                <th>${App.escapeHtml(App.t("queue.colLinks"))}</th>
                <th>${App.escapeHtml(App.t("queue.colProgress"))}</th>
                <th>${App.escapeHtml(App.t("queue.colQueuedAt"))}</th>
                <th>${App.escapeHtml(App.t("cookies.colActions"))}</th>
              </tr>
            </thead>
            <tbody>
              ${pendingRowsHtml}
            </tbody>
          </table>
        </div>
      </section>
    `;
  }

  function renderArchiveTabHtml() {
    const data = archiveData || { items: [], total: 0, total_all: 0, page: 1, total_pages: 1, disk: {} };
    const items = data.items || [];
    const disk = data.disk || {};

    const cardsHtml = items.length
      ? `<div class="post-grid">
          ${items.map((post) => {
            const counts = post.counts || {};
            const countChips = [];
            if (counts.images) countChips.push(`<span class="chip">🖼 ${counts.images}</span>`);
            if (counts.videos) countChips.push(`<span class="chip">🎬 ${counts.videos}</span>`);
            if (counts.gifs) countChips.push(`<span class="chip">GIF ${counts.gifs}</span>`);

            const thumbBlock = post.thumb_url
              ? `<img src="${App.escapeHtml(post.thumb_url)}" alt="${App.escapeHtml(post.author_handle || post.folder_name)}" loading="lazy" decoding="async">`
              : `<div class="post-thumb-fallback">▤</div>`;

            const authorLine = post.author_handle
              ? `${post.author_name} (@${post.author_handle})`
              : (post.author_name || "Unknown");

            return `
              <article class="card post-card">
                <div class="post-thumb-wrap">
                  ${thumbBlock}
                  <span class="post-fifo-badge" title="${App.escapeHtml(App.t("archive.fifoTooltip"))}">
                    FIFO #${post.fifo_position}/${post.total_posts}
                  </span>
                  <span class="post-size-badge">${App.escapeHtml(App.formatBytes(post.size_bytes))}</span>
                </div>

                <div class="post-card-body">
                  <div class="post-card-author" title="${App.escapeHtml(authorLine)}">${App.escapeHtml(authorLine)}</div>
                  <div class="cell-sub text-muted">
                    ${App.escapeHtml(App.t("archive.sentBy"))}: <strong>${App.escapeHtml((post.discord && post.discord.author_display_name) || post.url_username || "—")}</strong>
                    · ${App.escapeHtml(App.formatTimestamp(post.created_at_ts))}
                  </div>
                  ${post.post_text ? `<p class="post-card-text">${App.escapeHtml(post.post_text)}</p>` : ""}
                  <div class="chip-row" style="margin-top: auto;">
                    ${countChips.join("")}
                    ${post.extractor_used ? `<span class="chip">${App.escapeHtml(post.extractor_used)}</span>` : ""}
                  </div>
                </div>

                <div class="post-card-footer">
                  <div class="action-row">
                    ${post.gallery_url ? `<a class="btn btn-secondary btn-sm" href="${App.escapeHtml(post.gallery_url)}" target="_blank" rel="noopener noreferrer">${App.escapeHtml(App.t("archive.btnGallery"))} ↗</a>` : ""}
                    ${post.original_url ? `<a class="btn btn-ghost btn-sm" href="${App.escapeHtml(post.original_url)}" target="_blank" rel="noopener noreferrer">X ↗</a>` : ""}
                  </div>
                  <button
                    type="button"
                    class="btn btn-danger btn-sm"
                    data-delete-post="${App.escapeHtml(post.folder_name)}"
                    ${post.is_active ? "disabled" : ""}
                  >
                    ${App.escapeHtml(App.t("cookies.btnDelete"))}
                  </button>
                </div>
              </article>
            `;
          }).join("")}
        </div>`
      : `<section class="card"><div class="empty-state text-muted">${App.escapeHtml(App.t("archive.empty"))}</div></section>`;

    const paginationHtml = data.total_pages > 1
      ? `
        <div class="pagination-bar">
          <button type="button" class="btn btn-secondary btn-sm" id="arch-prev-btn"${data.page <= 1 ? " disabled" : ""}>
            ← ${App.escapeHtml(App.t("archive.prevPage"))}
          </button>
          <span class="text-muted">${App.escapeHtml(App.t("archive.pageOf", { page: data.page, total: data.total_pages }))}</span>
          <button type="button" class="btn btn-secondary btn-sm" id="arch-next-btn"${data.page >= data.total_pages ? " disabled" : ""}>
            ${App.escapeHtml(App.t("archive.nextPage"))} →
          </button>
        </div>
      `
      : "";

    return `
      <section class="card archive-toolbar-card">
        <div class="archive-toolbar">
          <input
            type="search"
            id="archive-search-input"
            class="form-input archive-search"
            placeholder="${App.escapeHtml(App.t("archive.searchPlaceholder"))}"
            value="${App.escapeHtml(searchQuery)}"
          >
          <select id="archive-sort-select" class="form-select archive-sort">
            <option value="newest"${sortMode === "newest" ? " selected" : ""}>${App.escapeHtml(App.t("archive.sort.newest"))}</option>
            <option value="oldest"${sortMode === "oldest" ? " selected" : ""}>${App.escapeHtml(App.t("archive.sort.oldest"))}</option>
            <option value="largest"${sortMode === "largest" ? " selected" : ""}>${App.escapeHtml(App.t("archive.sort.largest"))}</option>
            <option value="fifo"${sortMode === "fifo" ? " selected" : ""}>${App.escapeHtml(App.t("archive.sort.fifo"))}</option>
          </select>
          <div class="archive-stats-summary text-muted">
            ${App.escapeHtml(App.t("archive.showingCount", { shown: items.length, filtered: data.total ?? 0, all: data.total_all ?? 0 }))}
            · ${App.escapeHtml(App.formatBytes(disk.used_by_posts_bytes || 0))}
          </div>
        </div>
      </section>

      ${cardsHtml}
      ${paginationHtml}
    `;
  }

  function renderDeleteModalHtml() {
    if (!deleteTargetPost) return "";
    const p = deleteTargetPost;
    const label = p.author_handle ? `@${p.author_handle} (${p.folder_name})` : p.folder_name;
    const hasDiscordMsgs = Boolean(p.discord && p.discord.bot_message_ids_count > 0);

    return `
      <div class="modal-backdrop" id="post-delete-modal" role="dialog" aria-modal="true">
        <div class="modal-card card" style="max-width: 520px;">
          <div class="modal-header">
            <h2 class="modal-title">${App.escapeHtml(App.t("archive.deleteModalTitle"))}</h2>
            <button type="button" class="icon-btn" id="pd-close-btn" aria-label="Close">✕</button>
          </div>
          <div class="modal-body">
            <p style="margin: 0 0 12px;">
              ${App.escapeHtml(App.t("archive.deleteModalTarget", { target: label, size: App.formatBytes(p.size_bytes) }))}
            </p>
            <div class="delete-mode-options">
              <button type="button" class="delete-option-btn" id="pd-disk-only-btn"${deletingPost ? " disabled" : ""}>
                <strong>${App.escapeHtml(App.t("archive.deleteDiskTitle"))}</strong>
                <span>${App.escapeHtml(App.t("archive.deleteDiskDesc"))}</span>
              </button>
              <button type="button" class="delete-option-btn delete-option-danger" id="pd-full-retract-btn"${deletingPost ? " disabled" : ""}>
                <strong>${App.escapeHtml(App.t("archive.deleteFullTitle"))}</strong>
                <span>${App.escapeHtml(hasDiscordMsgs ? App.t("archive.deleteFullDesc") : App.t("archive.deleteFullNoMsgDesc"))}</span>
              </button>
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" id="pd-cancel-btn"${deletingPost ? " disabled" : ""}>
              ${App.escapeHtml(App.t("modals.cancel"))}
            </button>
          </div>
        </div>
      </div>
    `;
  }

  function renderView() {
    if (!rootEl) return;
    const qCounts = (queueData && queueData.counts) || { active: 0, pending: 0 };
    const totalArchived = archiveData ? archiveData.total_all : null;

    rootEl.innerHTML = `
      <div class="view-header">
        <div>
          <h1 class="view-title">${App.escapeHtml(App.t("nav.queue"))}</h1>
          <p class="view-subtitle">${App.escapeHtml(App.t("queue.subtitle"))}</p>
        </div>
        <div class="action-row">
          <div class="subtab-group" role="tablist">
            <button type="button" class="subtab-btn${activeTab === "queue" ? " active" : ""}" data-qa-tab="queue">
              ${App.escapeHtml(App.t("queue.tabQueue"))} (${(qCounts.active || 0) + (qCounts.pending || 0)})
            </button>
            <button type="button" class="subtab-btn${activeTab === "archive" ? " active" : ""}" data-qa-tab="archive">
              ${App.escapeHtml(App.t("queue.tabArchive"))}${totalArchived !== null ? ` (${totalArchived})` : ""}
            </button>
          </div>
          <button type="button" class="btn btn-secondary btn-sm" id="qa-refresh-btn">
            ${App.escapeHtml(App.t("dashboard.refresh"))}
          </button>
        </div>
      </div>

      ${activeTab === "queue" ? renderQueueTabHtml() : renderArchiveTabHtml()}
      ${renderDeleteModalHtml()}
    `;

    bindEvents();
  }

  async function executePostDelete(mode) {
    if (!deleteTargetPost || deletingPost) return;
    const folder = deleteTargetPost.folder_name;
    deletingPost = true;
    renderView();
    try {
      const resp = await App.apiFetch(`/api/posts/${encodeURIComponent(folder)}?mode=${encodeURIComponent(mode)}`, {
        method: "DELETE",
      });
      deleteTargetPost = null;
      const msgKey = mode === "full_retract" ? "archive.deletedFullToast" : "archive.deletedDiskToast";
      App.showToast(App.t(msgKey, { folder }), "success");
      if (mode === "full_retract" && resp.discord_result && resp.discord_result.bot_online === false) {
        App.showToast(App.t("archive.botOfflineRetractWarn"), "warning", 5500);
      }
      await fetchArchive({ silent: true });
      App.refreshStatus({ silent: true });
    } catch (_) {
    } finally {
      deletingPost = false;
      renderView();
    }
  }

  function bindEvents() {
    if (!rootEl) return;

    rootEl.querySelectorAll("[data-qa-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextTab = btn.dataset.qaTab;
        if (nextTab === activeTab) return;
        activeTab = nextTab;
        renderView();
        if (activeTab === "queue") fetchQueue({ silent: false });
        else fetchArchive({ silent: false });
      });
    });

    const refreshBtn = rootEl.querySelector("#qa-refresh-btn");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => {
        if (activeTab === "queue") fetchQueue({ silent: false });
        else fetchArchive({ silent: false });
      });
    }

    // Queue actions
    rootEl.querySelectorAll("[data-cancel-job]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const msgId = btn.dataset.cancelJob;
        const ok = await App.confirmModal({
          title: App.t("queue.cancelJobTitle"),
          message: App.t("queue.cancelJobBody", { id: msgId }),
          confirmText: App.t("queue.btnCancelJob"),
          danger: true,
        });
        if (!ok) return;
        btn.disabled = true;
        try {
          await App.apiFetch(`/api/queue/${encodeURIComponent(msgId)}`, { method: "DELETE" });
          App.showToast(App.t("queue.jobRemovedToast", { id: msgId }), "success");
          await fetchQueue({ silent: true });
          App.refreshStatus({ silent: true });
        } catch (_) {
          btn.disabled = false;
        }
      });
    });

    const clearQueueBtn = rootEl.querySelector("#clear-queue-btn");
    if (clearQueueBtn) {
      clearQueueBtn.addEventListener("click", async () => {
        const ok = await App.confirmModal({
          title: App.t("queue.clearQueueTitle"),
          message: App.t("queue.clearQueueBody"),
          confirmText: App.t("queue.btnClearQueue"),
          danger: true,
        });
        if (!ok) return;
        clearQueueBtn.disabled = true;
        try {
          const resp = await App.apiFetch("/api/queue", { method: "DELETE" });
          App.showToast(App.t("queue.queueClearedToast", { count: resp.removed_count ?? 0 }), "success");
          await fetchQueue({ silent: true });
          App.refreshStatus({ silent: true });
        } catch (_) {
          clearQueueBtn.disabled = false;
        }
      });
    }

    // Archive controls
    const searchInput = rootEl.querySelector("#archive-search-input");
    if (searchInput) {
      searchInput.addEventListener("input", (ev) => {
        searchQuery = ev.target.value;
        currentPage = 1;
        clearTimeout(searchDebounce);
        searchDebounce = setTimeout(() => fetchArchive({ silent: true }), 260);
      });
    }

    const sortSelect = rootEl.querySelector("#archive-sort-select");
    if (sortSelect) {
      sortSelect.addEventListener("change", (ev) => {
        sortMode = ev.target.value;
        currentPage = 1;
        fetchArchive({ silent: false });
      });
    }

    const prevBtn = rootEl.querySelector("#arch-prev-btn");
    if (prevBtn) {
      prevBtn.addEventListener("click", () => {
        if (currentPage > 1) {
          currentPage -= 1;
          fetchArchive({ silent: false });
        }
      });
    }

    const nextBtn = rootEl.querySelector("#arch-next-btn");
    if (nextBtn) {
      nextBtn.addEventListener("click", () => {
        if (archiveData && currentPage < archiveData.total_pages) {
          currentPage += 1;
          fetchArchive({ silent: false });
        }
      });
    }

    rootEl.querySelectorAll("[data-delete-post]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const folder = btn.dataset.deletePost;
        const found = (archiveData && archiveData.items || []).find((it) => it.folder_name === folder);
        if (found) {
          deleteTargetPost = found;
          renderView();
        }
      });
    });

    // Post delete modal events
    const pdModal = rootEl.querySelector("#post-delete-modal");
    if (pdModal) {
      const closeModal = () => {
        if (deletingPost) return;
        deleteTargetPost = null;
        renderView();
      };
      const closeBtn = rootEl.querySelector("#pd-close-btn");
      const cancelBtn = rootEl.querySelector("#pd-cancel-btn");
      const diskBtn = rootEl.querySelector("#pd-disk-only-btn");
      const fullBtn = rootEl.querySelector("#pd-full-retract-btn");

      if (closeBtn) closeBtn.addEventListener("click", closeModal);
      if (cancelBtn) cancelBtn.addEventListener("click", closeModal);
      pdModal.addEventListener("click", (ev) => { if (ev.target === pdModal) closeModal(); });
      if (diskBtn) diskBtn.addEventListener("click", () => executePostDelete("disk_only"));
      if (fullBtn) fullBtn.addEventListener("click", () => executePostDelete("full_retract"));
    }
  }

  App.registerView("queue", {
    render(root) {
      rootEl = root;
      renderView();
      startPolling();
      fetchQueue({ silent: activeTab !== "queue" });
      if (activeTab === "archive") {
        fetchArchive({ silent: false });
      }
    },
    unmount() {
      stopPolling();
      clearTimeout(searchDebounce);
      deleteTargetPost = null;
      rootEl = null;
    },
  });
})();
