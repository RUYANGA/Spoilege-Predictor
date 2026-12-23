/* Shared helpers for the Spoilage Predictor UI */
const SP = (() => {
  const PRODUCE_ICON = { tomato: "🍅", banana: "🍌", avocado: "🥑", mango: "🥭", cabbage: "🥬", other: "🧺" };
  const STATE_COLOR = { fresh: "#1f8a4c", ripe: "#b86e00", spoiling: "#c8372d", waiting: "#8a978d" };
  const SERIES_COLORS = ["#1f7a4d", "#2f6fb3", "#b86e00", "#8a4fbf", "#c8372d", "#0f8f8f", "#6b7a2f"];

  const ICONS = {
    critical: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.3 3.9L1.8 18a2 2 0 001.7 3h17a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z"/><path d="M12 9v4M12 17h.01"/></svg>',
    warning: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 8v4M12 16h.01"/></svg>',
    info: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>',
    check: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.1V12a10 10 0 11-5.9-9.1"/><path d="M22 4L12 14l-3-3"/></svg>',
  };

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (v, d = 1, unit = "") => (v === null || v === undefined ? "—" : `${Number(v).toFixed(d)}${unit}`);

  function pill(state, label) {
    return `<span class="pill ${esc(state)}">${esc(label)}</span>`;
  }

  function daysBar(days, shelf, state) {
    if (days === null || days === undefined) return '<span class="muted">—</span>';
    const pct = Math.max(4, Math.min(100, (days / shelf) * 100));
    return `<div class="days"><b class="num">${days.toFixed(1)} <span class="muted" style="font-weight:500;font-size:12px">days</span></b>
      <div class="bar"><i style="width:${pct}%;background:${STATE_COLOR[state] || STATE_COLOR.waiting}"></i></div></div>`;
  }

  function alertItem(a) {
    return `<div class="alert-item">
      <div class="alert-icon ${esc(a.level)}">${ICONS[a.level] || ICONS.info}</div>
      <div class="alert-body">
        <div class="alert-title">${esc(a.title)}</div>
        <div class="alert-msg">${esc(a.message)}</div>
      </div>
      <div class="alert-when">${esc(a.when)}</div>
    </div>`;
  }

  function emptyState(text) {
    return `<div class="empty">${ICONS.check}<div>${esc(text)}</div></div>`;
  }

  if (window.Chart) {
    Chart.defaults.font.family = "Inter, system-ui, sans-serif";
    Chart.defaults.font.size = 12;
    Chart.defaults.color = "#56645a";
    Chart.defaults.borderColor = "#edf1ec";
    Chart.defaults.plugins.legend.labels.usePointStyle = true;
    Chart.defaults.plugins.legend.labels.boxWidth = 8;
    Chart.defaults.plugins.tooltip.backgroundColor = "#0f2219";
    Chart.defaults.plugins.tooltip.padding = 10;
    Chart.defaults.plugins.tooltip.cornerRadius = 8;
    Chart.defaults.elements.point.radius = 0;
    Chart.defaults.elements.point.hoverRadius = 4;
    Chart.defaults.elements.line.tension = 0.3;
    Chart.defaults.elements.line.borderWidth = 2;
    Chart.defaults.maintainAspectRatio = false;
    Chart.defaults.interaction = { mode: "index", intersect: false };
  }

  // copy buttons
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-copy]");
    if (!btn) return;
    const target = document.querySelector(btn.dataset.copy);
    navigator.clipboard?.writeText(target.innerText).then(() => {
      const old = btn.textContent; btn.textContent = "Copied"; setTimeout(() => (btn.textContent = old), 1200);
    });
  });

  /* How often live pages and charts fetch new data. The box sends a reading every second,
     and a lid change at once, so every number on screen is at most about 1 s old. */
  const REFRESH_MS = 1000;

  /* Icons and empty states for HTML rendered on the server (also after a live update). */
  function decorate(root = document) {
    root.querySelectorAll(".alert-icon").forEach((el) => {
      const lvl = el.dataset.level || [...el.classList].find((c) => ICONS[c]);
      if (lvl && !el.innerHTML.trim()) el.innerHTML = ICONS[lvl] || ICONS.info;
    });
    root.querySelectorAll("[data-produce]").forEach((el) => (el.textContent = PRODUCE_ICON[el.dataset.produce] || "🧺"));
    root.querySelectorAll("[data-empty-state]").forEach((el) => {
      if (!el.dataset.decorated) { el.innerHTML = emptyState(el.textContent.trim()); el.dataset.decorated = "1"; }
    });
  }

  /* Live pages: every few seconds the page is fetched again and each element marked
     data-live (with an id) is swapped for its new version, so numbers, pills and tables
     follow the sensors without a reload. Paused while the tab is hidden, while a dialog is
     open, or while the user is typing in a form inside a live region. If the set of live
     regions changes (e.g. the first reading arrives), the page reloads once. */
  function live({ interval = REFRESH_MS } = {}) {
    const dot = document.getElementById("live-dot"), text = document.getElementById("live-text");
    const status = (ok) => {
      if (dot) dot.className = ok ? "dot pulse" : "dot off";
      if (text) text.textContent = ok ? `Live · updated ${new Date().toLocaleTimeString([], { hour12: false })}` : "Server unreachable";
    };
    const ids = (doc) => [...doc.querySelectorAll("[data-live][id]")].map((el) => el.id).join(",");
    const seen = new Map();   // id -> last server HTML, so unchanged regions are left alone
    let busy = false;
    async function tick() {
      if (busy || document.hidden || document.querySelector("dialog[open]")) return;
      const active = document.activeElement;
      if (active && active.closest("[data-live]") && active.matches("input, select, textarea")) return;
      busy = true;
      try {
        const res = await fetch(location.href, { cache: "no-store", headers: { "X-Requested-With": "live" } });
        if (!res.ok || res.redirected) throw new Error(res.status);
        const doc = new DOMParser().parseFromString(await res.text(), "text/html");
        if (ids(doc) !== ids(document)) { location.reload(); return; }
        document.querySelectorAll("[data-live][id]").forEach((el) => {
          const fresh = doc.getElementById(el.id);
          if (fresh && fresh.outerHTML !== seen.get(el.id)) {
            seen.set(el.id, fresh.outerHTML);
            el.replaceWith(fresh);
            decorate(fresh);
          }
        });
        status(true);
      } catch (e) {
        status(false);
      } finally {
        busy = false;
      }
    }
    status(true);
    setInterval(tick, interval);
    document.addEventListener("visibilitychange", () => !document.hidden && tick());
  }

  return { PRODUCE_ICON, STATE_COLOR, SERIES_COLORS, ICONS, esc, fmt, pill, daysBar, alertItem, emptyState, decorate, live, REFRESH_MS };
})();

