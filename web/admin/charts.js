(() => {
  "use strict";

  function formatAxisTime(ts, showDate) {
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const pad = (n) => String(n).padStart(2, "0");
    if (showDate) {
      return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }
    return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  /**
   * Renders a responsive, interactive multi-series Canvas line/area chart.
   * @param {HTMLElement} container
   * @param {Object} opts
   *   - points: Array<Object> (each has .ts)
   *   - series: Array<{ key: string, label: string, color: string, fill?: string, getter?: (p)=>number }>
   *   - yMin?: number
   *   - yMax?: number (auto-computed if omitted)
   *   - formatY: (val: number) => string
   *   - showDate?: boolean
   *   - emptyText?: string
   */
  function renderLineChart(container, opts) {
    if (!container) return () => {};

    const points = Array.isArray(opts.points) ? opts.points : [];
    const series = Array.isArray(opts.series) ? opts.series : [];
    const formatY = opts.formatY || ((v) => String(Math.round(v)));
    const showDate = Boolean(opts.showDate);

    container.innerHTML = "";
    container.classList.add("chart-container");

    if (!points.length) {
      const empty = document.createElement("div");
      empty.className = "chart-empty";
      empty.textContent = opts.emptyText || "No data yet";
      container.appendChild(empty);
      return () => {};
    }

    const canvas = document.createElement("canvas");
    canvas.className = "chart-canvas";
    container.appendChild(canvas);

    const tooltip = document.createElement("div");
    tooltip.className = "chart-tooltip";
    tooltip.hidden = true;
    container.appendChild(tooltip);

    // Pre-extract series numeric arrays
    const extracted = series.map((s) => {
      const getter = typeof s.getter === "function" ? s.getter : (p) => Number(p[s.key] || 0);
      return {
        ...s,
        values: points.map((p) => {
          const v = Number(getter(p));
          return Number.isFinite(v) ? v : 0;
        }),
      };
    });

    let minVal = opts.yMin !== undefined ? Number(opts.yMin) : 0;
    let maxVal = opts.yMax !== undefined ? Number(opts.yMax) : 0;
    if (opts.yMax === undefined) {
      let peak = 0;
      extracted.forEach((s) => {
        s.values.forEach((v) => { if (v > peak) peak = v; });
      });
      maxVal = peak > 0 ? peak * 1.15 : 1;
    }
    if (maxVal <= minVal) maxVal = minVal + 1;

    const padL = 56;
    const padR = 14;
    const padT = 12;
    const padB = 26;

    let hoverIndex = -1;

    function draw() {
      const rect = container.getBoundingClientRect();
      const width = Math.max(220, Math.floor(rect.width));
      const height = Math.max(160, Math.floor(rect.height || 210));
      const dpr = Math.min(2, window.devicePixelRatio || 1);

      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      canvas.style.width = `${width}px`;
      canvas.style.height = `${height}px`;

      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);

      const plotW = Math.max(10, width - padL - padR);
      const plotH = Math.max(10, height - padT - padB);

      const xFor = (idx) => {
        if (points.length === 1) return padL + plotW / 2;
        return padL + (idx / (points.length - 1)) * plotW;
      };
      const yFor = (val) => {
        const clamped = Math.max(minVal, Math.min(maxVal, val));
        const ratio = (clamped - minVal) / (maxVal - minVal);
        return padT + plotH - ratio * plotH;
      };

      // Horizontal grid & Y labels
      const yTicks = 4;
      ctx.font = "11px -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";

      for (let i = 0; i <= yTicks; i++) {
        const ratio = i / yTicks;
        const val = minVal + (maxVal - minVal) * (1 - ratio);
        const y = Math.round(padT + plotH * ratio) + 0.5;

        ctx.strokeStyle = "rgba(148, 162, 190, 0.14)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(padL, y);
        ctx.lineTo(width - padR, y);
        ctx.stroke();

        ctx.fillStyle = "#94a2be";
        ctx.fillText(formatY(val), padL - 8, y);
      }

      // X axis time ticks
      const xTickCount = Math.min(points.length, width < 380 ? 3 : 5);
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      ctx.fillStyle = "#94a2be";
      for (let i = 0; i < xTickCount; i++) {
        const idx = xTickCount === 1 ? 0 : Math.round((i / (xTickCount - 1)) * (points.length - 1));
        const x = xFor(idx);
        const clampedX = Math.max(padL + 18, Math.min(width - padR - 18, x));
        ctx.fillText(formatAxisTime(points[idx].ts, showDate), clampedX, padT + plotH + 8);
      }

      // Draw series (area fill + crisp line)
      extracted.forEach((s) => {
        if (s.fill && points.length > 1) {
          ctx.beginPath();
          s.values.forEach((v, idx) => {
            const x = xFor(idx);
            const y = yFor(v);
            if (idx === 0) ctx.moveTo(x, y);
            else ctx.lineTo(x, y);
          });
          ctx.lineTo(xFor(points.length - 1), padT + plotH);
          ctx.lineTo(xFor(0), padT + plotH);
          ctx.closePath();
          ctx.fillStyle = s.fill;
          ctx.fill();
        }

        ctx.beginPath();
        s.values.forEach((v, idx) => {
          const x = xFor(idx);
          const y = yFor(v);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = s.color;
        ctx.lineWidth = 2;
        ctx.lineJoin = "round";
        ctx.stroke();

        if (points.length === 1) {
          ctx.beginPath();
          ctx.arc(xFor(0), yFor(s.values[0]), 3.5, 0, Math.PI * 2);
          ctx.fillStyle = s.color;
          ctx.fill();
        }
      });

      // Hover crosshair & dots
      if (hoverIndex >= 0 && hoverIndex < points.length) {
        const hx = xFor(hoverIndex);
        ctx.strokeStyle = "rgba(230, 236, 247, 0.35)";
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(hx, padT);
        ctx.lineTo(hx, padT + plotH);
        ctx.stroke();
        ctx.setLineDash([]);

        extracted.forEach((s) => {
          const hy = yFor(s.values[hoverIndex]);
          ctx.beginPath();
          ctx.arc(hx, hy, 4, 0, Math.PI * 2);
          ctx.fillStyle = s.color;
          ctx.fill();
          ctx.strokeStyle = "#0c0f16";
          ctx.lineWidth = 1.5;
          ctx.stroke();
        });
      }
    }

    function updateTooltip(clientX) {
      const rect = container.getBoundingClientRect();
      const relX = clientX - rect.left;
      const plotW = Math.max(10, rect.width - padL - padR);
      const norm = Math.max(0, Math.min(1, (relX - padL) / plotW));
      const idx = points.length === 1 ? 0 : Math.round(norm * (points.length - 1));

      if (idx !== hoverIndex) {
        hoverIndex = idx;
        draw();
      }

      const pt = points[idx];
      const timeLabel = formatAxisTime(pt.ts, true);
      const lines = extracted.map((s) => `
        <div class="tt-row">
          <span class="tt-dot" style="background:${s.color}"></span>
          <span class="tt-label">${s.label}</span>
          <strong class="tt-val">${formatY(s.values[idx])}</strong>
        </div>
      `).join("");

      tooltip.innerHTML = `<div class="tt-time">${timeLabel}</div>${lines}`;
      tooltip.hidden = false;

      const ttW = tooltip.offsetWidth || 160;
      const leftPos = relX + 14 + ttW > rect.width ? Math.max(8, relX - ttW - 12) : Math.min(rect.width - ttW - 8, relX + 14);
      tooltip.style.left = `${leftPos}px`;
      tooltip.style.top = "10px";
    }

    function onMove(ev) {
      updateTooltip(ev.clientX);
    }

    function onLeave() {
      if (hoverIndex !== -1) {
        hoverIndex = -1;
        tooltip.hidden = true;
        draw();
      }
    }

    canvas.addEventListener("mousemove", onMove);
    canvas.addEventListener("mouseleave", onLeave);

    let ro = null;
    if (typeof ResizeObserver !== "undefined") {
      ro = new ResizeObserver(() => draw());
      ro.observe(container);
    }

    draw();

    return () => {
      canvas.removeEventListener("mousemove", onMove);
      canvas.removeEventListener("mouseleave", onLeave);
      if (ro) ro.disconnect();
    };
  }

  window.AdminCharts = { renderLineChart };
})();
