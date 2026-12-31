(() => {
  "use strict";

  const App = window.AdminApp;
  if (!App) return;

  const POLL_MS = 30000;
  const RANGES = ["1h", "6h", "24h", "7d"];
  const SUMMARY_WINDOWS = ["24h", "7d", "all"];

  let rootEl = null;
  let selectedRange = "1h";
  let selectedSummaryWin = "24h";
  let metricsData = null;
  let loading = false;
  let pollTimer = null;
  let chartCleanups = [];

  function cleanupCharts() {
    chartCleanups.forEach((fn) => {
      try { fn(); } catch (_) {}
    });
    chartCleanups = [];
  }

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
      fetchMetrics({ silent: true });
    }, POLL_MS);
  }

  async function fetchMetrics({ silent = false } = {}) {
    if (loading) return;
    loading = true;
    try {
      metricsData = await App.apiFetch(`/api/monitoring/metrics?range=${encodeURIComponent(selectedRange)}`, { silent });
      if (rootEl) renderView();
    } catch (_) {
    } finally {
      loading = false;
    }
  }

  function renderView() {
    if (!rootEl) return;
    cleanupCharts();

    const data = metricsData || {};
    const live = data.live || {};
    const summaryMap = data.summary || {};
    const winStats = summaryMap[selectedSummaryWin] || {
      total_attempts: 0,
      success_posts: 0,
      failed_posts: 0,
      total_files: 0,
      total_bytes: 0,
      gallery_dl_count: 0,
      yt_dlp_count: 0,
      avg_total_ms: 0,
    };
    const cookiesBreak = Array.isArray(data.cookie_breakdown) ? data.cookie_breakdown : [];

    const totalExtracted = (winStats.gallery_dl_count || 0) + (winStats.yt_dlp_count || 0);
    const gdlPct = totalExtracted > 0 ? Math.round((winStats.gallery_dl_count / totalExtracted) * 100) : 0;
    const ytPct = totalExtracted > 0 ? 100 - gdlPct : 0;

    const maxCookieTotal = cookiesBreak.reduce((acc, c) => Math.max(acc, c.total || 0), 1);
    const cookieBarsHtml = cookiesBreak.length
      ? cookiesBreak.map((c) => {
          const pct = Math.max(4, Math.round(((c.total || 0) / maxCookieTotal) * 100));
          return `
            <div class="bar-row">
              <div class="bar-row-head">
                <code>${App.escapeHtml(c.cookie_name)}</code>
                <span class="text-muted">${c.ok ?? 0} / ${c.total ?? 0}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill" style="width:${pct}%"></div>
              </div>
            </div>
          `;
        }).join("")
      : `<div class="text-muted" style="font-size:0.86rem;">${App.escapeHtml(App.t("monitoring.noCookieStats"))}</div>`;

    rootEl.innerHTML = `
      <div class="view-header">
        <div>
          <h1 class="view-title">${App.escapeHtml(App.t("monitoring.title"))}</h1>
          <p class="view-subtitle">${App.escapeHtml(App.t("monitoring.subtitle"))}</p>
        </div>
        <div class="action-row">
          <div class="subtab-group" role="group">
            ${RANGES.map((r) => `
              <button type="button" class="subtab-btn${selectedRange === r ? " active" : ""}" data-mon-range="${r}">
                ${App.escapeHtml(App.t(`monitoring.ranges.${r}`))}
              </button>
            `).join("")}
          </div>
          <button type="button" class="btn btn-secondary btn-sm" id="mon-refresh-btn">
            ${App.escapeHtml(App.t("dashboard.refresh"))}
          </button>
        </div>
      </div>

      <!-- Live System Snapshot -->
      <section class="card-grid">
        <article class="card stat-card">
          <span class="stat-label">${App.escapeHtml(App.t("monitoring.liveCpu"))}</span>
          <div class="stat-value">${(live.cpu_pct ?? 0).toFixed(1)}%</div>
          <div class="stat-sub">${App.escapeHtml(App.t("monitoring.botProcCpu"))}: ${(live.proc_cpu_pct ?? 0).toFixed(1)}%</div>
        </article>
        <article class="card stat-card">
          <span class="stat-label">${App.escapeHtml(App.t("monitoring.liveRam"))}</span>
          <div class="stat-value">${App.escapeHtml(App.formatBytes(live.ram_used_bytes || 0))}</div>
          <div class="stat-sub">
            / ${App.escapeHtml(App.formatBytes(live.ram_total_bytes || 0))} · VmRSS: ${App.escapeHtml(App.formatBytes(live.proc_rss_bytes || 0))}
          </div>
        </article>
        <article class="card stat-card">
          <span class="stat-label">${App.escapeHtml(App.t("monitoring.liveDisk"))}</span>
          <div class="stat-value">${App.escapeHtml(App.formatBytes(live.disk_free_bytes || 0))}</div>
          <div class="stat-sub">${App.escapeHtml(App.t("dashboard.postsSize"))}: ${App.escapeHtml(App.formatBytes(live.posts_bytes || 0))}</div>
        </article>
        <article class="card stat-card">
          <span class="stat-label">${App.escapeHtml(App.t("monitoring.liveActivity"))}</span>
          <div class="stat-value">${live.active_jobs ?? 0} / ${live.pending_jobs ?? 0}</div>
          <div class="stat-sub">
            ffmpeg: ${live.active_encodes ?? 0} · cookies: ${live.active_cookies ?? 0}
          </div>
        </article>
      </section>

      <!-- 4 Interactive Charts -->
      <section class="chart-grid">
        <article class="card chart-card">
          <div class="card-header">
            <h2 class="card-title">${App.escapeHtml(App.t("monitoring.chartCpu"))}</h2>
            <div class="chart-legend">
              <span class="legend-item"><i style="background:#3b82f6"></i>${App.escapeHtml(App.t("monitoring.legendContainer"))}</span>
              <span class="legend-item"><i style="background:#22c55e"></i>${App.escapeHtml(App.t("monitoring.legendBotProc"))}</span>
            </div>
          </div>
          <div class="chart-box" id="chart-cpu"></div>
        </article>

        <article class="card chart-card">
          <div class="card-header">
            <h2 class="card-title">${App.escapeHtml(App.t("monitoring.chartRam"))}</h2>
            <div class="chart-legend">
              <span class="legend-item"><i style="background:#a855f7"></i>${App.escapeHtml(App.t("monitoring.legendRamUsed"))}</span>
              <span class="legend-item"><i style="background:#38bdf8"></i>VmRSS</span>
            </div>
          </div>
          <div class="chart-box" id="chart-ram"></div>
        </article>

        <article class="card chart-card">
          <div class="card-header">
            <h2 class="card-title">${App.escapeHtml(App.t("monitoring.chartDisk"))}</h2>
            <div class="chart-legend">
              <span class="legend-item"><i style="background:#22c55e"></i>${App.escapeHtml(App.t("monitoring.legendDiskFree"))}</span>
              <span class="legend-item"><i style="background:#f59e0b"></i>${App.escapeHtml(App.t("monitoring.legendArchiveSize"))}</span>
            </div>
          </div>
          <div class="chart-box" id="chart-disk"></div>
        </article>

        <article class="card chart-card">
          <div class="card-header">
            <h2 class="card-title">${App.escapeHtml(App.t("monitoring.chartQueue"))}</h2>
            <div class="chart-legend">
              <span class="legend-item"><i style="background:#38bdf8"></i>${App.escapeHtml(App.t("monitoring.legendPending"))}</span>
              <span class="legend-item"><i style="background:#f59e0b"></i>ffmpeg</span>
              <span class="legend-item"><i style="background:#22c55e"></i>${App.escapeHtml(App.t("monitoring.legendActiveJobs"))}</span>
            </div>
          </div>
          <div class="chart-box" id="chart-queue"></div>
        </article>
      </section>

      <!-- Bot Processing Stats & Cookie Load Distribution -->
      <section class="card">
        <div class="card-header">
          <h2 class="card-title">${App.escapeHtml(App.t("monitoring.botStatsTitle"))}</h2>
          <div class="subtab-group" role="group">
            ${SUMMARY_WINDOWS.map((w) => `
              <button type="button" class="subtab-btn${selectedSummaryWin === w ? " active" : ""}" data-sum-win="${w}">
                ${App.escapeHtml(App.t(`monitoring.windows.${w}`))}
              </button>
            `).join("")}
          </div>
        </div>

        <div class="card-grid">
          <div class="metric-box">
            <span class="stat-label">${App.escapeHtml(App.t("monitoring.processedPosts"))}</span>
            <div class="stat-value">${winStats.success_posts ?? 0}</div>
            <div class="stat-sub text-muted">
              ${App.escapeHtml(App.t("monitoring.failedCount"))}: ${winStats.failed_posts ?? 0}
            </div>
          </div>
          <div class="metric-box">
            <span class="stat-label">${App.escapeHtml(App.t("monitoring.downloadedTraffic"))}</span>
            <div class="stat-value">${App.escapeHtml(App.formatBytes(winStats.total_bytes || 0))}</div>
            <div class="stat-sub text-muted">
              ${App.escapeHtml(App.t("monitoring.filesCount"))}: ${winStats.total_files ?? 0}
            </div>
          </div>
          <div class="metric-box">
            <span class="stat-label">${App.escapeHtml(App.t("monitoring.extractorsRatio"))}</span>
            <div class="stat-value">${gdlPct}% / ${ytPct}%</div>
            <div class="stat-sub text-muted">
              gallery-dl (${winStats.gallery_dl_count ?? 0}) vs yt-dlp (${winStats.yt_dlp_count ?? 0})
            </div>
          </div>
          <div class="metric-box">
            <span class="stat-label">${App.escapeHtml(App.t("monitoring.avgProcessTime"))}</span>
            <div class="stat-value">${winStats.avg_total_ms ? `${(winStats.avg_total_ms / 1000).toFixed(1)}s` : "—"}</div>
            <div class="stat-sub text-muted">${App.escapeHtml(App.t("monitoring.avgProcessHint"))}</div>
          </div>
        </div>
      </section>

      <section class="card">
        <div class="card-header">
          <h2 class="card-title">${App.escapeHtml(App.t("monitoring.cookieDistTitle"))}</h2>
        </div>
        <div class="bar-list">
          ${cookieBarsHtml}
        </div>
      </section>
    `;

    // Render all 4 Canvas charts
    const points = Array.isArray(data.points) ? data.points : [];
    const showDate = selectedRange === "24h" || selectedRange === "7d";
    const emptyText = App.t("monitoring.noChartPoints");

    if (window.AdminCharts) {
      chartCleanups.push(
        window.AdminCharts.renderLineChart(rootEl.querySelector("#chart-cpu"), {
          points,
          yMin: 0,
          yMax: 100,
          showDate,
          emptyText,
          formatY: (v) => `${v.toFixed(0)}%`,
          series: [
            { key: "cpu_pct", label: App.t("monitoring.legendContainer"), color: "#3b82f6", fill: "rgba(59,130,246,0.16)" },
            { key: "proc_cpu_pct", label: App.t("monitoring.legendBotProc"), color: "#22c55e" },
          ],
        })
      );

      const ramMax = Math.max(
        live.ram_total_bytes || 0,
        ...points.map((p) => Number(p.ram_total_bytes || p.ram_used_bytes || 0))
      ) || undefined;
      chartCleanups.push(
        window.AdminCharts.renderLineChart(rootEl.querySelector("#chart-ram"), {
          points,
          yMin: 0,
          yMax: ramMax,
          showDate,
          emptyText,
          formatY: (v) => App.formatBytes(v),
          series: [
            { key: "ram_used_bytes", label: App.t("monitoring.legendRamUsed"), color: "#a855f7", fill: "rgba(168,85,247,0.16)" },
            { key: "proc_rss_bytes", label: "VmRSS", color: "#38bdf8" },
          ],
        })
      );

      chartCleanups.push(
        window.AdminCharts.renderLineChart(rootEl.querySelector("#chart-disk"), {
          points,
          yMin: 0,
          showDate,
          emptyText,
          formatY: (v) => App.formatBytes(v),
          series: [
            { key: "disk_free_bytes", label: App.t("monitoring.legendDiskFree"), color: "#22c55e", fill: "rgba(34,197,94,0.14)" },
            { key: "posts_bytes", label: App.t("monitoring.legendArchiveSize"), color: "#f59e0b" },
          ],
        })
      );

      chartCleanups.push(
        window.AdminCharts.renderLineChart(rootEl.querySelector("#chart-queue"), {
          points,
          yMin: 0,
          showDate,
          emptyText,
          formatY: (v) => String(Math.round(v)),
          series: [
            { key: "pending_jobs", label: App.t("monitoring.legendPending"), color: "#38bdf8", fill: "rgba(56,189,248,0.14)" },
            { key: "active_encodes", label: "ffmpeg", color: "#f59e0b" },
            { key: "active_jobs", label: App.t("monitoring.legendActiveJobs"), color: "#22c55e" },
          ],
        })
      );
    }

    bindEvents();
  }

  function bindEvents() {
    if (!rootEl) return;

    rootEl.querySelectorAll("[data-mon-range]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.dataset.monRange;
        if (next && next !== selectedRange) {
          selectedRange = next;
          fetchMetrics({ silent: false });
        }
      });
    });

    rootEl.querySelectorAll("[data-sum-win]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.dataset.sumWin;
        if (next && next !== selectedSummaryWin) {
          selectedSummaryWin = next;
          renderView();
        }
      });
    });

    const refBtn = rootEl.querySelector("#mon-refresh-btn");
    if (refBtn) refBtn.addEventListener("click", () => fetchMetrics({ silent: false }));
  }

  App.registerView("monitoring", {
    render(root) {
      rootEl = root;
      renderView();
      startPolling();
      fetchMetrics({ silent: false });
    },
    unmount() {
      stopPolling();
      cleanupCharts();
      rootEl = null;
    },
  });
})();