/* ===================== shared UI behaviour ===================== */
(() => {
  const ready = (fn) => (document.readyState !== "loading" ? fn() : document.addEventListener("DOMContentLoaded", fn));

  ready(() => {
    /* "Back" links return to the previous page of this site; otherwise they follow their href. */
    document.querySelectorAll("[data-back]").forEach((a) => a.addEventListener("click", (e) => {
      if (document.referrer.startsWith(location.origin) && history.length > 1) { e.preventDefault(); history.back(); }
    }));

    /* Icons for toasts and alert lists rendered on the server */
    document.querySelectorAll(".toast-icon[data-level]").forEach((el) => (el.innerHTML = SP.ICONS[el.dataset.level] || SP.ICONS.info));

    /* Toasts: dismiss on click, auto-hide after a few seconds (errors stay longer) */
    document.querySelectorAll(".toast").forEach((t, i) => {
      const hide = () => { t.classList.add("leaving"); setTimeout(() => t.remove(), 250); };
      t.querySelector(".toast-close")?.addEventListener("click", hide);
      setTimeout(hide, (t.classList.contains("error") ? 9000 : 5000) + i * 400);
    });

    /* Mobile navigation drawer */
    const sidebar = document.getElementById("sidebar"), scrim = document.getElementById("nav-scrim"), opener = document.getElementById("nav-open");
    if (sidebar && opener) {
      const setOpen = (open) => {
        document.body.classList.toggle("nav-open", open); scrim.hidden = !open; opener.setAttribute("aria-expanded", open);
      };
      opener.addEventListener("click", () => setOpen(true));
      scrim.addEventListener("click", () => setOpen(false));
      document.addEventListener("keydown", (e) => e.key === "Escape" && setOpen(false));
    }

    /* Show / hide password */
    document.querySelectorAll("input[type=password]").forEach((input) => {
      const wrap = document.createElement("div"); wrap.className = "pw-wrap";
      input.parentNode.insertBefore(wrap, input); wrap.appendChild(input);
      const b = document.createElement("button"); b.type = "button"; b.className = "pw-toggle"; b.textContent = "Show";
      b.setAttribute("aria-label", "Show password");
      b.addEventListener("click", () => {
        const show = input.type === "password"; input.type = show ? "text" : "password";
        b.textContent = show ? "Hide" : "Show"; b.setAttribute("aria-label", show ? "Hide password" : "Show password");
      });
      wrap.appendChild(b);
    });

    /* Dropdown menus (<details class="menu">): only one open, close on outside click */
    document.addEventListener("click", (e) => {
      document.querySelectorAll("details.menu[open]").forEach((d) => { if (!d.contains(e.target)) d.removeAttribute("open"); });
    });
    document.querySelectorAll("details.menu").forEach((d) => d.addEventListener("toggle", () => {
      if (d.open) document.querySelectorAll("details.menu[open]").forEach((o) => o !== d && o.removeAttribute("open"));
    }));

    /* Styled confirmation dialog for any form/button with data-confirm */
    const modal = document.getElementById("confirm-modal");
    document.addEventListener("submit", (e) => {
      const form = e.target, btn = e.submitter;
      const src = (btn && btn.dataset.confirm) ? btn : (form.dataset.confirm ? form : null);
      if (src && modal && !form.dataset.confirmed) {
        e.preventDefault();
        modal.querySelector("#confirm-title").textContent = src.dataset.confirmTitle || "Are you sure?";
        modal.querySelector("#confirm-text").textContent = src.dataset.confirm;
        const ok = modal.querySelector("#confirm-ok"), danger = "danger" in src.dataset;
        ok.textContent = src.dataset.confirmOk || "Confirm";
        ok.className = "btn " + (danger ? "btn-solid-danger" : "btn-primary");
        modal.querySelector(".modal-icon").className = "modal-icon " + (danger ? "danger" : "");
        modal.querySelector(".modal-icon").innerHTML = danger ? SP.ICONS.critical : SP.ICONS.info;
        modal.returnValue = "";
        modal.showModal();
        modal.addEventListener("close", function onClose() {
          modal.removeEventListener("close", onClose);
          if (modal.returnValue === "ok") { form.dataset.confirmed = "1"; form.requestSubmit(btn || undefined); delete form.dataset.confirmed; }
        });
        return;
      }
      /* Loading state on the clicked button (not disabled, so its name/value is still sent) */
      if (!e.defaultPrevented && form.method.toLowerCase() === "post") (btn || form.querySelector("[type=submit],button:not([type])"))?.classList.add("is-loading");
    });

    /* Bulk selection in tables */
    document.querySelectorAll("[data-bulk]").forEach((scope) => {
      const all = scope.querySelector("[data-select-all]"), bar = scope.querySelector(".bulk-bar");
      const boxes = () => [...scope.querySelectorAll("[data-select-row]")];
      const update = () => {
        const n = boxes().filter((b) => b.checked).length;
        if (bar) { bar.hidden = n === 0; bar.querySelector("[data-count]").textContent = n; }
        if (all) { all.checked = n > 0 && n === boxes().length; all.indeterminate = n > 0 && n < boxes().length; }
        boxes().forEach((b) => b.closest("tr").classList.toggle("selected", b.checked));
      };
      all?.addEventListener("change", () => { boxes().forEach((b) => (b.checked = all.checked)); update(); });
      scope.addEventListener("change", (e) => e.target.matches("[data-select-row]") && update());
      update();
    });
  });
})();
