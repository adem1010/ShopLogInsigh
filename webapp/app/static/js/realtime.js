(() => {
  "use strict";
  if (typeof io === "undefined") return;

  const statusEl = document.getElementById("ws-status");
  const badge = document.getElementById("alert-badge");
  const baseTitle = document.title;
  const SEV_LABEL = { low: "faible", medium: "moyenne", high: "haute", critical: "critique" };
  let unseen = 0;

  // ---------- connection indicator (RG-21: red when lost, retry every 5 s) ----------
  function setStatus(state) {
    if (!statusEl) return;
    const icon = statusEl.querySelector(".bi");
    const label = statusEl.querySelector(".ws-label");
    const map = {
      connected: ["text-success", "Temps réel : connecté", "Connecté"],
      disconnected: ["text-danger", "Temps réel : déconnecté, nouvelle tentative toutes les 5 s", "Déconnecté"],
      connecting: ["text-secondary", "Temps réel : connexion…", "Connexion…"],
    }[state];
    icon.className = `bi bi-circle-fill ${map[0]}`;
    statusEl.title = map[1];
    label.textContent = map[2];
    statusEl.dataset.state = state;
  }
  setStatus("connecting");

  const socket = io({
    transports: ["websocket", "polling"],
    reconnection: true, reconnectionAttempts: Infinity,
    reconnectionDelay: 5000, reconnectionDelayMax: 5000, randomizationFactor: 0,
  });
  socket.on("connect", () => { setStatus("connected"); refreshCount(); });
  socket.on("disconnect", () => setStatus("disconnected"));
  socket.on("connect_error", () => setStatus("disconnected"));
  socket.io.on("reconnect_attempt", () => setStatus("connecting"));

  // ---------- bell: open-alert counter + latest alerts ----------
  const bell = document.getElementById("bell");
  const bellList = document.getElementById("bell-list");
  function ago(iso) {
    const min = Math.max(0, Math.round((Date.now() - new Date(iso)) / 60000));
    return min < 1 ? "à l'instant" : min < 60 ? `il y a ${min} min` : min < 1440 ? `il y a ${Math.floor(min / 60)} h` : `il y a ${Math.floor(min / 1440)} j`;
  }
  function renderBell(open, latest) {
    if (badge) {
      badge.firstChild.textContent = open > 99 ? "99+" : String(open);
      badge.classList.toggle("d-none", !open);
    }
    if (bell) {
      bell.querySelector(".bi").className = `bi ${open ? "bi-bell-fill" : "bi-bell"} fs-5`;
      bell.setAttribute("aria-label", `Alertes ouvertes : ${open}`);
    }
    if (!bellList) return;
    if (!latest.length) {
      const empty = document.createElement("div");
      empty.className = "list-group-item small text-body-secondary";
      empty.textContent = "Aucune alerte ouverte";
      bellList.replaceChildren(empty);
      return;
    }
    bellList.replaceChildren(...latest.map((a) => {
      const item = document.createElement("a");
      item.className = "list-group-item list-group-item-action small d-flex gap-2 align-items-start";
      item.href = `/alerts/${a.id}`;
      const sev = document.createElement("span"); sev.className = `badge sev-${a.severity}`; sev.textContent = a.severity;
      const text = document.createElement("div"); text.className = "flex-grow-1";
      const name = document.createElement("div"); name.className = "fw-medium"; name.textContent = a.rule_name;
      const meta = document.createElement("div"); meta.className = "text-body-secondary";
      meta.textContent = `${a.status === "open" ? "non acquittée" : "acquittée"} · ${ago(a.created_at)}${a.escalation_level > 1 ? ` · N${a.escalation_level}` : ""}`;
      text.append(name, meta);
      item.append(sev, text);
      return item;
    }));
  }
  async function refreshCount() {
    try {
      const res = await fetch("/alerts/summary", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const { open, latest } = await res.json();
      renderBell(open, latest || []);
    } catch (_) { /* offline */ }
  }
  function ring() {
    if (!bell) return;
    bell.classList.remove("ringing"); void bell.offsetWidth;   // restart the animation
    bell.classList.add("ringing");
  }
  bell && bell.addEventListener("show.bs.dropdown", refreshCount);

  // ---------- tab title badge ----------
  function updateTitle() { document.title = unseen ? `(${unseen}) ${baseTitle}` : baseTitle; }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { unseen = 0; updateTitle(); } });

  // ---------- sound (can be muted, remembered per browser) ----------
  const soundOn = () => localStorage.getItem("shoplog.sound") !== "off";
  const soundBtn = document.getElementById("btn-sound");
  function renderSound() { if (soundBtn) soundBtn.querySelector("span").textContent = `Son : ${soundOn() ? "activé" : "coupé"}`; }
  soundBtn && soundBtn.addEventListener("click", () => { localStorage.setItem("shoplog.sound", soundOn() ? "off" : "on"); renderSound(); });
  renderSound();
  function beep(severity) {
    if (!soundOn()) return;
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const notes = severity === "critical" ? [880, 660, 880] : [740];
      notes.forEach((f, i) => {
        const osc = ctx.createOscillator(), gain = ctx.createGain();
        osc.frequency.value = f; osc.connect(gain); gain.connect(ctx.destination);
        const t = ctx.currentTime + i * 0.22;
        gain.gain.setValueAtTime(0.15, t); gain.gain.exponentialRampToValueAtTime(0.001, t + 0.2);
        osc.start(t); osc.stop(t + 0.2);
      });
    } catch (_) { /* audio blocked until the user interacts with the page */ }
  }

  // ---------- HTML5 notifications ----------
  const notifBtn = document.getElementById("btn-notif");
  function renderNotif() {
    if (!notifBtn) return;
    if (!("Notification" in window)) { notifBtn.disabled = true; notifBtn.lastChild.textContent = " Notifications non supportées"; return; }
    notifBtn.lastChild.textContent = Notification.permission === "granted" ? " Notifications : activées"
      : Notification.permission === "denied" ? " Notifications : bloquées par le navigateur" : " Activer les notifications";
  }
  notifBtn && notifBtn.addEventListener("click", () => { if ("Notification" in window) Notification.requestPermission().then(renderNotif); });
  renderNotif();

  // ---------- toast ----------
  function toast(alert, event) {
    const box = document.getElementById("toasts");
    if (!box || !window.bootstrap) return;
    const el = document.createElement("div");
    el.className = "toast"; el.setAttribute("role", "alert"); el.setAttribute("aria-atomic", "true");
    const header = document.createElement("div"); header.className = "toast-header";
    const sev = document.createElement("span"); sev.className = `badge sev-${alert.severity} me-2`; sev.textContent = alert.severity;
    const title = document.createElement("strong"); title.className = "me-auto";
    title.textContent = event === "escalated" ? `Escalade N${alert.escalation_level}` : "Nouvelle alerte";
    const close = document.createElement("button"); close.type = "button"; close.className = "btn-close";
    close.setAttribute("data-bs-dismiss", "toast"); close.setAttribute("aria-label", "Fermer");
    header.append(sev, title, close);
    const body = document.createElement("div"); body.className = "toast-body";
    const link = document.createElement("a"); link.href = `/alerts/${alert._id}`; link.textContent = alert.rule_name;
    const cond = document.createElement("div"); cond.className = "small text-body-secondary"; cond.textContent = alert.condition || "";
    body.append(link, cond);
    el.append(header, body);
    box.appendChild(el);
    const t = new bootstrap.Toast(el, { delay: alert.severity === "critical" ? 15000 : 8000 });
    el.addEventListener("hidden.bs.toast", () => el.remove());
    t.show();
  }

  // ---------- new_alert events ----------
  socket.on("new_alert", (msg) => {
    const alert = msg.alert || {}, event = msg.event || "new";
    refreshCount();
    ring();
    toast(alert, event);
    if (document.hidden) { unseen += 1; updateTitle(); }
    if (alert.severity === "critical" || alert.severity === "high") {
      beep(alert.severity);
      if ("Notification" in window && Notification.permission === "granted") {
        const n = new Notification(`[${(SEV_LABEL[alert.severity] || alert.severity).toUpperCase()}] ${alert.rule_name}`,
                                   { body: alert.condition || "", tag: `alert-${alert._id}`, requireInteraction: alert.severity === "critical" });
        n.onclick = () => { window.focus(); window.location.href = `/alerts/${alert._id}`; };
      }
    }
    document.dispatchEvent(new CustomEvent("shoplog:new_alert", { detail: msg }));
  });

  window.shoplogSocket = socket;
})();
