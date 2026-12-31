(() => {
  "use strict";

  const App = window.AdminApp;
  if (!App) return;

  let rootEl = null;
  let usersData = null;
  let loading = false;
  let searchQuery = "";
  let selectedGuild = "";
  let sortBy = "bytes";
  let currentPage = 1;
  let searchTimer = null;

  async function fetchUsers({ silent = false } = {}) {
    if (loading) return;
    loading = true;
    try {
      const params = new URLSearchParams({
        search: searchQuery,
        guild_id: selectedGuild,
        sort: sortBy,
        page: String(currentPage),
        per_page: "50",
      });
      usersData = await App.apiFetch(`/api/users?${params.toString()}`, { silent });
      if (usersData && usersData.page) currentPage = usersData.page;
      if (rootEl) renderView();
    } catch (_) {
    } finally {
      loading = false;
    }
  }

  function renderPriorityBadge(priority) {
    const p = Number(priority ?? 1);
    const labelKey = p === 0 ? "users.priorityLow" : (p === 2 ? "users.priorityHigh" : "users.priorityDefault");
    return `<span class="badge badge-neutral" title="${App.escapeHtml(App.t("users.priorityTooltip"))}">${App.escapeHtml(App.t(labelKey))} (${p})</span>`;
  }

  function renderView() {
    if (!rootEl) return;
    const data = usersData || { items: [], total: 0, page: 1, total_pages: 1, guilds: [], totals: {} };
    const items = data.items || [];
    const guilds = data.guilds || [];
    const totals = data.totals || {};

    const rowsHtml = items.length
      ? items.map((u) => {
          const initials = (u.display_name || "U").slice(0, 2).toUpperCase();
          const avatarHtml = u.avatar_url
            ? `<img class="user-avatar" src="${App.escapeHtml(u.avatar_url)}" alt="" loading="lazy">`
            : `<span class="user-avatar user-avatar-fallback">${App.escapeHtml(initials)}</span>`;
          return `
            <tr>
              <td>
                <div class="user-cell">
                  ${avatarHtml}
                  <div>
                    <div class="cell-title">${App.escapeHtml(u.display_name)}</div>
                    <div class="cell-sub text-muted">ID: <code>${App.escapeHtml(u.author_id)}</code>${u.guild_id ? ` · Guild: <code>${App.escapeHtml(u.guild_id)}</code>` : ""}</div>
                  </div>
                </div>
              </td>
              <td>
                <div class="cell-title">${u.total_posts ?? 0}</div>
                ${u.failed_posts ? `<div class="cell-sub text-danger">${App.escapeHtml(App.t("monitoring.failedCount"))}: ${u.failed_posts}</div>` : ""}
              </td>
              <td>
                <div class="cell-title">${App.escapeHtml(App.formatBytes(u.total_bytes || 0))}</div>
                <div class="cell-sub text-muted">${App.escapeHtml(App.t("monitoring.filesCount"))}: ${u.total_files ?? 0}</div>
              </td>
              <td>
                <div class="cell-title">${App.escapeHtml(App.formatBytes(u.disk_bytes || 0))}</div>
                <div class="cell-sub text-muted">${App.escapeHtml(App.t("users.onDiskPosts", { count: u.disk_posts ?? 0 }))}</div>
              </td>
              <td>
                <div>${App.escapeHtml(App.formatTimestamp(u.last_seen_ts))}</div>
                <div class="cell-sub text-muted">${App.escapeHtml(App.t("users.firstSeen"))}: ${App.escapeHtml(App.formatTimestamp(u.first_seen_ts))}</div>
              </td>
              <td>${renderPriorityBadge(u.priority)}</td>
            </tr>
          `;
        }).join("")
      : `<tr><td colspan="6" class="empty-cell">${App.escapeHtml(App.t("users.empty"))}</td></tr>`;

    const paginationHtml = data.total_pages > 1
      ? `
        <div class="pagination-bar">
          <button type="button" class="btn btn-secondary btn-sm" id="users-prev-btn"${data.page <= 1 ? " disabled" : ""}>← ${App.escapeHtml(App.t("archive.prevPage"))}</button>
          <span class="text-muted">${App.escapeHtml(App.t("archive.pageOf", { page: data.page, total: data.total_pages }))}</span>
          <button type="button" class="btn btn-secondary btn-sm" id="users-next-btn"${data.page >= data.total_pages ? " disabled" : ""}>${App.escapeHtml(App.t("archive.nextPage"))} →</button>
        </div>
      `
      : "";

    rootEl.innerHTML = `
      <div class="view-header">
        <div>
          <h1 class="view-title">${App.escapeHtml(App.t("users.title"))}</h1>
          <p class="view-subtitle">${App.escapeHtml(App.t("users.subtitle"))}</p>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" id="users-refresh-btn">
          ${App.escapeHtml(App.t("dashboard.refresh"))}
        </button>
      </div>

      <section class="card-grid">
        <article class="card stat-card">
          <span class="stat-label">${App.escapeHtml(App.t("users.totalUsers"))}</span>
          <div class="stat-value">${totals.users_count ?? 0}</div>
        </article>
        <article class="card stat-card">
          <span class="stat-label">${App.escapeHtml(App.t("users.totalPosts"))}</span>
          <div class="stat-value">${totals.total_posts ?? 0}</div>
        </article>
        <article class="card stat-card">
          <span class="stat-label">${App.escapeHtml(App.t("users.totalTraffic"))}</span>
          <div class="stat-value">${App.escapeHtml(App.formatBytes(totals.total_bytes || 0))}</div>
          <div class="stat-sub">${App.escapeHtml(App.t("monitoring.filesCount"))}: ${totals.total_files ?? 0}</div>
        </article>
      </section>

      <section class="card archive-toolbar-card">
        <div class="archive-toolbar">
          <input
            type="search"
            id="users-search-input"
            class="form-input archive-search"
            placeholder="${App.escapeHtml(App.t("users.searchPlaceholder"))}"
            value="${App.escapeHtml(searchQuery)}"
          >
          <select id="users-guild-select" class="form-select archive-sort">
            <option value="">${App.escapeHtml(App.t("users.allGuilds"))}</option>
            ${guilds.map((g) => `<option value="${App.escapeHtml(g)}"${selectedGuild === g ? " selected" : ""}>Guild ${App.escapeHtml(g)}</option>`).join("")}
          </select>
          <select id="users-sort-select" class="form-select archive-sort">
            <option value="bytes"${sortBy === "bytes" ? " selected" : ""}>${App.escapeHtml(App.t("users.sort.bytes"))}</option>
            <option value="posts"${sortBy === "posts" ? " selected" : ""}>${App.escapeHtml(App.t("users.sort.posts"))}</option>
            <option value="recent"${sortBy === "recent" ? " selected" : ""}>${App.escapeHtml(App.t("users.sort.recent"))}</option>
          </select>
        </div>
      </section>

      <section class="card">
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>${App.escapeHtml(App.t("users.colUser"))}</th>
                <th>${App.escapeHtml(App.t("users.colPosts"))}</th>
                <th>${App.escapeHtml(App.t("users.colTotalUsage"))}</th>
                <th>${App.escapeHtml(App.t("users.colOnDisk"))}</th>
                <th>${App.escapeHtml(App.t("users.colLastActive"))}</th>
                <th>${App.escapeHtml(App.t("users.colPriority"))}</th>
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

    bindEvents();
  }

  function bindEvents() {
    if (!rootEl) return;

    const refBtn = rootEl.querySelector("#users-refresh-btn");
    if (refBtn) refBtn.addEventListener("click", () => fetchUsers({ silent: false }));

    const searchInput = rootEl.querySelector("#users-search-input");
    if (searchInput) {
      searchInput.addEventListener("input", (ev) => {
        searchQuery = ev.target.value;
        currentPage = 1;
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => fetchUsers({ silent: true }), 260);
      });
    }

    const guildSel = rootEl.querySelector("#users-guild-select");
    if (guildSel) {
      guildSel.addEventListener("change", (ev) => {
        selectedGuild = ev.target.value;
        currentPage = 1;
        fetchUsers({ silent: false });
      });
    }

    const sortSel = rootEl.querySelector("#users-sort-select");
    if (sortSel) {
      sortSel.addEventListener("change", (ev) => {
        sortBy = ev.target.value;
        currentPage = 1;
        fetchUsers({ silent: false });
      });
    }

    const prevBtn = rootEl.querySelector("#users-prev-btn");
    if (prevBtn) {
      prevBtn.addEventListener("click", () => {
        if (currentPage > 1) {
          currentPage -= 1;
          fetchUsers({ silent: false });
        }
      });
    }
    const nextBtn = rootEl.querySelector("#users-next-btn");
    if (nextBtn) {
      nextBtn.addEventListener("click", () => {
        if (usersData && currentPage < usersData.total_pages) {
          currentPage += 1;
          fetchUsers({ silent: false });
        }
      });
    }
  }

  App.registerView("users", {
    render(root) {
      rootEl = root;
      renderView();
      fetchUsers({ silent: false });
    },
    unmount() {
      clearTimeout(searchTimer);
      rootEl = null;
    },
  });
})();
