(() => {
  "use strict";
  const table = document.getElementById("results");
  const COLUMNS = ["@timestamp", "level", "service", "message"];
  const LEVEL_COLORS = { DEBUG: "light", INFO: "info", WARNING: "warning", ERROR: "danger", CRITICAL: "dark" };
  const baseParams = new URLSearchParams(window.location.search);   // active filters (RG-19)
  let firstDraw = true;
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // "_score" (relevance) has no column: no header is highlighted until the user clicks one
  const sortIdx = COLUMNS.indexOf(table.dataset.sort);
  const initialOrder = table.dataset.sort === "_score" ? [] : [[Math.max(sortIdx, 0), table.dataset.order || "desc"]];
  const dt = new DataTable(table, {
    serverSide: true, processing: true, searching: false, lengthChange: false,
    pageLength: Number(table.dataset.pageSize), order: initialOrder,
    language: { url: "https://cdn.datatables.net/plug-ins/2.1.8/i18n/fr-FR.json" },
    ajax: (data, callback) => {
      const params = new URLSearchParams(baseParams);
      params.set("draw", data.draw);
      params.set("offset", data.start);   // not "start": that is the search start date
      params.set("limit", data.length);
      if (data.order && data.order.length) {
        params.set("order[0][column]", data.order[0].column);
        params.set("order[0][dir]", data.order[0].dir);
      }
      if (firstDraw) params.set("record", "1");           // history: one entry per search, not per page
      firstDraw = false;
      fetch(`/results/data?${params}`, { headers: { Accept: "application/json" } })
        .then((r) => r.json())
        .then((json) => {
          const err = document.getElementById("results-error");
          err.classList.toggle("d-none", !json.error);
          err.textContent = json.error || "";
          document.getElementById("total").textContent = (json.total ?? 0).toLocaleString("fr-FR");
          document.getElementById("took").textContent = json.took_ms != null ? `· ${json.took_ms} ms${json.cached ? " (cache)" : ""}` : "";
          document.getElementById("window-warning").classList.toggle("d-none", !(json.total > json.recordsTotal));
          // export = exactly the same filters and sort as the table (RG-20)
          const exp = new URLSearchParams(baseParams);
          if (json.sort) { exp.set("sort", json.sort); exp.set("order", json.order); }
          document.getElementById("btn-export").href = `/results/export.csv?${exp}`;
          // relevance / date toggle follows a click on a column header (another column: neither is active)
          document.querySelectorAll("#sort-toggle [data-sort]").forEach((a) => {
            const on = a.dataset.sort === json.sort && (json.sort === "_score" || json.order === "desc");
            a.classList.toggle("btn-primary", on);
            a.classList.toggle("btn-outline-primary", !on);
            if (on) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current");
          });
          callback(json);
        })
        .catch(() => callback({ draw: data.draw, data: [], recordsTotal: 0, recordsFiltered: 0, error: "Erreur réseau" }));
    },
    columns: [
      { data: "@timestamp", className: "text-nowrap small", render: (v) => esc((v || "").replace("T", " ").replace("Z", "")) },
      { data: "level", render: (v) => `<span class="badge text-bg-${LEVEL_COLORS[v] || "secondary"}">${esc(v)}</span>` },
      { data: "service", className: "small", render: esc },
      { data: "message", render: (v) => `<span class="d-inline-block text-truncate" style="max-width: 38rem">${esc(v)}</span>` },
      { data: "_id", orderable: false, className: "text-end",
        render: (v) => `<button type="button" class="btn btn-sm btn-outline-primary btn-detail" data-id="${esc(v)}" aria-label="Voir le détail"><i class="bi bi-eye"></i></button>` },
    ],
  });

  const modal = new bootstrap.Modal(document.getElementById("detail-modal"));
  table.addEventListener("click", async (e) => {
    const btn = e.target.closest(".btn-detail");
    if (!btn) return;
    const pre = document.getElementById("detail-json");
    pre.textContent = "Chargement…";
    modal.show();
    const res = await fetch(`/api/v1/logs/${encodeURIComponent(btn.dataset.id)}`);
    const body = await res.json().catch(() => ({}));
    pre.textContent = res.ok ? JSON.stringify(body.log, null, 2) : (body.message || "Log introuvable");
  });
  document.getElementById("btn-copy").addEventListener("click", () =>
    navigator.clipboard && navigator.clipboard.writeText(document.getElementById("detail-json").textContent));
  window.shoplogResults = dt;
})();
