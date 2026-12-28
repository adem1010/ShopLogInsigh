(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const dropzone = $("dropzone"), input = $("file-input");
  const STATUS_COLORS = { received: "secondary", validated: "info", processing: "warning", done: "success", error: "danger" };
  let current = null;      // file document returned by POST /upload
  let pollTimer = null;

  // ---------- helpers ----------
  function el(tag, attrs = {}, text) {
    const node = document.createElement(tag);
    Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, v));
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function badge(status) {
    return el("span", { class: `badge text-bg-${STATUS_COLORS[status] || "secondary"}` }, status);
  }
  function showAlert(kind, title, details) {
    const box = el("div", { class: `alert alert-${kind} alert-dismissible fade show`, role: "alert" });
    box.appendChild(el("strong", {}, title));
    if (details) box.appendChild(document.createTextNode(" — " + details));
    const close = el("button", { type: "button", class: "btn-close", "data-bs-dismiss": "alert", "aria-label": "Fermer" });
    box.appendChild(close);
    $("alerts").replaceChildren(box);
  }
  function fmtSize(n) {
    if (n < 1024) return `${n} o`;
    if (n < 1048576) return `${(n / 1024).toFixed(1)} Ko`;
    return `${(n / 1048576).toFixed(1)} Mo`;
  }
  function setProgress(pct, label) {
    $("progress-wrap").classList.remove("d-none");
    $("progress-bar").style.width = `${pct}%`;
    $("progress-pct").textContent = `${Math.round(pct)} %`;
    if (label) $("progress-label").textContent = label;
  }
  async function api(method, url, body) {
    const res = await fetch(url, {
      method, headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = res.status === 204 ? {} : await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  }

  // ---------- step 1: upload with progress ----------
  function upload(file) {
    const maxMb = Number(document.body.dataset.maxUploadMb || 0);
    if (maxMb && file.size > maxMb * 1048576) {
      showAlert("danger", "Fichier trop volumineux", `maximum ${maxMb} Mo`);
      return;
    }
    $("preview-card").classList.add("d-none");
    $("alerts").replaceChildren();
    const form = new FormData();
    form.append("file", file);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/upload");
    xhr.setRequestHeader("Accept", "application/json");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) setProgress((e.loaded / e.total) * 100, "Envoi…"); };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch (_) { /* non JSON */ }
      if (xhr.status === 201) {
        setProgress(100, "Fichier validé — vérifiez l'aperçu puis confirmez");
        showPreview(data.file);
      } else {
        $("progress-wrap").classList.add("d-none");
        showAlert("danger", data.error || `Erreur ${xhr.status}`, data.details);
      }
      loadRecent();
    };
    xhr.onerror = () => { $("progress-wrap").classList.add("d-none"); showAlert("danger", "Erreur réseau", "le serveur est injoignable"); };
    setProgress(0, "Envoi…");
    xhr.send(form);
  }

  // ---------- step 2: preview ----------
  function showPreview(file) {
    current = file;
    $("pv-name").textContent = file.original_name;
    $("pv-meta").textContent = `${fmtSize(file.size_bytes)} · SHA-256 ${file.sha256.slice(0, 12)}…`;
    $("pv-stats").replaceChildren(
      el("span", { class: "badge text-bg-light me-1" }, `${file.total_rows} lignes`),
      el("span", { class: "badge text-bg-success me-1" }, `${file.expected_valid} valides`),
      el("span", { class: `badge text-bg-${file.expected_invalid ? "danger" : "light"}` }, `${file.expected_invalid} invalides (seront rejetées)`),
    );
    const dup = $("pv-dup");
    if (file.duplicate_of) {
      dup.textContent = `Ce fichier a déjà été importé (${file.duplicate_of.original_name}, ${file.duplicate_of.uploaded_at}). Confirmer le réimportera.`;
      dup.classList.remove("d-none");
      $("btn-confirm").textContent = "Réimporter quand même";
    } else {
      dup.classList.add("d-none");
      $("btn-confirm").textContent = "Confirmer l'import";
    }
    // table
    const cols = ["_row", ...new Set(file.preview.flatMap((r) => Object.keys(r)).filter((k) => !k.startsWith("_")))];
    const thead = el("thead"), tr = el("tr");
    cols.forEach((c) => tr.appendChild(el("th", {}, c === "_row" ? "#" : c)));
    thead.appendChild(tr);
    const tbody = el("tbody");
    file.preview.forEach((row) => {
      const r = el("tr", row._error ? { class: "row-invalid", title: row._error } : {});
      cols.forEach((c) => r.appendChild(el("td", {}, row[c] === undefined ? "" : String(row[c]))));
      tbody.appendChild(r);
    });
    $("pv-table").replaceChildren(thead, tbody);
    const inv = (file.invalid_samples || []).map((s) => `ligne ${s.row} : ${s.reason}`);
    $("pv-invalid").textContent = inv.length ? "Lignes rejetées : " + inv.join(" · ") : "";
    $("preview-card").classList.remove("d-none");
    $("btn-confirm").disabled = false;
  }

  // ---------- step 3: confirm + follow ingestion ----------
  async function confirmImport() {
    if (!current) return;
    $("btn-confirm").disabled = true;
    const { ok, data } = await api("POST", `/upload/${current.file_id}/confirm`, { force: Boolean(current.duplicate_of) });
    if (!ok) {
      showAlert("danger", data.error || "Confirmation impossible");
      $("btn-confirm").disabled = false;
      return;
    }
    $("preview-card").classList.add("d-none");
    setProgress(0, "Indexation par Logstash…");
    follow(current.file_id, current.total_rows);
  }

  function follow(fileId, total) {
    clearInterval(pollTimer);
    pollTimer = setInterval(async () => {
      const { ok, data } = await api("GET", `/upload/${fileId}/status`);
      if (!ok) return;
      const f = data.file;
      const seen = (f.indexed_count || 0) + (f.rejected_count || 0);
      setProgress(total ? Math.min((seen / total) * 100, 100) : 100,
        `Indexation : ${f.indexed_count} indexés, ${f.rejected_count} rejetés / ${total}`);
      if (f.status === "done" || f.status === "error") {
        clearInterval(pollTimer);
        $("progress-bar").classList.remove("progress-bar-animated");
        if (f.status === "done") {
          showAlert("success", "Import terminé", `${f.indexed_count} lignes indexées, ${f.rejected_count} rejetées`);
        } else {
          showAlert("danger", "Échec de l'import", f.error);
        }
        loadRecent();
      }
    }, 1000);
  }

  async function cancelImport() {
    if (!current) return;
    await api("DELETE", `/upload/${current.file_id}`);
    current = null;
    $("preview-card").classList.add("d-none");
    $("progress-wrap").classList.add("d-none");
    loadRecent();
  }

  // ---------- recent imports ----------
  async function loadRecent() {
    const { ok, data } = await api("GET", "/upload/recent");
    const body = $("recent-body");
    if (!ok) { body.replaceChildren(); return; }
    if (!data.files.length) {
      const tr = el("tr"); tr.appendChild(el("td", { colspan: 5, class: "text-body-secondary" }, "Aucun import."));
      body.replaceChildren(tr); return;
    }
    body.replaceChildren(...data.files.map((f) => {
      const tr = el("tr");
      const name = el("td", {}, f.original_name);
      if (f.error) name.appendChild(el("div", { class: "small text-danger" }, f.error));
      tr.append(name, el("td", { class: "small" }, (f.uploaded_at || "").replace("T", " ").slice(0, 19)));
      const st = el("td"); st.appendChild(badge(f.status)); tr.appendChild(st);
      tr.append(el("td", { class: "text-end" }, String(f.indexed_count || 0)),
                el("td", { class: "text-end" }, String(f.rejected_count || 0)));
      return tr;
    }));
    if (data.files.some((f) => f.status === "processing")) setTimeout(loadRecent, 2000);
  }

  // ---------- wiring ----------
  dropzone.addEventListener("click", () => input.click());
  dropzone.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); } });
  input.addEventListener("change", () => { if (input.files[0]) upload(input.files[0]); input.value = ""; });
  ["dragenter", "dragover"].forEach((ev) => dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.add("dragover"); }));
  ["dragleave", "drop"].forEach((ev) => dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.remove("dragover"); }));
  dropzone.addEventListener("drop", (e) => { const f = e.dataTransfer.files[0]; if (f) upload(f); });
  $("btn-confirm").addEventListener("click", confirmImport);
  $("btn-cancel").addEventListener("click", cancelImport);
  loadRecent();
})();
