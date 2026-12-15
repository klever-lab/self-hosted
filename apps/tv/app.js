(() => {
  "use strict";

  const IS_MAC = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent);
  const ALT_LABEL = IS_MAC ? "⌥" : "Alt";
  const TABS = ["remote", "media", "alarms", "timers", "logs"];

  let state = null;
  let activeTab = "remote";
  let editingAlarmSlug = "";
  let editingPresetSlug = "";
  let dialogInvokers = new WeakMap();
  const toastHistory = [];

  const $ = (id) => document.getElementById(id);

  function fmtDuration(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    return h
      ? `${h}h ${String(m).padStart(2, "0")}m ${String(s).padStart(2, "0")}s`
      : `${m}m ${String(s).padStart(2, "0")}s`;
  }

  function fmtTime12(hhmm) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(hhmm || "").trim());
    if (!m) return hhmm || "";
    const hh = Number(m[1]);
    return `${hh % 12 || 12}:${m[2]} ${hh < 12 ? "AM" : "PM"}`;
  }

  function svgIcon(name, cls = "icon") {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", cls);
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#lucide-${name}`);
    svg.appendChild(use);
    return svg;
  }

  /* ---- Theme ---- */
  function applyTheme(theme) {
    if (theme === "light") {
      document.documentElement.setAttribute("data-theme", "light");
      $("theme-icon").querySelector("use").setAttribute("href", "#lucide-moon");
    } else {
      document.documentElement.removeAttribute("data-theme");
      $("theme-icon").querySelector("use").setAttribute("href", "#lucide-sun");
    }
    try { localStorage.setItem("tv-theme", theme); } catch {}
  }

  function toggleTheme() {
    const next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
    applyTheme(next);
  }

  try {
    const saved = localStorage.getItem("tv-theme");
    if (saved === "light") applyTheme("light");
  } catch {}

  /* ---- Dialogs (Design Guide Section 8) ---- */
  function openModal(dialog, invoker) {
    dialogInvokers.set(dialog, invoker || document.activeElement);
    dialog.showModal();
  }

  function closeModal(dialog) {
    if (dialog.open) dialog.close();
  }

  document.querySelectorAll("dialog").forEach((dlg) => {
    dlg.addEventListener("click", (e) => {
      if (e.target === dlg) closeModal(dlg);
    });
    dlg.addEventListener("close", () => {
      const invoker = dialogInvokers.get(dlg);
      if (invoker && typeof invoker.focus === "function") {
        invoker.focus({ preventScroll: true });
      }
    });
  });

  document.addEventListener("click", (e) => {
    const closeBtn = e.target.closest("[data-close-dialog]");
    if (closeBtn) {
      const target = $(closeBtn.dataset.closeDialog);
      if (target) closeModal(target);
    }
  });

  /* ---- Toasts & Archived Corner Tray (Design Guide Section 12) ---- */
  const toastContainer = $("toast-container");

  function syncToastContainerState() {
    const toasts = Array.from(toastContainer.querySelectorAll(".toast"));
    const hasAny = toasts.length > 0;
    const allArchived = hasAny && toasts.every((t) => t.classList.contains("is-archived"));
    toastContainer.classList.toggle("has-history", hasAny);
    toastContainer.classList.toggle("is-resting", allArchived);
  }

  function openToastHistory(invoker) {
    const list = $("toast-history-list");
    list.replaceChildren();
    if (!toastHistory.length) {
      const li = document.createElement("li");
      li.className = "empty-state";
      li.textContent = "No notifications recorded in this session.";
      list.appendChild(li);
    } else {
      for (const item of toastHistory) {
        const li = document.createElement("li");
        li.className = "toast-history-item";
        li.dataset.tone = item.tone;
        li.appendChild(svgIcon(item.tone === "danger" ? "octagon-x" : "check", `icon toast-history-icon ${item.tone === "danger" ? "toast-icon-danger" : "toast-icon-good"}`));
        const copy = document.createElement("div");
        copy.style.display = "grid";
        copy.style.gap = "4px";
        const msg = document.createElement("div");
        msg.style.color = "var(--ink-strong)";
        msg.textContent = item.message;
        const t = document.createElement("time");
        t.className = "toast-history-time";
        t.dateTime = item.iso;
        t.textContent = new Date(item.iso).toLocaleString();
        copy.append(msg, t);
        li.appendChild(copy);
        list.appendChild(li);
      }
    }
    openModal($("toast-history-dialog"), invoker);
  }

  function showToast(message, tone = "good") {
    const iso = new Date().toISOString();
    toastHistory.unshift({ message, tone, iso });
    if (toastHistory.length > 50) toastHistory.length = 50;

    const toast = document.createElement("div");
    toast.className = "toast";
    toast.dataset.tone = tone;
    toast.setAttribute("role", tone === "danger" ? "alert" : "status");

    const mainBtn = document.createElement("button");
    mainBtn.type = "button";
    mainBtn.className = "toast-main";
    mainBtn.appendChild(svgIcon(tone === "danger" ? "octagon-x" : "check", `icon ${tone === "danger" ? "toast-icon-danger" : "toast-icon-good"}`));
    const span = document.createElement("span");
    span.textContent = message;
    mainBtn.appendChild(span);
    mainBtn.addEventListener("click", () => openToastHistory(mainBtn));
    toast.appendChild(mainBtn);
    toastContainer.prepend(toast);

    while (toastContainer.children.length > 6) {
      toastContainer.lastElementChild.remove();
    }
    syncToastContainerState();

    if (tone !== "danger") {
      let remaining = 5000;
      let start = performance.now();
      let timerId = null;

      const archive = () => {
        toast.classList.add("is-archived");
        syncToastContainerState();
      };
      const startTimer = () => {
        start = performance.now();
        timerId = setTimeout(archive, remaining);
      };
      const pauseTimer = () => {
        if (!timerId) return;
        clearTimeout(timerId);
        timerId = null;
        remaining = Math.max(0, remaining - (performance.now() - start));
      };

      toast.addEventListener("mouseenter", pauseTimer);
      toast.addEventListener("focusin", pauseTimer);
      toast.addEventListener("mouseleave", () => { if (!toast.classList.contains("is-archived") && !toast.contains(document.activeElement)) startTimer(); });
      toast.addEventListener("focusout", () => { if (!toast.classList.contains("is-archived") && !toast.contains(document.activeElement)) startTimer(); });
      startTimer();
    }
  }

  /* ---- Loading Button Helper (Design Guide Section 1) ---- */
  async function withButtonLoading(btn, busyLabel, fn) {
    if (!btn) return fn();
    const origWidth = btn.getBoundingClientRect().width;
    const origNodes = Array.from(btn.childNodes);
    btn.style.minWidth = `${Math.ceil(origWidth)}px`;
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    btn.replaceChildren(svgIcon("loader-circle", "icon spinner"), document.createTextNode(busyLabel));
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      btn.replaceChildren(...origNodes);
      btn.style.minWidth = "";
    }
  }

  /* ---- API Helper ---- */
  async function api(path, body = null, method = null, { silent = false } = {}) {
    const m = method || (body !== null ? "POST" : "GET");
    const opts = { method: m, headers: { Accept: "application/json" } };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    try {
      const r = await fetch(path, opts);
      const data = await r.json();
      if (!r.ok || data.ok === false) throw new Error(data.error || `HTTP ${r.status}`);
      if (data.message && !silent) showToast(data.message, "good");
      if (m !== "GET") setTimeout(() => refresh(false), 300);
      return data;
    } catch (err) {
      showToast(err.message, "danger");
      throw err;
    }
  }

  /* ---- Inline Validation Helper (Design Guide Section 3) ---- */
  function setFieldError(inputId, errId, message) {
    const inp = $(inputId);
    const err = $(errId);
    if (!inp || !err) return;
    if (message) {
      inp.classList.add("is-invalid");
      inp.setAttribute("aria-invalid", "true");
      inp.setAttribute("aria-describedby", errId);
      err.textContent = message;
      err.hidden = false;
    } else {
      inp.classList.remove("is-invalid");
      inp.removeAttribute("aria-invalid");
      inp.removeAttribute("aria-describedby");
      err.textContent = "";
      err.hidden = true;
    }
  }

  [["tv-text", "tv-text-err"],
   ["pr-name", "pr-name-err"], ["pr-target", "pr-target-err"],
   ["al-name", "al-name-err"], ["al-time", "al-time-err"],
   ["tm-name", "tm-name-err"], ["tm-dur", "tm-dur-err"],
   ["sp-client-id", "sp-client-id-err"]
  ].forEach(([i, e]) => {
    $(i)?.addEventListener("input", () => setFieldError(i, e, ""));
  });

  /* ---- Custom Comboboxes (Design Guide Section 2) ---- */
  const comboboxSetters = new Map();

  function setComboboxValue(key, val) {
    comboboxSetters.get(key)?.(val);
  }
  function initCombobox(container) {
    const key = container.dataset.combobox;
    const input = container.querySelector(".custom-dropdown-input");
    const menu = container.querySelector(".dropdown-menu");
    const hidden = $(key);
    let committedValue = hidden.value;
    let committedLabel = input.value;
    let activeIdx = -1;

    const getOptions = () => Array.from(menu.querySelectorAll(".dropdown-item"));
    const getEmptyRow = () => menu.querySelector(".dropdown-empty");
    const visibleOptions = () => getOptions().filter((o) => !o.hidden);
    const optLabel = (opt) => (opt.dataset.label || opt.textContent).trim();
    const optSearch = (opt) => (opt.dataset.search || opt.textContent).trim().toLowerCase();

    function setOpen(open) {
      menu.classList.toggle("open", open);
      input.setAttribute("aria-expanded", String(open));
      if (!open) input.removeAttribute("aria-activedescendant");
    }

    function highlight(idx) {
      const options = getOptions();
      const vis = visibleOptions();
      options.forEach((o) => o.classList.remove("active"));
      if (!vis.length) {
        activeIdx = -1;
        input.removeAttribute("aria-activedescendant");
        return;
      }
      activeIdx = ((idx % vis.length) + vis.length) % vis.length;
      const opt = vis[activeIdx];
      opt.classList.add("active");
      input.setAttribute("aria-activedescendant", opt.id);
      opt.scrollIntoView({ block: "nearest" });
    }

    function commit(opt) {
      const options = getOptions();
      const changed = hidden.value !== opt.dataset.value;
      committedValue = opt.dataset.value;
      committedLabel = optLabel(opt);
      hidden.value = committedValue;
      input.value = committedLabel;
      options.forEach((o) => {
        const sel = o === opt;
        o.classList.toggle("selected", sel);
        o.setAttribute("aria-selected", String(sel));
        o.hidden = false;
      });
      const emptyRow = getEmptyRow();
      if (emptyRow) emptyRow.hidden = true;
      setOpen(false);
      if (changed) hidden.dispatchEvent(new Event("change", { bubbles: true }));
    }

    comboboxSetters.set(key, (val) => {
      const opt = getOptions().find((o) => o.dataset.value === val);
      if (opt) commit(opt);
    });

    container._syncComboOptions = (val, fallbackLabel = "") => {
      const options = getOptions();
      const opt = options.find((o) => o.dataset.value === val);
      if (opt) {
        committedValue = opt.dataset.value;
        committedLabel = optLabel(opt);
        hidden.value = committedValue;
        input.value = committedLabel;
        options.forEach((o) => {
          const sel = o === opt;
          o.classList.toggle("selected", sel);
          o.setAttribute("aria-selected", String(sel));
        });
      } else {
        committedValue = val || "";
        committedLabel = fallbackLabel;
        hidden.value = committedValue;
        input.value = committedLabel;
      }
    };

    function restore() {
      input.value = committedLabel;
      getOptions().forEach((o) => { o.hidden = false; });
      const emptyRow = getEmptyRow();
      if (emptyRow) emptyRow.hidden = true;
      setOpen(false);
    }

    function filter() {
      const q = input.value.trim().toLowerCase();
      let count = 0;
      getOptions().forEach((o) => {
        const match = !q || optSearch(o).includes(q);
        o.hidden = !match;
        if (match) count += 1;
      });
      const emptyRow = getEmptyRow();
      if (emptyRow) emptyRow.hidden = count > 0;
      $("sr-status").textContent = count ? `${count} options available` : "No matching options";
      setOpen(true);
      highlight(0);
    }

    input.addEventListener("focus", () => {
      const options = getOptions();
      options.forEach((o) => { o.hidden = false; });
      const emptyRow = getEmptyRow();
      if (emptyRow) emptyRow.hidden = true;
      setOpen(true);
      const selIdx = options.findIndex((o) => o.dataset.value === committedValue);
      highlight(selIdx >= 0 ? selIdx : 0);
    });
    input.addEventListener("click", () => {
      if (!menu.classList.contains("open")) {
        getOptions().forEach((o) => { o.hidden = false; });
        const emptyRow = getEmptyRow();
        if (emptyRow) emptyRow.hidden = true;
        setOpen(true);
      }
    });
    input.addEventListener("input", filter);
    input.addEventListener("keydown", (e) => {
      const vis = visibleOptions();
      if (e.key === "ArrowDown") { e.preventDefault(); if (!menu.classList.contains("open")) setOpen(true); highlight(activeIdx + 1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); if (!menu.classList.contains("open")) setOpen(true); highlight(activeIdx - 1); }
      else if (e.key === "Enter" && menu.classList.contains("open")) {
        e.preventDefault();
        if (vis[activeIdx]) commit(vis[activeIdx]);
      } else if (e.key === "Escape") {
        e.preventDefault();
        restore();
      } else if (e.key === "Tab") {
        restore();
      }
    });
    menu.addEventListener("mousedown", (e) => {
      const item = e.target.closest(".dropdown-item");
      if (item) { e.preventDefault(); commit(item); }
    });
    const onDocMouseDown = (e) => {
      if (!container.isConnected) {
        document.removeEventListener("mousedown", onDocMouseDown);
        return;
      }
      if (!container.contains(e.target) && menu.classList.contains("open")) restore();
    };
    document.addEventListener("mousedown", onDocMouseDown);
  }

  document.querySelectorAll("[data-combobox]").forEach(initCombobox);

  function setCustomDaysError(msg) {
    const err = $("al-days-custom-err");
    err.textContent = msg || "";
    err.hidden = !msg;
  }

  $("al-days").addEventListener("change", () => {
    $("al-days-custom-wrap").hidden = $("al-days").value !== "custom";
    setCustomDaysError("");
  });

  $("al-days-custom").addEventListener("change", () => {
    setCustomDaysError("");
  });

  /* ---- Media Previews (Spotify & YouTube oEmbed) ---- */
  const previewCache = new Map();

  function formatSourceKind(action, kind = "") {
    if (action === "spotify") return kind ? `Spotify ${kind}` : "Spotify";
    if (action === "youtube") return kind ? `YouTube ${kind}` : "YouTube";
    if (action === "show") return kind === "movie" ? "Movie" : kind === "live" ? "Live TV" : kind === "episode" ? "Episode" : "TV Show";
    if (action === "app") return "TV App";
    if (action === "on") return "Power On";
    if (action === "off") return "Power Off";
    return action || "";
  }

  function createMediaThumb(url, compact = false) {
    const img = document.createElement("img");
    img.className = compact ? "media-thumb-sm" : "media-thumb";
    img.src = url;
    img.alt = "";
    img.loading = "lazy";
    img.decoding = "async";
    img.referrerPolicy = "no-referrer";
    img.addEventListener("error", () => { img.hidden = true; });
    return img;
  }

  function renderLivePreview(container, preview) {
    container.replaceChildren();
    if (!preview || (!preview.title && !preview.thumbnail)) {
      container.hidden = true;
      return;
    }
    if (preview.thumbnail) container.appendChild(createMediaThumb(preview.thumbnail, false));
    const info = document.createElement("div");
    info.className = "media-info";
    const title = document.createElement("div");
    title.className = "media-title";
    title.textContent = preview.title || "Resolved media";
    const sub = document.createElement("div");
    sub.className = "media-sub";
    sub.textContent = [formatSourceKind(preview.provider || preview.action, preview.kind), preview.author].filter(Boolean).join(" · ");
    info.append(title, sub);
    container.appendChild(info);
    container.hidden = false;
  }

  function buildMediaChip(item, { compact = true, extraSub = "" } = {}) {
    const wrap = document.createElement("div");
    wrap.className = "media-preview-compact";
    if (item.thumbnail) wrap.appendChild(createMediaThumb(item.thumbnail, compact));
    const info = document.createElement("div");
    info.className = "media-info";

    const titleRow = document.createElement("div");
    titleRow.className = "media-title-row";
    const title = document.createElement("span");
    title.className = "media-title";
    if (item.title) {
      title.textContent = item.title;
    } else if (item.action === "on" || item.action === "off") {
      title.textContent = formatSourceKind(item.action);
    } else {
      title.textContent = item.target || formatSourceKind(item.action);
    }
    titleRow.appendChild(title);
    if (item.shuffle) {
      const shBadge = document.createElement("span");
      shBadge.className = "badge badge-nominal";
      shBadge.textContent = "Shuffle";
      titleRow.appendChild(shBadge);
    }

    const sub = document.createElement("div");
    sub.className = "media-sub";
    const parts = [formatSourceKind(item.action, item.kind)];
    if (item.author) parts.push(item.author);
    else if (!item.title && item.target && item.action !== "on" && item.action !== "off") parts.push(item.target);
    if (extraSub) parts.push(extraSub);
    sub.textContent = parts.filter(Boolean).join(" · ");
    if (item.target) sub.title = item.target;

    info.append(titleRow, sub);
    wrap.appendChild(info);
    return wrap;
  }

  function bindLivePreview(getAction, inputEl, previewEl, getHintName = null) {
    let timer = null;
    let seq = 0;

    async function fetchPreview() {
      const action = getAction();
      const target = inputEl.value.trim();
      const minLen = action === "app" ? 2 : action === "show" ? 5 : 11;
      if (!["spotify", "youtube", "show", "app"].includes(action) || target.length < minLen) {
        renderLivePreview(previewEl, null);
        return;
      }
      const hintName = getHintName ? getHintName().trim() : "";
      const key = `${action}|${target}|${action === "show" ? hintName : ""}`;
      if (previewCache.has(key)) {
        renderLivePreview(previewEl, previewCache.get(key));
        return;
      }
      const mySeq = ++seq;
      try {
        let qs = `action=${encodeURIComponent(action)}&target=${encodeURIComponent(target)}`;
        if (hintName && action === "show") qs += `&name=${encodeURIComponent(hintName)}`;
        const r = await fetch(`/api/preview?${qs}`, {
          headers: { Accept: "application/json" },
        });
        if (mySeq !== seq) return;
        if (!r.ok) {
          previewCache.set(key, null);
          renderLivePreview(previewEl, null);
          return;
        }
        const data = await r.json();
        const preview = data.ok ? data.preview : null;
        previewCache.set(key, preview);
        renderLivePreview(previewEl, preview);
      } catch {
        if (mySeq === seq) renderLivePreview(previewEl, null);
      }
    }

    function schedule(immediate = false) {
      if (timer) clearTimeout(timer);
      if (immediate) fetchPreview();
      else timer = setTimeout(fetchPreview, 350);
    }

    inputEl.addEventListener("input", () => schedule(false));
    inputEl.addEventListener("change", () => schedule(true));
    return (immediate = true) => schedule(immediate);
  }

  const SHOW_SHORT_RE = /^(?:jellyfin|prime|disney|appletv|apple|crave|paramount|tubi|netflix|roku|rokuchannel):(?:(?:series|movie|episode|live):)?[A-Za-z0-9._-]{2,128}$/i;
  let editingPresetAction = "";
  let autoPinnedShow = false;

  function detectMediaAction(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    if (/^spotify:/i.test(s)) return "spotify";
    if (/^(?:PL|OL|RD|UU)[A-Za-z0-9_-]{8,62}$/.test(s)) return "youtube";
    if (SHOW_SHORT_RE.test(s)) return "show";
    if (/^https?:\/\//i.test(s)) {
      try {
        const u = new URL(s);
        const h = (u.hostname || "").toLowerCase();
        const p = (u.pathname || "").toLowerCase();
        const hash = (u.hash || "").toLowerCase();
        if (h === "spotify.com" || h.endsWith(".spotify.com")) return "spotify";
        if (h === "youtu.be" || h === "www.youtu.be" || h === "youtube.com" || h.endsWith(".youtube.com")) return "youtube";
        if (
          h === "therokuchannel.roku.com" ||
          h.endsWith(".therokuchannel.roku.com") ||
          ((h === "app.roku.com" || h === "www.roku.com" || h === "roku.com") && /\/(?:details|watch|live(?:-tv)?)\//i.test(p)) ||
          h.includes("primevideo.com") ||
          h.startsWith("amazon.") ||
          h.includes(".amazon.") ||
          h.includes("disneyplus.com") ||
          h.includes("tv.apple.com") ||
          h.includes("crave.ca") ||
          h.includes("paramountplus.com") ||
          h.includes("tubitv.com") ||
          h.includes("netflix.com") ||
          h.includes("jellyfin") ||
          ((p.includes("details") || hash.includes("details")) && (u.searchParams.has("id") || hash.includes("id=")))
        ) {
          return "show";
        }
      } catch {}
    }
    return "app";
  }

  function currentMediaAction() {
    const detected = detectMediaAction($("pr-target").value);
    return detected || editingPresetAction || "";
  }

  const triggerPresetPreview = bindLivePreview(
    () => currentMediaAction(),
    $("pr-target"),
    $("pr-preview"),
    () => $("pr-name").value
  );

  function isSpotifyPlaylistTarget(raw) {
    const s = String(raw || "").trim();
    return (
      /^spotify:playlist:[A-Za-z0-9]{10,40}$/i.test(s) ||
      /open\.spotify\.com\/(?:intl-[^/]+\/)?(?:user\/[^/]+\/)?playlist\/[A-Za-z0-9]{10,40}/i.test(s) ||
      /^[A-Za-z0-9]{22}$/.test(s)
    );
  }

  function syncMediaComposer() {
    const act = currentMediaAction();
    const badge = $("pr-detected-badge");
    const labels = { spotify: "Spotify", youtube: "YouTube", show: "TV Show / Movie", app: "TV App" };
    badge.hidden = !act;
    badge.textContent = labels[act] || "";
    $("pr-shuffle-wrap").hidden = act !== "spotify" && act !== "youtube";
    const spLinked = Boolean(state && state.spotify && state.spotify.connected);
    const showSpotifyShuffleNote =
      act === "spotify" &&
      isSpotifyPlaylistTarget($("pr-target").value) &&
      $("pr-shuffle").checked &&
      !spLinked;
    const noteEl = $("pr-spotify-shuffle-note");
    if (noteEl) noteEl.hidden = !showSpotifyShuffleNote;
    if (!editingPresetSlug) {
      if (act === "show" && !autoPinnedShow) {
        $("pr-favorite").checked = true;
        autoPinnedShow = true;
      } else if (!act) {
        autoPinnedShow = false;
      }
    }
    setFieldError("pr-target", "pr-target-err", "");
  }

  $("pr-target").addEventListener("input", syncMediaComposer);
  $("pr-target").addEventListener("change", syncMediaComposer);
  $("pr-shuffle").addEventListener("change", syncMediaComposer);
  $("pr-name").addEventListener("input", () => {
    if (currentMediaAction() === "show") triggerPresetPreview(false);
  });
  syncMediaComposer();

  const triggerTimerPreview = bindLivePreview(() => $("tm-action").value, $("tm-target"), $("tm-preview"));
  function syncTimerControls() {
    const act = $("tm-action").value;
    $("tm-shuffle-wrap").hidden = !["spotify", "youtube"].includes(act);
    triggerTimerPreview(true);
  }
  $("tm-action").addEventListener("change", syncTimerControls);
  syncTimerControls();

  /* ---- Preset-Linked Multi-Source Alarm Builder ---- */
  const MAX_ALARM_SOURCES = 12;
  let sourceRowSeq = 0;
  let lastAlarmPresetSig = "";

  function getSavedPresets() {
    return state && Array.isArray(state.presets) ? state.presets : [];
  }

  function formatPresetOptionLabel(p) {
    return `${p.name} · ${formatSourceKind(p.action, p.kind)}`;
  }

  function findPresetForSource(src, presets) {
    if (!src || !presets.length) return null;
    if (src.preset_slug) {
      const bySlug = presets.find((p) => p.slug === src.preset_slug);
      if (bySlug) return bySlug;
    }
    if (src.action) {
      return presets.find((p) => p.action === src.action && (p.target || "") === (src.target || "")) || null;
    }
    return null;
  }

  function buildPresetOptionContent(li, name, cat, thumbUrl, author = "") {
    li.dataset.label = name;
    li.dataset.search = `${name} ${cat} ${author}`.trim().toLowerCase();
    const emptyThumb = () => {
      const span = document.createElement("span");
      span.className = "preset-opt-thumb preset-opt-thumb-empty";
      span.setAttribute("aria-hidden", "true");
      return span;
    };
    if (thumbUrl) {
      const img = document.createElement("img");
      img.className = "preset-opt-thumb";
      img.src = thumbUrl;
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => img.replaceWith(emptyThumb()));
      li.appendChild(img);
    } else {
      li.appendChild(emptyThumb());
    }
    const nameEl = document.createElement("span");
    nameEl.className = "preset-opt-name";
    nameEl.textContent = name;
    const catEl = document.createElement("span");
    catEl.className = "preset-opt-cat";
    catEl.textContent = cat;
    li.append(nameEl, catEl);
  }

  function populatePresetMenu(menu, comboKey, presets, selectedVal, legacySrc) {
    menu.replaceChildren();
    let chosenLabel = "";
    presets.forEach((p) => {
      const li = document.createElement("li");
      const sel = p.slug === selectedVal;
      li.className = sel ? "dropdown-item dropdown-item-preset selected" : "dropdown-item dropdown-item-preset";
      li.id = `${comboKey}-opt-${p.slug}`;
      li.setAttribute("role", "option");
      li.dataset.value = p.slug;
      li.setAttribute("aria-selected", String(sel));
      const cat = formatSourceKind(p.action, p.kind);
      buildPresetOptionContent(li, p.name, cat, p.thumbnail || "", p.author || "");
      if (sel) chosenLabel = li.dataset.label;
      menu.appendChild(li);
    });
    if (legacySrc) {
      const li = document.createElement("li");
      const sel = selectedVal === "__legacy__";
      li.className = sel ? "dropdown-item dropdown-item-preset selected" : "dropdown-item dropdown-item-preset";
      li.id = `${comboKey}-opt-legacy`;
      li.setAttribute("role", "option");
      li.dataset.value = "__legacy__";
      li.setAttribute("aria-selected", String(sel));
      const baseName = legacySrc.preset_name || legacySrc.title || legacySrc.target || formatSourceKind(legacySrc.action, legacySrc.kind);
      buildPresetOptionContent(li, baseName, "Saved source", legacySrc.thumbnail || "", legacySrc.author || "");
      if (sel) chosenLabel = li.dataset.label;
      menu.appendChild(li);
    }
    const ddEmpty = document.createElement("li");
    ddEmpty.className = "dropdown-empty";
    ddEmpty.hidden = true;
    ddEmpty.textContent = "No matching presets";
    menu.appendChild(ddEmpty);
    return chosenLabel;
  }

  function setSourcesError(msg) {
    const err = $("al-sources-err");
    err.textContent = msg || "";
    err.hidden = !msg;
  }

  function showAlarmNoPresetsState() {
    const container = $("al-sources");
    container.replaceChildren();
    const wrap = document.createElement("div");
    wrap.className = "empty-state alarm-empty-presets";
    const msg = document.createElement("span");
    msg.textContent = "Save media in Media & Presets first, then add it to an alarm here. ";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-secondary";
    btn.textContent = "Open Media & Presets";
    btn.addEventListener("click", () => selectTab("media", true));
    wrap.append(msg, btn);
    container.appendChild(wrap);
    $("al-source-mode-wrap").hidden = true;
    $("btn-add-source").disabled = true;
  }

  function syncAlarmSourceChrome() {
    const cards = Array.from($("al-sources").querySelectorAll(".source-card"));
    const multi = cards.length > 1;
    const hasPresets = getSavedPresets().length > 0;
    $("al-source-mode-wrap").hidden = !multi;
    $("btn-add-source").disabled = !hasPresets || cards.length >= MAX_ALARM_SOURCES;
    cards.forEach((card, idx) => {
      card.querySelector(".source-index").textContent = `Preset ${String(idx + 1).padStart(2, "0")}`;
      card.querySelector(".source-remove-btn").hidden = !multi;
    });
  }

  function addAlarmSourceRow(initial = null, focusNew = false) {
    const container = $("al-sources");
    if (container.querySelectorAll(".source-card").length >= MAX_ALARM_SOURCES) return;
    const emptyEl = container.querySelector(".alarm-empty-presets");
    if (emptyEl) emptyEl.remove();

    const presets = getSavedPresets();
    const hasInitialSpec = Boolean(initial && (initial.preset_slug || initial.action));
    const matchedPreset = hasInitialSpec ? findPresetForSource(initial, presets) : null;
    let legacySrc = null;
    let initVal = "";

    if (matchedPreset) {
      initVal = matchedPreset.slug;
    } else if (hasInitialSpec) {
      initVal = "__legacy__";
      legacySrc = {
        action: initial.action,
        target: initial.target || "",
        shuffle: Boolean(initial.shuffle),
        preset_name: initial.preset_name || "",
        title: initial.title || "",
        author: initial.author || "",
        thumbnail: initial.thumbnail || "",
        kind: initial.kind || "",
      };
    } else if (presets.length) {
      const used = new Set(Array.from(container.querySelectorAll(".source-preset-val")).map((el) => el.value));
      const picked = presets.find((p) => !used.has(p.slug)) || presets[0];
      initVal = picked.slug;
    } else {
      showAlarmNoPresetsState();
      return;
    }

    const seq = ++sourceRowSeq;
    const comboKey = `al-src-${seq}-preset`;

    const card = document.createElement("div");
    card.className = "source-card";
    card._legacySource = legacySrc;
    card._comboKey = comboKey;

    const header = document.createElement("div");
    header.className = "source-card-header";
    const idxLabel = document.createElement("span");
    idxLabel.className = "source-index";
    const rmBtn = document.createElement("button");
    rmBtn.type = "button";
    rmBtn.className = "btn btn-danger source-remove-btn";
    rmBtn.textContent = "Remove";
    header.append(idxLabel, rmBtn);

    const presetGroup = document.createElement("div");
    presetGroup.className = "form-group";
    const presetLbl = document.createElement("label");
    presetLbl.className = "form-label";
    presetLbl.htmlFor = `${comboKey}-input`;
    presetLbl.textContent = "Saved preset";
    const dd = document.createElement("div");
    dd.className = "dropdown-container";
    dd.dataset.combobox = comboKey;
    dd.dataset.initial = initVal;
    const ddField = document.createElement("div");
    ddField.className = "dropdown-field";
    const ddInput = document.createElement("input");
    ddInput.id = `${comboKey}-input`;
    ddInput.className = "custom-dropdown-input";
    ddInput.type = "text";
    ddInput.placeholder = "Select a saved preset…";
    ddInput.setAttribute("role", "combobox");
    ddInput.setAttribute("aria-autocomplete", "list");
    ddInput.setAttribute("aria-haspopup", "listbox");
    ddInput.setAttribute("aria-expanded", "false");
    ddInput.setAttribute("aria-controls", `${comboKey}-list`);
    ddField.append(ddInput, svgIcon("chevron-down", "icon chevron"));

    const ddMenu = document.createElement("ul");
    ddMenu.id = `${comboKey}-list`;
    ddMenu.className = "dropdown-menu";
    ddMenu.setAttribute("role", "listbox");
    ddMenu.setAttribute("aria-label", "Saved preset");
    ddInput.value = populatePresetMenu(ddMenu, comboKey, presets, initVal, legacySrc);

    const ddHidden = document.createElement("input");
    ddHidden.type = "hidden";
    ddHidden.id = comboKey;
    ddHidden.className = "source-preset-val";
    ddHidden.value = initVal;
    dd.append(ddField, ddMenu, ddHidden);
    presetGroup.append(presetLbl, dd);

    const previewEl = document.createElement("div");
    previewEl.className = "media-preview";
    previewEl.hidden = true;

    const shRow = document.createElement("label");
    shRow.className = "control-row";
    const shCb = document.createElement("input");
    shCb.id = `al-src-${seq}-shuffle`;
    shCb.type = "checkbox";
    shCb.className = "switch-input source-shuffle-val";
    shCb.setAttribute("role", "switch");
    const initSource = matchedPreset || legacySrc;
    shCb.checked = hasInitialSpec ? Boolean(initial.shuffle) : Boolean(initSource && initSource.shuffle);
    const shTrack = document.createElement("span");
    shTrack.className = "switch-track";
    const shThumb = document.createElement("span");
    shThumb.className = "switch-thumb";
    shTrack.appendChild(shThumb);
    const shLbl = document.createElement("span");
    shLbl.textContent = "Shuffle playlist";
    shRow.append(shCb, shTrack, shLbl);

    card.append(header, presetGroup, previewEl, shRow);
    container.appendChild(card);
    initCombobox(dd);

    function selectedItemData() {
      const val = ddHidden.value;
      if (val === "__legacy__" && card._legacySource) return card._legacySource;
      return getSavedPresets().find((p) => p.slug === val) || null;
    }

    function syncCardFromSelection(resetShuffle = false) {
      const item = selectedItemData();
      const act = item ? item.action : "";
      shRow.hidden = act !== "spotify" && act !== "youtube";
      if (resetShuffle && item) shCb.checked = Boolean(item.shuffle);
      if (item && (item.title || item.thumbnail)) {
        renderLivePreview(previewEl, {
          title: item.title || item.name,
          author: item.author || item.target || "",
          thumbnail: item.thumbnail || "",
          provider: item.action,
          kind: item.kind || "",
        });
      } else if (item && item.target) {
        renderLivePreview(previewEl, {
          title: item.name || item.target,
          author: item.target,
          thumbnail: "",
          provider: item.action,
          kind: item.kind || "",
        });
      } else {
        renderLivePreview(previewEl, null);
      }
      ddInput.classList.remove("is-invalid");
      setSourcesError("");
    }

    card._refreshPresets = (latestPresets) => {
      let cur = ddHidden.value;
      if (cur !== "__legacy__" && !latestPresets.some((p) => p.slug === cur)) {
        cur = latestPresets[0] ? latestPresets[0].slug : "";
      }
      const lbl = populatePresetMenu(ddMenu, comboKey, latestPresets, cur, card._legacySource);
      dd._syncComboOptions?.(cur, lbl);
      syncCardFromSelection(false);
    };

    ddHidden.addEventListener("change", () => syncCardFromSelection(true));
    rmBtn.addEventListener("click", () => {
      card.remove();
      setSourcesError("");
      syncAlarmSourceChrome();
    });

    syncCardFromSelection(false);
    syncAlarmSourceChrome();
    if (focusNew) ddInput.focus();
  }

  function syncAlarmPresetOptions(presets) {
    const sig = presets.map((p) => [p.slug, p.name, p.action, p.kind || "", p.thumbnail || "", p.title || ""].join("\x1f")).join("\x1e");
    const container = $("al-sources");
    const cards = Array.from(container.querySelectorAll(".source-card"));
    if (sig === lastAlarmPresetSig && (cards.length > 0 || container.querySelector(".alarm-empty-presets"))) {
      return;
    }
    lastAlarmPresetSig = sig;
    if (!presets.length && !cards.some((c) => c._legacySource)) {
      showAlarmNoPresetsState();
      return;
    }
    if (presets.length && !cards.length) {
      addAlarmSourceRow(null, false);
      return;
    }
    cards.forEach((card) => card._refreshPresets?.(presets));
    syncAlarmSourceChrome();
  }

  $("btn-add-source").addEventListener("click", () => {
    addAlarmSourceRow(null, true);
  });

  const DEFAULT_CUSTOM_DAYS = new Set(["Mon", "Wed", "Fri"]);

  function setCustomDayCheckboxes(daysSet) {
    $("al-days-custom").querySelectorAll('input[name="al-day"]').forEach((cb) => {
      cb.checked = daysSet.has(cb.value);
    });
  }

  function enterAlarmEditMode(alarm) {
    editingAlarmSlug = alarm.slug;
    $("al-form-title").textContent = "Edit Alarm";
    $("btn-alarm-submit").textContent = "Save Changes";
    $("btn-alarm-cancel").hidden = false;
    $("al-name").value = alarm.name || "";
    $("al-time").value = alarm.time || "07:30";
    $("al-vol").value = alarm.volume != null ? String(alarm.volume) : "";
    setFieldError("al-name", "al-name-err", "");
    setFieldError("al-time", "al-time-err", "");
    setCustomDaysError("");
    setSourcesError("");

    const presetSchedules = ["weekdays", "daily", "weekends", "once"];
    if (presetSchedules.includes(alarm.days)) {
      setComboboxValue("al-days", alarm.days);
    } else {
      setComboboxValue("al-days", "custom");
      const picked = new Set(String(alarm.days || "").split(",").map((s) => s.trim()).filter(Boolean));
      setCustomDayCheckboxes(picked);
    }

    const sources = Array.isArray(alarm.sources) && alarm.sources.length
      ? alarm.sources
      : [{ action: alarm.action || "spotify", target: alarm.target || "", shuffle: Boolean(alarm.shuffle), preset_slug: alarm.preset_slug || "", preset_name: alarm.preset_name || "" }];
    $("al-sources").replaceChildren();
    sources.forEach((src) => addAlarmSourceRow(src, false));
    setComboboxValue("al-source-mode", alarm.source_mode || "shuffle");

    if (state) render(state);
    $("form-alarm").scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "nearest" });
    $("al-name").focus();
  }

  function exitAlarmEditMode() {
    editingAlarmSlug = "";
    $("al-form-title").textContent = "Create Alarm";
    $("btn-alarm-submit").textContent = "Create Alarm";
    $("btn-alarm-cancel").hidden = true;
    $("al-name").value = "";
    $("al-time").value = "07:30";
    $("al-vol").value = "";
    setFieldError("al-name", "al-name-err", "");
    setFieldError("al-time", "al-time-err", "");
    setCustomDaysError("");
    setSourcesError("");
    setComboboxValue("al-days", "weekdays");
    setCustomDayCheckboxes(DEFAULT_CUSTOM_DAYS);
    setComboboxValue("al-source-mode", "shuffle");
    $("al-sources").replaceChildren();
    if (getSavedPresets().length) addAlarmSourceRow(null, false);
    else showAlarmNoPresetsState();
    if (state) render(state);
  }

  $("btn-alarm-cancel").addEventListener("click", exitAlarmEditMode);

  /* ---- Volume Slider (Design Guide Section 4) ---- */
  const volSlider = $("vol-slider");
  const volOutput = $("vol-output");
  function syncVolSlider() {
    const val = Number(volSlider.value);
    const pct = ((val - Number(volSlider.min)) / (Number(volSlider.max) - Number(volSlider.min))) * 100;
    volSlider.style.setProperty("--range-progress", `${pct}%`);
    volSlider.setAttribute("aria-valuetext", `Level ${val} of 50`);
    volOutput.textContent = String(val);
  }
  volSlider.addEventListener("input", syncVolSlider);
  syncVolSlider();

  /* ---- Copyable Metadata Tag (Design Guide Section 5) ---- */
  async function copyTextWithFeedback(btn, text) {
    if (!text) return;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
        btn.focus({ preventScroll: true });
      }
      btn.classList.add("is-copied");
      setTimeout(() => btn.classList.remove("is-copied"), 1600);
      showToast("Copied to clipboard", "good");
    } catch {
      showToast("Could not copy to clipboard", "danger");
    }
  }

  $("copy-tv-ip").addEventListener("click", (e) => {
    const btn = e.currentTarget;
    copyTextWithFeedback(btn, btn.dataset.copy);
  });
  $("copy-sp-redirect")?.addEventListener("click", (e) => {
    const btn = e.currentTarget;
    copyTextWithFeedback(btn, btn.dataset.copy);
  });

  /* ---- Tabs + Roving Tabindex + Touch Swipe (Design Guide Section 10) ---- */
  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  const tabViewport = $("tab-viewport");

  function selectTab(name, focusTab = false) {
    if (!TABS.includes(name)) return;
    activeTab = name;
    tabBtns.forEach((btn) => {
      const selected = btn.dataset.tab === name;
      btn.setAttribute("aria-selected", String(selected));
      btn.tabIndex = selected ? 0 : -1;
      const panel = $(btn.getAttribute("aria-controls"));
      if (panel) {
        panel.hidden = !selected;
        panel.inert = false;
        panel.removeAttribute("aria-hidden");
        panel.classList.remove("is-swipe-preview");
        panel.style.transform = "";
      }
      if (selected && focusTab) btn.focus();
    });
    tabViewport.classList.remove("is-sliding", "is-settling");
    tabViewport.style.height = "";
    if (name === "logs") fetchLogs(false);
  }

  tabBtns.forEach((btn, idx) => {
    btn.addEventListener("click", () => selectTab(btn.dataset.tab));
    btn.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight") { e.preventDefault(); selectTab(TABS[(idx + 1) % TABS.length], true); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); selectTab(TABS[(idx - 1 + TABS.length) % TABS.length], true); }
      else if (e.key === "Home") { e.preventDefault(); selectTab(TABS[0], true); }
      else if (e.key === "End") { e.preventDefault(); selectTab(TABS[TABS.length - 1], true); }
    });
  });

  // Touch swipe on tab panels (Design Guide Section 10)
  let swipe = null;
  const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function resetSwipe() {
    if (!swipe) return;
    selectTab(activeTab);
    swipe = null;
  }

  tabViewport.addEventListener("touchstart", (e) => {
    if (e.touches.length !== 1) return;
    if (e.target.closest("input, button, .table-wrap, .dropdown-menu")) return;
    const t = e.touches[0];
    swipe = { x0: t.clientX, y0: t.clientY, locked: null, dx: 0, neighbor: null, dir: 0 };
  }, { passive: true });

  tabViewport.addEventListener("touchmove", (e) => {
    if (!swipe || e.touches.length !== 1) return;
    const t = e.touches[0];
    const dx = t.clientX - swipe.x0;
    const dy = t.clientY - swipe.y0;
    if (!swipe.locked) {
      if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
      swipe.locked = Math.abs(dx) >= Math.abs(dy) * 1.5 ? "h" : "v";
      if (swipe.locked === "v") { swipe = null; return; }
    }
    e.preventDefault();
    const curIdx = TABS.indexOf(activeTab);
    const dir = dx < 0 ? 1 : -1;
    const nextIdx = curIdx + dir;
    const curPanel = $(`panel-${activeTab}`);
    const width = tabViewport.clientWidth;
    const gap = 16;

    if (!swipe.started) {
      swipe.started = true;
      tabViewport.style.height = `${curPanel.offsetHeight}px`;
      tabViewport.classList.add("is-sliding");
    }

    let clamped = dx;
    if (nextIdx < 0 || nextIdx >= TABS.length) {
      clamped = dx * 0.25;
      if (swipe.neighbor) {
        swipe.neighbor.hidden = true;
        swipe.neighbor.classList.remove("is-swipe-preview");
        swipe.neighbor.style.transform = "";
        swipe.neighbor = null;
      }
    } else {
      const nextPanel = $(`panel-${TABS[nextIdx]}`);
      if (swipe.neighbor && swipe.neighbor !== nextPanel) {
        swipe.neighbor.hidden = true;
        swipe.neighbor.classList.remove("is-swipe-preview");
        swipe.neighbor.style.transform = "";
      }
      swipe.neighbor = nextPanel;
      swipe.dir = dir;
      nextPanel.hidden = false;
      nextPanel.inert = true;
      nextPanel.setAttribute("aria-hidden", "true");
      nextPanel.classList.add("is-swipe-preview");
      const maxTravel = width + gap;
      clamped = Math.max(-maxTravel, Math.min(maxTravel, dx));
      nextPanel.style.transform = `translateX(${clamped + dir * (width + gap)}px)`;
    }
    swipe.dx = clamped;
    curPanel.style.transform = `translateX(${clamped}px)`;
  }, { passive: false });

  tabViewport.addEventListener("touchend", () => {
    if (!swipe || !swipe.started) { swipe = null; return; }
    const curIdx = TABS.indexOf(activeTab);
    const shouldAdvance = swipe.neighbor && Math.abs(swipe.dx) >= 48;
    const targetName = shouldAdvance ? TABS[curIdx + swipe.dir] : activeTab;
    const curPanel = $(`panel-${activeTab}`);
    const width = tabViewport.clientWidth + 16;

    if (reducedMotion()) {
      selectTab(targetName);
      swipe = null;
      return;
    }
    tabViewport.classList.add("is-settling");
    if (shouldAdvance) {
      curPanel.style.transform = `translateX(${-swipe.dir * width}px)`;
      swipe.neighbor.style.transform = "translateX(0)";
      tabViewport.style.height = `${swipe.neighbor.offsetHeight}px`;
    } else {
      curPanel.style.transform = "translateX(0)";
      if (swipe.neighbor) swipe.neighbor.style.transform = `translateX(${swipe.dir * width}px)`;
    }
    setTimeout(() => { selectTab(targetName); swipe = null; }, 220);
  });
  tabViewport.addEventListener("touchcancel", resetSwipe);
  window.addEventListener("resize", resetSwipe);

  /* ---- Spotlight Command Palette & Shortcuts (Foundations) ---- */
  const spotlightDialog = $("spotlight-dialog");
  const spotlightInput = $("spotlight-input");
  const spotlightList = $("spotlight-list");
  let spotlightMode = "commands";
  let spotlightIdx = 0;

  const COMMANDS = [
    { id: "jump", label: "Jump to…", keys: [ALT_LABEL, "J"], ariaKey: "Alt+J", run: () => openSpotlight("destinations", $("spotlight-launcher")) },
    { id: "power-on", label: "Power TV on", keys: [ALT_LABEL, "Shift", "O"], ariaKey: "Alt+Shift+O", run: () => api("/api/power", { action: "on" }) },
    { id: "power-off", label: "Power TV off", keys: [ALT_LABEL, "Shift", "X"], ariaKey: "Alt+Shift+X", run: () => api("/api/power", { action: "off" }) },
    { id: "hdmi1", label: "Switch to Computer (HDMI 1)", keys: [ALT_LABEL, "Shift", "C"], ariaKey: "Alt+Shift+C", run: () => api("/api/app", { target: "hdmi1" }) },
    { id: "theme", label: "Toggle theme", keys: [ALT_LABEL, "Shift", "T"], ariaKey: "Alt+Shift+T", run: toggleTheme },
    { id: "shortcuts", label: "Keyboard shortcuts", keys: [ALT_LABEL, "/"], ariaKey: "Alt+/", run: () => openShortcuts($("spotlight-launcher")) },
  ];

  const DESTINATIONS = [
    { id: "dest-remote", label: "01 Remote", keys: [ALT_LABEL, "1"], ariaKey: "Alt+1", run: () => selectTab("remote", true) },
    { id: "dest-media", label: "02 Media & Presets", keys: [ALT_LABEL, "2"], ariaKey: "Alt+2", run: () => selectTab("media", true) },
    { id: "dest-alarms", label: "03 Alarms", keys: [ALT_LABEL, "3"], ariaKey: "Alt+3", run: () => selectTab("alarms", true) },
    { id: "dest-timers", label: "04 Timers", keys: [ALT_LABEL, "4"], ariaKey: "Alt+4", run: () => selectTab("timers", true) },
    { id: "dest-logs", label: "05 Logs", keys: [ALT_LABEL, "5"], ariaKey: "Alt+5", run: () => selectTab("logs", true) },
  ];

  function currentSpotlightItems() {
    const rawQ = spotlightInput.value.trim();
    const q = rawQ.toLowerCase();
    if (spotlightMode === "destinations") {
      return q ? DESTINATIONS.filter((x) => x.label.toLowerCase().includes(q)) : DESTINATIONS;
    }
    const matches = q ? COMMANDS.filter((x) => x.label.toLowerCase().includes(q)) : COMMANDS.slice();
    if (rawQ) {
      matches.push({
        id: "search-tv",
        label: `Search TV for "${rawQ}"`,
        keys: ["↵"],
        ariaKey: "Enter",
        run: () => api("/api/search", { keyword: rawQ }),
      });
    }
    return matches;
  }

  function renderSpotlight() {
    const items = currentSpotlightItems();
    spotlightList.replaceChildren();
    if (!items.length) {
      const li = document.createElement("li");
      li.className = "spotlight-empty";
      li.textContent = spotlightMode === "destinations" ? "No matching sections" : "No matching commands";
      spotlightList.appendChild(li);
      spotlightInput.removeAttribute("aria-activedescendant");
      return;
    }
    spotlightIdx = Math.max(0, Math.min(spotlightIdx, items.length - 1));
    items.forEach((item, i) => {
      const li = document.createElement("li");
      li.className = "spotlight-option";
      li.id = `spot-${item.id}`;
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", String(i === spotlightIdx));
      li.setAttribute("aria-keyshortcuts", item.ariaKey);
      const lbl = document.createElement("span");
      lbl.textContent = item.label;
      const keys = document.createElement("span");
      keys.className = "spotlight-keys";
      keys.setAttribute("aria-hidden", "true");
      item.keys.forEach((k) => {
        const kbd = document.createElement("kbd");
        kbd.textContent = k;
        keys.appendChild(kbd);
      });
      li.append(lbl, keys);
      li.addEventListener("mousedown", (e) => {
        e.preventDefault();
        executeSpotlightItem(item);
      });
      spotlightList.appendChild(li);
    });
    spotlightInput.setAttribute("aria-activedescendant", `spot-${items[spotlightIdx].id}`);
  }

  function executeSpotlightItem(item) {
    if (item.id === "jump") {
      spotlightMode = "destinations";
      spotlightInput.value = "";
      spotlightInput.placeholder = "Jump to a section";
      spotlightInput.setAttribute("aria-label", "Jump to a section");
      spotlightList.setAttribute("aria-label", "Sections");
      spotlightIdx = 0;
      renderSpotlight();
      spotlightInput.focus();
      return;
    }
    closeModal(spotlightDialog);
    item.run();
  }

  function openSpotlight(mode = "commands", invoker = null) {
    spotlightMode = mode;
    spotlightInput.value = "";
    spotlightIdx = 0;
    const isDest = mode === "destinations";
    spotlightInput.placeholder = isDest ? "Jump to a section" : "Type a command or search TV…";
    spotlightInput.setAttribute("aria-label", isDest ? "Jump to a section" : "Search commands");
    spotlightList.setAttribute("aria-label", isDest ? "Sections" : "Commands");
    if (!spotlightDialog.open) openModal(spotlightDialog, invoker || $("spotlight-launcher"));
    renderSpotlight();
    spotlightInput.focus();
  }

  function openShortcuts(invoker) {
    const list = $("shortcuts-list");
    list.replaceChildren();
    const rows = [
      ["Open search and commands", [[IS_MAC ? "⌘" : "Ctrl", "K"], ["Ctrl", "Space"]]],
      ...COMMANDS.map((c) => [c.label, [c.keys]]),
      ...DESTINATIONS.map((d) => [`Jump to ${d.label}`, [d.keys]]),
      ["Remote: D-pad navigate", [["↑", "↓", "←", "→"]]],
      ["Remote: Select / Back / Play", [["Enter"], ["Backspace"], ["Space"]]],
      ["Remote: Volume up / down / mute", [["+"], ["-"], ["M"]]],
    ];
    for (const [label, combos] of rows) {
      const li = document.createElement("li");
      li.className = "shortcut-row";
      const lbl = document.createElement("span");
      lbl.textContent = label;
      const right = document.createElement("span");
      right.className = "spotlight-keys";
      combos.forEach((combo, ci) => {
        if (ci > 0) {
          const sep = document.createElement("span");
          sep.style.margin = "0 4px";
          sep.style.color = "var(--muted)";
          sep.textContent = "/";
          right.appendChild(sep);
        }
        combo.forEach((k) => {
          const kbd = document.createElement("kbd");
          kbd.textContent = k;
          right.appendChild(kbd);
        });
      });
      li.append(lbl, right);
      list.appendChild(li);
    }
    openModal($("shortcuts-dialog"), invoker);
  }

  $("spotlight-launcher").addEventListener("click", (e) => openSpotlight("commands", e.currentTarget));
  $("theme-toggle").addEventListener("click", toggleTheme);

  spotlightInput.addEventListener("input", () => { spotlightIdx = 0; renderSpotlight(); });
  spotlightInput.addEventListener("keydown", (e) => {
    const items = currentSpotlightItems();
    if (e.key === "ArrowDown") { e.preventDefault(); spotlightIdx = (spotlightIdx + 1) % Math.max(1, items.length); renderSpotlight(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); spotlightIdx = (spotlightIdx - 1 + Math.max(1, items.length)) % Math.max(1, items.length); renderSpotlight(); }
    else if (e.key === "Enter" && items[spotlightIdx]) { e.preventDefault(); executeSpotlightItem(items[spotlightIdx]); }
  });

  document.addEventListener("keydown", (e) => {
    const inSpotlight = document.activeElement === spotlightInput;
    const inField = !inSpotlight && (document.activeElement?.matches("input, textarea, select, [contenteditable]") || Boolean(document.querySelector("dialog[open]:not(#spotlight-dialog)")));

    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openSpotlight("commands"); return; }
    if (e.ctrlKey && e.code === "Space") { e.preventDefault(); openSpotlight("commands"); return; }
    if (inField || inSpotlight) return;
    if (e.altKey && !e.shiftKey && e.key.toLowerCase() === "j") { e.preventDefault(); openSpotlight("destinations"); }
    else if (e.altKey && !e.shiftKey && e.key === "/") { e.preventDefault(); openShortcuts(); }
    else if (e.altKey && e.shiftKey && e.key.toLowerCase() === "t") { e.preventDefault(); toggleTheme(); }
    else if (e.altKey && e.shiftKey && e.key.toLowerCase() === "o") { e.preventDefault(); api("/api/power", { action: "on" }); }
    else if (e.altKey && e.shiftKey && e.key.toLowerCase() === "x") { e.preventDefault(); api("/api/power", { action: "off" }); }
    else if (e.altKey && e.shiftKey && e.key.toLowerCase() === "c") { e.preventDefault(); api("/api/app", { target: "hdmi1" }); }
    else if (e.altKey && !e.shiftKey && ["1", "2", "3", "4", "5"].includes(e.key)) { e.preventDefault(); selectTab(TABS[Number(e.key) - 1], true); }
    else if (activeTab === "remote" && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const activeEl = document.activeElement;
      const onTabOrRange = Boolean(activeEl && activeEl.matches("[role='tab'], input[type='range']"));
      const onInteractive = Boolean(activeEl && activeEl.matches("button, a, summary, [role='tab'], [role='switch'], [role='button']"));
      const arrowMap = { ArrowUp: "Up", ArrowDown: "Down", ArrowLeft: "Left", ArrowRight: "Right" };
      if (arrowMap[e.key] && !onTabOrRange) {
        e.preventDefault();
        api("/api/key", { key: arrowMap[e.key], count: 1 }, null, { silent: true });
      } else if (e.key === "Enter" && !onInteractive) {
        e.preventDefault();
        api("/api/key", { key: "Select", count: 1 }, null, { silent: true });
      } else if (e.key === "Backspace") {
        e.preventDefault();
        api("/api/key", { key: "Back", count: 1 }, null, { silent: true });
      } else if (e.key === " " && !onInteractive) {
        e.preventDefault();
        api("/api/key", { key: "Play", count: 1 });
      } else if (e.key === "+" || e.key === "=") {
        e.preventDefault();
        api("/api/volume", { mode: "up", value: 1 }, null, { silent: true });
      } else if (e.key === "-") {
        e.preventDefault();
        api("/api/volume", { mode: "down", value: 1 }, null, { silent: true });
      } else if (e.key === "m" || e.key === "M") {
        e.preventDefault();
        api("/api/volume", { mode: "mute" });
      }
    }
  });

  /* ---- Hold-to-Repeat on D-pad & Volume ---- */
  const REPEATABLE_KEYS = new Set(["Up", "Down", "Left", "Right"]);
  const holdRepeat = { delayId: 0, intervalId: 0, targetBtn: null, didRepeat: false, inFlight: false, suppressClickUntil: 0 };

  function fireRepeatableButton(btn) {
    if (holdRepeat.inFlight) return;
    holdRepeat.inFlight = true;
    const req = btn.dataset.key
      ? api("/api/key", { key: btn.dataset.key, count: 1 }, null, { silent: true })
      : api("/api/volume", { mode: btn.dataset.volMode, value: Number(btn.dataset.volVal || 1) }, null, { silent: true });
    req.catch(() => {}).finally(() => { holdRepeat.inFlight = false; });
  }

  function stopHoldRepeat(markSuppress = false) {
    if (holdRepeat.delayId) { clearTimeout(holdRepeat.delayId); holdRepeat.delayId = 0; }
    if (holdRepeat.intervalId) { clearInterval(holdRepeat.intervalId); holdRepeat.intervalId = 0; }
    if (markSuppress && holdRepeat.didRepeat) {
      holdRepeat.suppressClickUntil = performance.now() + 250;
    }
    holdRepeat.targetBtn = null;
    holdRepeat.didRepeat = false;
  }

  document.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    const btn = e.target.closest("[data-key], [data-vol-mode]");
    if (!btn) return;
    const isRepKey = Boolean(btn.dataset.key && REPEATABLE_KEYS.has(btn.dataset.key));
    const isRepVol = btn.dataset.volMode === "up" || btn.dataset.volMode === "down";
    if (!isRepKey && !isRepVol) return;
    stopHoldRepeat(false);
    holdRepeat.targetBtn = btn;
    holdRepeat.didRepeat = false;
    btn.addEventListener("pointerleave", () => stopHoldRepeat(true), { once: true });
    holdRepeat.delayId = setTimeout(() => {
      holdRepeat.delayId = 0;
      if (holdRepeat.targetBtn !== btn) return;
      holdRepeat.didRepeat = true;
      fireRepeatableButton(btn);
      holdRepeat.intervalId = setInterval(() => {
        if (holdRepeat.targetBtn !== btn) { stopHoldRepeat(false); return; }
        fireRepeatableButton(btn);
      }, 120);
    }, 350);
  });

  window.addEventListener("pointerup", () => stopHoldRepeat(true));
  window.addEventListener("pointercancel", () => stopHoldRepeat(true));
  window.addEventListener("blur", () => stopHoldRepeat(false));

  /* ---- Delegated Control Actions (Zero Inline Handlers!) ---- */
  document.addEventListener("click", (e) => {
    const pBtn = e.target.closest("[data-power]");
    if (pBtn) { api("/api/power", { action: pBtn.dataset.power }); return; }

    const kBtn = e.target.closest("[data-key]");
    if (kBtn) {
      if (performance.now() < holdRepeat.suppressClickUntil) return;
      api("/api/key", { key: kBtn.dataset.key, count: 1 });
      return;
    }

    const vBtn = e.target.closest("[data-vol-mode]");
    if (vBtn) {
      if (performance.now() < holdRepeat.suppressClickUntil) return;
      const mode = vBtn.dataset.volMode;
      const body = mode === "mute" ? { mode } : { mode, value: Number(vBtn.dataset.volVal || 1) };
      api("/api/volume", body);
      return;
    }

    const aBtn = e.target.closest("[data-app]");
    if (aBtn) { api("/api/app", { target: aBtn.dataset.app }); return; }

    const sBtn = e.target.closest("[data-sleep]");
    if (sBtn) { api("/api/timers", { name: "sleep", duration: sBtn.dataset.sleep, action: "off" }); return; }
  });

  $("btn-refresh").addEventListener("click", () => refresh(true));
  $("btn-set-vol").addEventListener("click", (e) => {
    const btn = e.currentTarget;
    withButtonLoading(btn, "Applying…", () => api("/api/volume", { mode: "set", value: Number(volSlider.value) }));
  });

  /* ---- Forms ---- */
  function optVol(id) {
    const v = $(id).value.trim();
    return v === "" ? null : Number(v);
  }

  $("form-type").addEventListener("submit", (e) => {
    e.preventDefault();
    const val = $("tv-text").value.trim();
    if (!val) { setFieldError("tv-text", "tv-text-err", "Enter text to send to the TV"); $("tv-text").focus(); return; }
    api("/api/type", { text: val }).then(() => { $("tv-text").value = ""; });
  });

  const favArtRatioCache = new Map();
  const favMarquee = {
    x: 0,
    unitW: 0,
    lastFavSig: "",
    lastFavorites: [],
    dragging: false,
    moved: false,
    dragPointerId: null,
    pausedHover: false,
    pausedFocus: false,
    startX: 0,
    startScrollX: 0,
    lastMoveX: 0,
    lastMoveTs: 0,
    velocity: 0,
    lastTick: 0,
    suppressClickUntil: 0,
    rafId: 0,
    resizeTimer: 0,
    initialized: false,
  };

  function applyFavMarqueeTransform() {
    const rail = $("favorites-rail");
    if (rail) {
      rail.style.transform = `translate3d(${favMarquee.x}px, 0, 0)`;
    }
  }

  function wrapFavMarqueeX() {
    if (favMarquee.unitW <= 0) {
      favMarquee.x = 0;
      return;
    }
    while (favMarquee.x <= -favMarquee.unitW) favMarquee.x += favMarquee.unitW;
    while (favMarquee.x > 0) favMarquee.x -= favMarquee.unitW;
  }

  function measureFavMarqueeUnit() {
    const rail = $("favorites-rail");
    if (!rail || !rail.childElementCount) {
      favMarquee.unitW = 0;
      return;
    }
    const gap = (window.innerWidth || 1280) <= 600 ? 12 : 16;
    if (rail.scrollWidth > 0) {
      favMarquee.unitW = (rail.scrollWidth + gap) / 2;
    }
    wrapFavMarqueeX();
    applyFavMarqueeTransform();
  }

  function stepFavMarquee(ts) {
    const dt = favMarquee.lastTick ? Math.min(0.05, Math.max(0, (ts - favMarquee.lastTick) / 1000)) : 0;
    favMarquee.lastTick = ts;

    const shelf = $("favorites-shelf");
    if (shelf && !shelf.hidden && favMarquee.unitW > 0 && !favMarquee.dragging && dt > 0) {
      if (Math.abs(favMarquee.velocity) > 8) {
        favMarquee.x += favMarquee.velocity * dt;
        favMarquee.velocity *= Math.pow(0.04, dt);
        if (Math.abs(favMarquee.velocity) <= 8) favMarquee.velocity = 0;
        wrapFavMarqueeX();
        applyFavMarqueeTransform();
      } else if (!reducedMotion() && !favMarquee.pausedHover && !favMarquee.pausedFocus && !document.hidden) {
        favMarquee.x -= 34 * dt;
        wrapFavMarqueeX();
        applyFavMarqueeTransform();
      }
    }

    favMarquee.rafId = window.requestAnimationFrame(stepFavMarquee);
  }

  function buildFavCard(p, isClone) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "fav-card";
    card.title = `Launch ${p.name}`;
    if (isClone) {
      card.tabIndex = -1;
      card.setAttribute("aria-hidden", "true");
    }

    const placeholder = document.createElement("div");
    placeholder.className = "fav-art-placeholder";
    placeholder.textContent = formatSourceKind(p.action, p.kind);

    if (p.thumbnail) {
      const img = document.createElement("img");
      img.className = "fav-art";
      img.src = p.thumbnail;
      img.alt = "";
      img.draggable = false;
      img.decoding = "async";
      img.referrerPolicy = "no-referrer";

      const applyFramedLayout = (ratio) => {
        if (!(ratio > 0 && ratio < 1.3)) return;
        card.classList.add("fav-card--framed");
        if (!card.querySelector(".fav-backdrop")) {
          const bg = document.createElement("img");
          bg.className = "fav-backdrop";
          bg.src = p.thumbnail;
          bg.alt = "";
          bg.setAttribute("aria-hidden", "true");
          bg.draggable = false;
          bg.decoding = "async";
          bg.referrerPolicy = "no-referrer";
          card.insertBefore(bg, card.firstChild);
        }
      };

      const classifyArt = () => {
        if (img.naturalWidth > 0 && img.naturalHeight > 0) {
          const ratio = img.naturalWidth / img.naturalHeight;
          favArtRatioCache.set(p.thumbnail, ratio);
          applyFramedLayout(ratio);
        }
      };

      img.addEventListener("load", classifyArt);
      img.addEventListener("error", () => {
        card.classList.remove("fav-card--framed");
        card.querySelector(".fav-backdrop")?.remove();
        img.replaceWith(placeholder);
      });
      card.appendChild(img);

      if (favArtRatioCache.has(p.thumbnail)) {
        applyFramedLayout(favArtRatioCache.get(p.thumbnail));
      } else if (img.complete && img.naturalWidth > 0) {
        classifyArt();
      }
    } else {
      card.appendChild(placeholder);
    }

    const scrim = document.createElement("div");
    scrim.className = "fav-scrim";
    scrim.setAttribute("aria-hidden", "true");

    const body = document.createElement("div");
    body.className = "fav-body";
    const title = document.createElement("div");
    title.className = "fav-title";
    title.textContent = p.name;
    const sub = document.createElement("div");
    sub.className = "fav-sub";
    sub.textContent = p.author || p.title || formatSourceKind(p.action, p.kind);
    body.append(title, sub);
    card.append(scrim, body);

    card.addEventListener("click", async () => {
      card.disabled = true;
      card.setAttribute("aria-busy", "true");
      try {
        await api(`/api/presets/${encodeURIComponent(p.slug)}/run`, {});
      } finally {
        card.disabled = false;
        card.removeAttribute("aria-busy");
      }
    });
    return card;
  }

  function renderFavoritesMarquee(favorites, forceRebuild = false) {
    const shelf = $("favorites-shelf");
    const gallery = $("favorites-gallery");
    const rail = $("favorites-rail");
    if (!shelf || !gallery || !rail) return;

    favMarquee.lastFavorites = favorites;
    if (!favorites.length) {
      shelf.hidden = true;
      rail.replaceChildren();
      rail.style.transform = "";
      favMarquee.lastFavSig = "";
      favMarquee.x = 0;
      favMarquee.unitW = 0;
      favMarquee.velocity = 0;
      return;
    }

    shelf.hidden = false;
    const mobile = (window.innerWidth || 1280) <= 600;
    const cardW = mobile ? 244 : 280;
    const gap = mobile ? 12 : 16;
    const step = cardW + gap;
    const vpWidth = Math.max(320, gallery.clientWidth || window.innerWidth || 1280);
    const vpBucket = `${mobile ? "m" : "d"}:${Math.ceil(vpWidth / 320)}`;
    const favSig =
      vpBucket +
      "|" +
      favorites
        .map((p) =>
          [p.slug || "", p.name || "", p.action || "", p.kind || "", p.thumbnail || "", p.author || "", p.title || ""].join("\x1f")
        )
        .join("\x1e");

    if (!forceRebuild && favSig === favMarquee.lastFavSig && rail.childElementCount > 0) {
      return;
    }
    favMarquee.lastFavSig = favSig;

    const oneSetW = favorites.length * step;
    const unitCopies = Math.max(1, Math.ceil((vpWidth + step) / Math.max(1, oneSetW)));
    const totalCopies = unitCopies * 2;
    const frag = document.createDocumentFragment();
    for (let copyIdx = 0; copyIdx < totalCopies; copyIdx += 1) {
      const isClone = copyIdx > 0;
      for (const p of favorites) {
        frag.appendChild(buildFavCard(p, isClone));
      }
    }
    rail.replaceChildren(frag);

    favMarquee.unitW = rail.scrollWidth > 0 ? (rail.scrollWidth + gap) / 2 : unitCopies * oneSetW;
    wrapFavMarqueeX();
    applyFavMarqueeTransform();
    window.requestAnimationFrame(measureFavMarqueeUnit);
  }

  function initFavoritesMarquee() {
    if (favMarquee.initialized) return;
    favMarquee.initialized = true;
    const gallery = $("favorites-gallery");
    if (!gallery) return;

    gallery.addEventListener("dragstart", (e) => e.preventDefault());
    gallery.addEventListener(
      "click",
      (e) => {
        if (performance.now() < favMarquee.suppressClickUntil) {
          e.preventDefault();
          e.stopPropagation();
        }
      },
      true
    );

    gallery.addEventListener("pointerenter", (e) => {
      if (e.pointerType !== "touch") favMarquee.pausedHover = true;
    });
    gallery.addEventListener("pointerleave", () => {
      favMarquee.pausedHover = false;
    });
    gallery.addEventListener("focusin", (e) => {
      favMarquee.pausedFocus = true;
      const card = e.target && e.target.closest ? e.target.closest(".fav-card") : null;
      if (card && favMarquee.unitW > 0) {
        const gRect = gallery.getBoundingClientRect();
        const cRect = card.getBoundingClientRect();
        if (cRect.left < gRect.left + 12) {
          favMarquee.x += gRect.left + 12 - cRect.left;
          wrapFavMarqueeX();
          applyFavMarqueeTransform();
        } else if (cRect.right > gRect.right - 12) {
          favMarquee.x -= cRect.right - (gRect.right - 12);
          wrapFavMarqueeX();
          applyFavMarqueeTransform();
        }
      }
    });
    gallery.addEventListener("focusout", (e) => {
      if (!gallery.contains(e.relatedTarget)) favMarquee.pausedFocus = false;
    });

    gallery.addEventListener("pointerdown", (e) => {
      if ((e.pointerType === "mouse" && e.button !== 0) || favMarquee.unitW <= 0) return;
      favMarquee.dragging = true;
      favMarquee.moved = false;
      favMarquee.dragPointerId = e.pointerId;
      favMarquee.startX = e.clientX;
      favMarquee.startScrollX = favMarquee.x;
      favMarquee.lastMoveX = e.clientX;
      favMarquee.lastMoveTs = performance.now();
      favMarquee.velocity = 0;
    });

    gallery.addEventListener("pointermove", (e) => {
      if (!favMarquee.dragging || e.pointerId !== favMarquee.dragPointerId) return;
      const dx = e.clientX - favMarquee.startX;
      if (!favMarquee.moved && Math.abs(dx) > 6) {
        favMarquee.moved = true;
        gallery.classList.add("is-dragging");
        try {
          gallery.setPointerCapture(e.pointerId);
        } catch {}
      }
      if (favMarquee.moved) {
        const now = performance.now();
        const dt = Math.max(0.004, (now - favMarquee.lastMoveTs) / 1000);
        const instV = (e.clientX - favMarquee.lastMoveX) / dt;
        favMarquee.velocity = Math.max(-2200, Math.min(2200, favMarquee.velocity * 0.45 + instV * 0.55));
        favMarquee.lastMoveX = e.clientX;
        favMarquee.lastMoveTs = now;
        favMarquee.x = favMarquee.startScrollX + dx;
        wrapFavMarqueeX();
        applyFavMarqueeTransform();
      }
    });

    const endDrag = (e) => {
      if (!favMarquee.dragging) return;
      if (e && e.pointerId != null && e.pointerId !== favMarquee.dragPointerId) return;
      const wasMoved = favMarquee.moved;
      const idleMs = performance.now() - favMarquee.lastMoveTs;
      favMarquee.dragging = false;
      favMarquee.moved = false;
      favMarquee.dragPointerId = null;
      gallery.classList.remove("is-dragging");
      if (e && e.pointerId != null) {
        try {
          if (gallery.hasPointerCapture(e.pointerId)) gallery.releasePointerCapture(e.pointerId);
        } catch {}
      }
      if (wasMoved) {
        favMarquee.suppressClickUntil = performance.now() + 250;
        if (idleMs > 90) favMarquee.velocity = 0;
      } else {
        favMarquee.velocity = 0;
      }
    };

    window.addEventListener("pointerup", endDrag);
    window.addEventListener("pointercancel", endDrag);
    window.addEventListener("blur", () => {
      favMarquee.pausedHover = false;
      if (favMarquee.dragging) endDrag(null);
    });

    gallery.addEventListener(
      "wheel",
      (e) => {
        if (favMarquee.unitW <= 0) return;
        const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.shiftKey ? e.deltaY : 0;
        if (!delta) return;
        e.preventDefault();
        favMarquee.velocity = 0;
        favMarquee.x -= delta;
        wrapFavMarqueeX();
        applyFavMarqueeTransform();
      },
      { passive: false }
    );

    window.addEventListener("resize", () => {
      window.clearTimeout(favMarquee.resizeTimer);
      favMarquee.resizeTimer = window.setTimeout(() => {
        if (favMarquee.lastFavorites.length) {
          renderFavoritesMarquee(favMarquee.lastFavorites, false);
          measureFavMarqueeUnit();
        }
      }, 120);
    });

    favMarquee.rafId = window.requestAnimationFrame(stepFavMarquee);
  }

  initFavoritesMarquee();

  function enterPresetEditMode(preset) {
    editingPresetSlug = preset.slug;
    editingPresetAction = preset.action || "";
    $("pr-form-title").textContent = "Edit Preset";
    $("btn-preset-submit").textContent = "Save Changes";
    $("btn-preset-submit").className = "btn btn-primary";
    $("btn-media-play").className = "btn btn-secondary";
    $("btn-preset-cancel").hidden = false;
    $("pr-name").value = preset.name || "";
    $("pr-target").value = preset.target || "";
    $("pr-vol").value = preset.volume != null ? String(preset.volume) : "";
    $("pr-shuffle").checked = Boolean(preset.shuffle);
    $("pr-favorite").checked = Boolean(preset.favorite);
    setFieldError("pr-name", "pr-name-err", "");
    setFieldError("pr-target", "pr-target-err", "");
    syncMediaComposer();
    triggerPresetPreview(true);
    if (state) render(state);
    $("form-preset").scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "nearest" });
    $("pr-target").focus();
  }

  function exitPresetEditMode() {
    editingPresetSlug = "";
    editingPresetAction = "";
    autoPinnedShow = false;
    $("pr-form-title").textContent = "Play & Save";
    $("btn-preset-submit").textContent = "Save";
    $("btn-preset-submit").className = "btn btn-secondary";
    $("btn-media-play").className = "btn btn-primary";
    $("btn-preset-cancel").hidden = true;
    $("pr-name").value = "";
    $("pr-target").value = "";
    $("pr-vol").value = "";
    $("pr-shuffle").checked = false;
    $("pr-favorite").checked = false;
    setFieldError("pr-name", "pr-name-err", "");
    setFieldError("pr-target", "pr-target-err", "");
    syncMediaComposer();
    renderLivePreview($("pr-preview"), null);
    if (state) render(state);
  }

  function playCurrentMedia() {
    const target = $("pr-target").value.trim();
    if (!target) {
      setFieldError("pr-target", "pr-target-err", "Enter a URL, URI, or app name");
      $("pr-target").focus();
      return;
    }
    const action = currentMediaAction() || "app";
    setFieldError("pr-target", "pr-target-err", "");
    withButtonLoading($("btn-media-play"), "Playing…", () =>
      api("/api/play", {
        action,
        target,
        volume: optVol("pr-vol"),
        shuffle: (action === "spotify" || action === "youtube") ? $("pr-shuffle").checked : false,
      })
    );
  }

  function saveCurrentPreset() {
    const name = $("pr-name").value.trim();
    const target = $("pr-target").value.trim();
    setFieldError("pr-name", "pr-name-err", "");
    if (!target) {
      setFieldError("pr-target", "pr-target-err", "Enter a URL, URI, or app ID");
      $("pr-target").focus();
      return;
    }
    const action = currentMediaAction() || "app";
    const btn = $("btn-preset-submit");
    const targetSlug = editingPresetSlug;
    const path = targetSlug ? `/api/presets/${encodeURIComponent(targetSlug)}` : "/api/presets";
    const method = targetSlug ? "PATCH" : "POST";
    withButtonLoading(btn, "Saving…", () =>
      api(path, {
        name,
        action,
        target,
        volume: optVol("pr-vol"),
        shuffle: (action === "spotify" || action === "youtube") ? $("pr-shuffle").checked : false,
        favorite: $("pr-favorite").checked,
      }, method)
    ).then(() => {
      if (targetSlug) {
        exitPresetEditMode();
      } else {
        autoPinnedShow = false;
        $("pr-name").value = "";
        $("pr-target").value = "";
        $("pr-vol").value = "";
        $("pr-shuffle").checked = false;
        $("pr-favorite").checked = false;
        syncMediaComposer();
        renderLivePreview($("pr-preview"), null);
      }
    });
  }

  $("btn-preset-cancel").addEventListener("click", exitPresetEditMode);
  $("btn-preset-submit").addEventListener("click", saveCurrentPreset);
  $("btn-media-play").addEventListener("click", (e) => {
    e.preventDefault();
    playCurrentMedia();
  });
  $("form-preset").addEventListener("submit", (e) => {
    e.preventDefault();
    if (editingPresetSlug) saveCurrentPreset();
    else playCurrentMedia();
  });

  $("form-alarm").addEventListener("submit", (e) => {
    e.preventDefault();
    const name = $("al-name").value.trim();
    const timeVal = $("al-time").value.trim();
    if (!name) { setFieldError("al-name", "al-name-err", "Enter an alarm name"); $("al-name").focus(); return; }
    if (!timeVal) { setFieldError("al-time", "al-time-err", "Choose an alarm time"); $("al-time").focus(); return; }
    const cards = Array.from($("al-sources").querySelectorAll(".source-card"));
    if (!cards.length) {
      setSourcesError("Save media in Media & Presets first, then select a preset source");
      return;
    }
    const presets = getSavedPresets();
    const sources = [];
    for (let i = 0; i < cards.length; i++) {
      const card = cards[i];
      const slug = card.querySelector(".source-preset-val").value;
      const preset = presets.find((p) => p.slug === slug);
      if (preset) {
        const shuffle = (preset.action === "spotify" || preset.action === "youtube")
          ? card.querySelector(".source-shuffle-val").checked
          : false;
        sources.push({
          preset_slug: preset.slug,
          preset_name: preset.name,
          action: preset.action,
          target: preset.target || "",
          shuffle,
        });
      } else if (slug === "__legacy__" && card._legacySource) {
        const leg = card._legacySource;
        const shuffle = (leg.action === "spotify" || leg.action === "youtube")
          ? card.querySelector(".source-shuffle-val").checked
          : false;
        sources.push({ action: leg.action, target: leg.target || "", shuffle });
      } else {
        setSourcesError(`Source ${i + 1}: select a saved preset`);
        card.querySelector(".custom-dropdown-input")?.focus();
        return;
      }
    }
    setSourcesError("");
    let days = $("al-days").value;
    if (days === "custom") {
      const pickedDays = Array.from($("al-days-custom").querySelectorAll('input[name="al-day"]:checked')).map((el) => el.value);
      if (!pickedDays.length) {
        setCustomDaysError("Select at least one day");
        $("al-days-custom").querySelector('input[name="al-day"]')?.focus();
        return;
      }
      days = pickedDays.join(",");
    }
    setCustomDaysError("");
    const btn = $("btn-alarm-submit");
    const targetSlug = editingAlarmSlug;
    const path = targetSlug ? `/api/alarms/${encodeURIComponent(targetSlug)}` : "/api/alarms";
    const method = targetSlug ? "PATCH" : "POST";
    withButtonLoading(btn, "Saving…", () =>
      api(path, {
        name,
        time: timeVal,
        days,
        source_mode: $("al-source-mode").value,
        sources,
        volume: optVol("al-vol"),
      }, method)
    ).then(() => {
      if (targetSlug) exitAlarmEditMode();
      else $("al-name").value = "";
    });
  });

  $("form-timer").addEventListener("submit", (e) => {
    e.preventDefault();
    const name = $("tm-name").value.trim();
    const duration = $("tm-dur").value.trim();
    if (!name) { setFieldError("tm-name", "tm-name-err", "Enter a timer name"); $("tm-name").focus(); return; }
    if (!duration) { setFieldError("tm-dur", "tm-dur-err", "Enter a duration like 30m or 1h"); $("tm-dur").focus(); return; }
    const btn = e.currentTarget.querySelector('button[type="submit"]');
    withButtonLoading(btn, "Starting…", () =>
      api("/api/timers", {
        name, duration, action: $("tm-action").value,
        target: $("tm-target").value.trim(), volume: optVol("tm-vol"),
        shuffle: $("tm-shuffle").checked,
      })
    );
  });

  /* ---- In-Depth Logs Tab ---- */
  let logsData = { logs: [], total: 0, counts: {} };
  let logCategory = "all";
  let logErrorsOnly = false;
  let logQuery = "";
  let lastLogMarker = "";
  const openLogIds = new Set();

  function formatLogDetails(details) {
    if (!details || typeof details !== "object") return [];
    return Object.entries(details).filter(([, v]) => v !== null && v !== undefined && v !== "");
  }

  function renderLogsView() {
    const tbody = $("logs-tbody");
    const summaryEl = $("logs-summary");
    if (!tbody || !summaryEl) return;

    const allLogs = Array.isArray(logsData.logs) ? logsData.logs : [];
    const counts = logsData.counts || {};
    $("log-cat-filters").querySelectorAll("[data-log-cat]").forEach((chip) => {
      const cat = chip.dataset.logCat;
      chip.setAttribute("aria-pressed", String(cat === logCategory));
      const base = cat === "all" ? "All" : cat === "ecp" ? "ECP" : cat.charAt(0).toUpperCase() + cat.slice(1);
      const cnt = counts[cat];
      chip.textContent = typeof cnt === "number" ? `${base} (${cnt})` : base;
    });

    const q = logQuery.trim().toLowerCase();
    const filtered = allLogs.filter((ev) => {
      if (logCategory !== "all" && ev.category !== logCategory) return false;
      if (logErrorsOnly && ev.ok && ev.level !== "error") return false;
      if (q) {
        const hay = `${ev.source || ""} ${ev.message || ""} ${ev.method || ""} ${ev.path || ""} ${JSON.stringify(ev.details || {})}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const errCount = typeof counts.error === "number" ? counts.error : allLogs.filter((e) => !e.ok).length;
    summaryEl.textContent = `Showing ${filtered.length} of ${logsData.total || allLogs.length} entries` + (errCount ? ` · ${errCount} error${errCount === 1 ? "" : "s"}` : "");

    tbody.replaceChildren();
    if (!filtered.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.className = "empty-state";
      td.textContent = allLogs.length ? "No logs match the current filter." : "No log entries recorded yet.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    for (const ev of filtered) {
      const tr = document.createElement("tr");

      const tdTime = document.createElement("td");
      tdTime.className = "record-mono";
      const t = document.createElement("time");
      t.dateTime = ev.time || "";
      t.title = ev.time || "";
      const datePart = (ev.time || "").slice(5, 10);
      const timePart = (ev.time || "").slice(11, 19);
      t.textContent = datePart ? `${datePart} ${timePart}` : timePart || "—";
      tdTime.appendChild(t);

      const tdLevel = document.createElement("td");
      const lvlBadge = document.createElement("span");
      const lvl = !ev.ok || ev.level === "error" ? "error" : (ev.level || "info");
      lvlBadge.className = "badge " + (lvl === "error" ? "badge-danger" : lvl === "warn" ? "badge-caution" : "badge-good");
      lvlBadge.textContent = lvl === "error" ? "ERR" : lvl === "warn" ? "WARN" : "OK";
      tdLevel.appendChild(lvlBadge);

      const tdSrc = document.createElement("td");
      tdSrc.className = "record-mono";
      tdSrc.textContent = ev.source || "system";
      if (ev.category) {
        const catSub = document.createElement("div");
        catSub.className = "log-sub";
        catSub.textContent = ev.category;
        tdSrc.appendChild(catSub);
      }

      const tdMsg = document.createElement("td");
      const msgDiv = document.createElement("div");
      msgDiv.textContent = ev.message || "";
      if (!ev.ok) msgDiv.className = "log-msg-error";
      tdMsg.appendChild(msgDiv);

      if (ev.method || ev.path) {
        const sub = document.createElement("div");
        sub.className = "log-sub";
        sub.textContent = `${ev.method || ""} ${ev.path || ""}`.trim();
        tdMsg.appendChild(sub);
      }

      const pairs = formatLogDetails(ev.details);
      if (pairs.length) {
        const det = document.createElement("details");
        det.className = "log-details";
        const logId = ev.id || `${ev.time}:${ev.source}`;
        if (openLogIds.has(logId)) det.open = true;
        det.addEventListener("toggle", () => {
          if (det.open) openLogIds.add(logId);
          else openLogIds.delete(logId);
        });
        const sum = document.createElement("summary");
        sum.textContent = `Details (${pairs.length})`;
        const dl = document.createElement("dl");
        dl.className = "log-kv";
        for (const [k, v] of pairs) {
          const dt = document.createElement("dt");
          dt.textContent = k;
          const dd = document.createElement("dd");
          dd.textContent = String(v);
          dl.append(dt, dd);
        }
        det.append(sum, dl);
        tdMsg.appendChild(det);
      }

      const tdDur = document.createElement("td");
      tdDur.className = "num record-mono";
      tdDur.textContent = typeof ev.duration_ms === "number" ? `${ev.duration_ms}ms` : "—";

      tr.append(tdTime, tdLevel, tdSrc, tdMsg, tdDur);
      tbody.appendChild(tr);
    }
  }

  async function fetchLogs(notifyOnError = false) {
    try {
      const r = await fetch("/api/logs?limit=250", { headers: { Accept: "application/json" } });
      const data = await r.json();
      if (!r.ok || !data.ok) throw new Error(data.error || `HTTP ${r.status}`);
      logsData = data;
      renderLogsView();
    } catch (err) {
      if (notifyOnError) showToast(err.message || "Failed loading logs", "danger");
    }
  }

  $("log-search").addEventListener("input", (e) => {
    logQuery = e.target.value;
    renderLogsView();
  });
  $("log-errors-only").addEventListener("change", (e) => {
    logErrorsOnly = Boolean(e.target.checked);
    renderLogsView();
  });
  $("log-cat-filters").addEventListener("click", (e) => {
    const chip = e.target.closest("[data-log-cat]");
    if (!chip) return;
    logCategory = chip.dataset.logCat || "all";
    renderLogsView();
  });
  $("btn-logs-refresh").addEventListener("click", () => {
    withButtonLoading($("btn-logs-refresh"), "Refreshing…", () => fetchLogs(true));
  });
  $("btn-logs-clear").addEventListener("click", () => {
    withButtonLoading($("btn-logs-clear"), "Clearing…", () =>
      api("/api/logs", null, "DELETE").then(() => fetchLogs(true))
    );
  });

  /* ---- Spotify Connect Controls ---- */
  let spClientIdDirty = false;
  let spDevicesLoaded = false;
  let spCachedDevices = [];

  $("sp-client-id")?.addEventListener("input", () => {
    spClientIdDirty = true;
  });

  function syncSpotifyDeviceMenu(devices, selectedId, selectedName) {
    const combo = $("sp-device-combobox");
    const menu = $("sp-device-menu");
    if (!combo || !menu) return;
    menu.replaceChildren();

    const autoLi = document.createElement("li");
    autoLi.className = "dropdown-item";
    autoLi.id = "sp-dev-opt-auto";
    autoLi.setAttribute("role", "option");
    autoLi.dataset.value = "";
    autoLi.dataset.label = "Auto-detect Roku TV";
    autoLi.textContent = "Auto-detect Roku TV";
    menu.appendChild(autoLi);

    const seen = new Set([""]);
    for (const d of devices || []) {
      if (!d || !d.id || seen.has(d.id)) continue;
      seen.add(d.id);
      const li = document.createElement("li");
      li.className = "dropdown-item";
      li.id = `sp-dev-opt-${String(d.id).replace(/[^A-Za-z0-9_-]/g, "")}`;
      li.setAttribute("role", "option");
      li.dataset.value = d.id;
      li.dataset.label = d.name || d.id;
      li.dataset.search = `${d.name || ""} ${d.type || ""}`.trim().toLowerCase();
      const parts = [d.name || d.id];
      if (d.type) parts.push(d.type);
      if (d.is_active) parts.push("Active");
      li.textContent = parts.join(" · ");
      menu.appendChild(li);
    }

    if (selectedId && !seen.has(selectedId)) {
      const savedLi = document.createElement("li");
      savedLi.className = "dropdown-item";
      savedLi.id = "sp-dev-opt-saved";
      savedLi.setAttribute("role", "option");
      savedLi.dataset.value = selectedId;
      savedLi.dataset.label = selectedName || selectedId;
      savedLi.textContent = `${selectedName || selectedId} (saved)`;
      menu.appendChild(savedLi);
    }

    const emptyLi = document.createElement("li");
    emptyLi.className = "dropdown-empty";
    emptyLi.hidden = true;
    emptyLi.textContent = "No matching devices";
    menu.appendChild(emptyLi);

    combo._syncComboOptions(
      selectedId || "",
      selectedId ? (selectedName || selectedId) : "Auto-detect Roku TV"
    );
  }

  async function refreshSpotifyDevices({ quiet = false } = {}) {
    const hint = $("sp-device-hint");
    try {
      const data = await fetch("/api/spotify/devices", { headers: { Accept: "application/json" } }).then(async (r) => {
        const j = await r.json();
        if (!r.ok || j.ok === false) throw new Error(j.error || `HTTP ${r.status}`);
        return j;
      });
      spCachedDevices = Array.isArray(data.devices) ? data.devices : [];
      spDevicesLoaded = true;
      const sp = (state && state.spotify) || {};
      syncSpotifyDeviceMenu(spCachedDevices, sp.device_id || "", sp.device_name || "");
      if (hint) {
        if (!spCachedDevices.length) {
          hint.textContent = "No active Spotify Connect devices found. Open Spotify on the TV and refresh.";
          hint.hidden = false;
        } else {
          hint.textContent = "";
          hint.hidden = true;
        }
      }
      if (!quiet) showToast(`Found ${spCachedDevices.length} Spotify device${spCachedDevices.length === 1 ? "" : "s"}`, "good");
    } catch (err) {
      if (!quiet) showToast(err.message || "Failed loading Spotify devices", "danger");
    }
  }

  function renderSpotifyConnect(sp) {
    if (!sp) return;
    const badge = $("sp-status-badge");
    const acctMeta = $("sp-account-meta");
    const note = $("sp-status-note");
    const noteLabel = $("sp-status-note-label");
    const noteText = $("sp-status-note-text");
    const steps = $("sp-setup-steps");
    const redirBtn = $("copy-sp-redirect");
    const cidInput = $("sp-client-id");
    const connectBtn = $("btn-sp-connect");
    const disconnectBtn = $("btn-sp-disconnect");
    const devSection = $("sp-device-section");

    if (badge) {
      if (sp.connected) {
        badge.className = "badge badge-good";
        badge.textContent = sp.account_name ? `Connected · ${sp.account_name}` : "Connected";
      } else if (sp.last_error) {
        badge.className = "badge badge-caution";
        badge.textContent = "Reconnect needed";
      } else {
        badge.className = "badge badge-nominal";
        badge.textContent = "Not connected";
      }
    }
    if (acctMeta) {
      if (sp.connected && sp.product) {
        acctMeta.textContent = sp.product === "premium" ? "Spotify Premium" : `Plan: ${sp.product}`;
        acctMeta.hidden = false;
      } else {
        acctMeta.textContent = "";
        acctMeta.hidden = true;
      }
    }
    if (note && noteLabel && noteText) {
      if (!sp.connected && sp.last_error) {
        noteLabel.textContent = "Reconnect needed:";
        noteText.textContent = sp.last_error;
        note.hidden = false;
      } else if (sp.connected && sp.product && sp.product !== "premium") {
        noteLabel.textContent = "Premium required:";
        noteText.textContent = "Spotify Premium is required for remote Connect shuffle; playlists will launch directly on TV.";
        note.hidden = false;
      } else {
        note.hidden = true;
      }
    }
    if (steps) steps.hidden = Boolean(sp.connected);
    if (redirBtn) {
      const redir = sp.redirect_uri || "";
      redirBtn.dataset.copy = redir;
      redirBtn.textContent = redir || "Unavailable";
      const lbl = redir ? `Copy Spotify redirect URI ${redir}` : "Copy Spotify redirect URI";
      redirBtn.setAttribute("aria-label", lbl);
      redirBtn.title = lbl;
    }
    if (cidInput && document.activeElement !== cidInput && !spClientIdDirty) {
      cidInput.value = sp.client_id || "";
    }
    if (connectBtn) connectBtn.textContent = sp.connected ? "Reconnect Spotify" : "Connect Spotify";
    if (disconnectBtn) disconnectBtn.hidden = !sp.connected;
    if (devSection) {
      devSection.hidden = !sp.connected;
      if (sp.connected) {
        syncSpotifyDeviceMenu(spCachedDevices, sp.device_id || "", sp.device_name || "");
        if (!spDevicesLoaded) refreshSpotifyDevices({ quiet: true });
      } else {
        spDevicesLoaded = false;
        spCachedDevices = [];
        const hint = $("sp-device-hint");
        if (hint) { hint.textContent = ""; hint.hidden = true; }
      }
    }
  }

  $("btn-sp-connect")?.addEventListener("click", () => {
    const input = $("sp-client-id");
    const cid = (input?.value || "").trim();
    if (!/^[A-Za-z0-9]{1,128}$/.test(cid)) {
      setFieldError("sp-client-id", "sp-client-id-err", "Enter a valid alphanumeric Spotify Client ID");
      input?.focus();
      return;
    }
    setFieldError("sp-client-id", "sp-client-id-err", "");
    spClientIdDirty = false;
    withButtonLoading($("btn-sp-connect"), "Connecting…", async () => {
      const data = await api("/api/spotify/auth/start", { client_id: cid }, "POST", { silent: true });
      if (data.authorize_url) window.location.assign(data.authorize_url);
    });
  });

  $("btn-sp-disconnect")?.addEventListener("click", () => {
    spClientIdDirty = false;
    spDevicesLoaded = false;
    spCachedDevices = [];
    withButtonLoading($("btn-sp-disconnect"), "Disconnecting…", () =>
      api("/api/spotify/disconnect", {}, "POST")
    );
  });

  $("btn-sp-devices-refresh")?.addEventListener("click", () => {
    withButtonLoading($("btn-sp-devices-refresh"), "Refreshing…", () => refreshSpotifyDevices({ quiet: false }));
  });

  $("sp-device-id")?.addEventListener("change", () => {
    const devId = $("sp-device-id").value || "";
    const opt = Array.from($("sp-device-menu").querySelectorAll(".dropdown-item")).find((o) => o.dataset.value === devId);
    const devName = devId && opt ? (opt.dataset.label || "") : "";
    api("/api/spotify/config", { device_id: devId, device_name: devName }, "PATCH");
  });

  /* ---- Safe DOM Rendering (Zero innerHTML with Untrusted Data) ---- */
  function render(s) {
    state = s;
    $("server-clock").textContent = (s.time || "").slice(11) || "--:--:--";
    const badge = $("power-badge");
    if (s.tv && s.tv.reachable) {
      $("tv-name").textContent = s.tv.name || "Hisense Roku TV";
      const pm = s.tv.power_mode || "Unknown";
      badge.textContent = pm;
      badge.className = "badge " + (pm === "PowerOn" ? "badge-good" : "badge-caution");
      const appName = (s.tv.active_app && s.tv.active_app.name) || "Home";
      $("metric-app").textContent = appName;
      $("metric-app").title = appName;
      const pl = s.tv.player || {};
      $("metric-player").textContent = (pl.state === "play" || pl.state === "pause")
        ? `${pl.state} ${fmtDuration((pl.position_ms || 0) / 1000)}`
        : (pl.state === "close" ? "Idle" : (pl.state || "Idle"));
    } else {
      badge.textContent = "Unreachable";
      badge.className = "badge badge-danger";
      $("metric-app").textContent = "—";
      $("metric-app").title = "TV offline";
      $("metric-player").textContent = "Offline";
    }

    const alarms = s.alarms || [];
    const timers = s.timers || [];
    const presets = s.presets || [];
    $("metric-scheduled").textContent = `${alarms.filter((a) => a.enabled).length} / ${timers.length}`;
    $("alarm-count").textContent = alarms.length ? `(${alarms.length})` : "";
    $("timer-count").textContent = timers.length ? `(${timers.length})` : "";
    $("log-count").textContent = s.log_count ? `(${s.log_count})` : "";

    syncAlarmPresetOptions(presets);

    // Installed Apps
    const appsList = $("apps-list");
    appsList.replaceChildren();
    for (const a of s.apps || []) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-secondary";
      btn.dataset.app = a.id;
      btn.textContent = a.name;
      appsList.appendChild(btn);
    }

    // Presets
    const prList = $("presets-list");
    prList.replaceChildren();
    if (!presets.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "No presets saved yet.";
      prList.appendChild(empty);
    } else {
      for (const p of presets) {
        const row = document.createElement("div");
        row.className = "record-row";
        const main = document.createElement("div");
        main.className = "record-main";

        const wrap = document.createElement("div");
        wrap.className = "media-preview-compact";
        if (p.thumbnail) wrap.appendChild(createMediaThumb(p.thumbnail, false));
        const info = document.createElement("div");
        info.className = "media-info";

        const titleRow = document.createElement("div");
        titleRow.className = "record-title";
        const nameEl = document.createElement("span");
        nameEl.textContent = p.name;
        titleRow.appendChild(nameEl);
        if (p.shuffle) {
          const sh = document.createElement("span");
          sh.className = "badge badge-nominal";
          sh.textContent = "Shuffle";
          titleRow.appendChild(sh);
        }
        if (p.slug === editingPresetSlug) {
          const ed = document.createElement("span");
          ed.className = "badge badge-caution";
          ed.textContent = "Editing";
          titleRow.appendChild(ed);
        }

        const sub = document.createElement("div");
        sub.className = p.title ? "media-sub" : "record-mono";
        const parts = [];
        if (p.title) parts.push(p.title);
        parts.push(formatSourceKind(p.action, p.kind));
        if (p.author) parts.push(p.author);
        else if (!p.title && p.target) parts.push(p.target);
        if (p.volume != null) parts.push(`vol ${p.volume}`);
        sub.textContent = parts.filter(Boolean).join(" · ");
        if (p.target) sub.title = p.target;

        info.append(titleRow, sub);
        wrap.appendChild(info);
        main.appendChild(wrap);

        const actions = document.createElement("div");
        actions.className = "row-wrap";
        const favBtn = document.createElement("button");
        favBtn.type = "button";
        favBtn.className = "btn-icon btn-fav";
        favBtn.setAttribute("aria-pressed", String(Boolean(p.favorite)));
        const favLabel = p.favorite ? `Remove ${p.name} from favorites` : `Add ${p.name} to favorites`;
        favBtn.setAttribute("aria-label", favLabel);
        favBtn.title = favLabel;
        favBtn.appendChild(svgIcon("star", "icon"));
        favBtn.addEventListener("click", () => api(`/api/presets/${encodeURIComponent(p.slug)}`, { favorite: !p.favorite }, "PATCH"));
        const playBtn = document.createElement("button");
        playBtn.type = "button";
        playBtn.className = "btn btn-primary";
        playBtn.textContent = "Play";
        playBtn.addEventListener("click", () => withButtonLoading(playBtn, "Playing…", () => api(`/api/presets/${encodeURIComponent(p.slug)}/run`, {})));
        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "btn btn-secondary";
        editBtn.textContent = "Edit";
        editBtn.addEventListener("click", () => enterPresetEditMode(p));
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger";
        delBtn.textContent = "Delete";
        delBtn.addEventListener("click", () =>
          api(`/api/presets/${encodeURIComponent(p.slug)}`, null, "DELETE").then(() => {
            if (p.slug === editingPresetSlug) exitPresetEditMode();
          })
        );
        actions.append(favBtn, playBtn, editBtn, delBtn);
        row.append(main, actions);
        prList.appendChild(row);
      }
    }

    // Full-Width Favorites Auto-Sliding Marquee (visible across all tabs)
    renderFavoritesMarquee(presets.filter((p) => p.favorite), false);

    // Alarms (with Design Guide Section 4 Switches, multi-source previews + native Rename Dialog)
    const alList = $("alarms-list");
    alList.replaceChildren();
    if (!alarms.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "No alarms configured yet.";
      alList.appendChild(empty);
    } else {
      for (const a of alarms) {
        const row = document.createElement("div");
        row.className = "record-row";

        const main = document.createElement("div");
        main.className = "record-main";

        const titleRow = document.createElement("div");
        titleRow.className = "record-title";
        const switchLabel = document.createElement("label");
        switchLabel.className = "control-row";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.className = "switch-input";
        cb.setAttribute("role", "switch");
        cb.checked = Boolean(a.enabled);
        cb.setAttribute("aria-label", `Enable alarm ${a.name}`);
        cb.addEventListener("change", () => api(`/api/alarms/${encodeURIComponent(a.slug)}`, { enabled: cb.checked }, "PATCH"));
        const track = document.createElement("span");
        track.className = "switch-track";
        const thumb = document.createElement("span");
        thumb.className = "switch-thumb";
        track.appendChild(thumb);
        const nameSpan = document.createElement("span");
        nameSpan.textContent = a.name;
        switchLabel.append(cb, track, nameSpan);

        const stBadge = document.createElement("span");
        stBadge.className = "badge " + (a.enabled ? "badge-good" : "badge-nominal");
        stBadge.textContent = a.enabled ? "Enabled" : "Paused";
        titleRow.append(switchLabel, stBadge);
        if (a.slug === editingAlarmSlug) {
          const edBadge = document.createElement("span");
          edBadge.className = "badge badge-caution";
          edBadge.textContent = "Editing";
          titleRow.appendChild(edBadge);
        }

        const sources = Array.isArray(a.sources) && a.sources.length
          ? a.sources
          : [{ action: a.action, target: a.target, shuffle: Boolean(a.shuffle), title: a.title, thumbnail: a.thumbnail }];
        if (sources.length > 1) {
          const modeBadge = document.createElement("span");
          modeBadge.className = "badge badge-nominal";
          modeBadge.textContent = `${a.source_mode === "sequence" ? "Rotate" : "Shuffle"} · ${sources.length} sources`;
          titleRow.appendChild(modeBadge);
        }

        const meta = document.createElement("div");
        meta.className = "record-mono";
        meta.textContent = `${a.days} @ ${a.time_12h || fmtTime12(a.time)}` + (a.volume != null ? ` · vol ${a.volume}` : "");
        main.append(titleRow, meta);

        const srcList = document.createElement("div");
        srcList.className = "alarm-sources-list";
        sources.forEach((src) => {
          srcList.appendChild(buildMediaChip(src, { compact: true }));
        });
        main.appendChild(srcList);

        if (a.next_trigger) {
          const nxt = document.createElement("div");
          nxt.className = "record-meta";
          nxt.textContent = `Next: ${a.next_trigger}`;
          main.appendChild(nxt);
        }

        const actions = document.createElement("div");
        actions.className = "row-wrap";
        const testBtn = document.createElement("button");
        testBtn.type = "button";
        testBtn.className = "btn btn-secondary";
        testBtn.textContent = "Test";
        testBtn.addEventListener("click", () => withButtonLoading(testBtn, "Testing…", () => api(`/api/alarms/${encodeURIComponent(a.slug)}/test`, {})));
        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "btn btn-secondary";
        editBtn.textContent = "Edit";
        editBtn.addEventListener("click", () => enterAlarmEditMode(a));
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger";
        delBtn.textContent = "Delete";
        delBtn.addEventListener("click", () =>
          api(`/api/alarms/${encodeURIComponent(a.slug)}`, null, "DELETE").then(() => {
            if (a.slug === editingAlarmSlug) exitAlarmEditMode();
          })
        );
        actions.append(testBtn, editBtn, delBtn);
        row.append(main, actions);
        alList.appendChild(row);
      }
    }

    // Timers
    const tmList = $("timers-list");
    tmList.replaceChildren();
    if (!timers.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "No active countdown timers.";
      tmList.appendChild(empty);
    } else {
      for (const t of timers) {
        const row = document.createElement("div");
        row.className = "record-row";
        const main = document.createElement("div");
        main.className = "record-main";
        const title = document.createElement("div");
        title.className = "record-title";
        const nameEl = document.createElement("span");
        nameEl.textContent = t.name;
        const badgeEl = document.createElement("span");
        badgeEl.className = "badge badge-caution";
        badgeEl.textContent = `in ${fmtDuration(t.remaining_s)}`;
        title.append(nameEl, badgeEl);
        const meta = document.createElement("div");
        meta.className = "record-mono";
        const fireHHMM = (t.fire_at || "").slice(11, 16);
        meta.textContent = `Fires at ${fireHHMM ? fmtTime12(fireHHMM) : "--:--"}` + (t.volume != null ? ` · vol ${t.volume}` : "");
        main.append(title, meta);
        if (t.title || t.thumbnail || t.action !== "off") {
          const srcWrap = document.createElement("div");
          srcWrap.className = "alarm-sources-list";
          srcWrap.appendChild(buildMediaChip(t, { compact: true }));
          main.appendChild(srcWrap);
        } else {
          meta.textContent += " · Power Off";
        }

        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-danger";
        cancelBtn.textContent = "Cancel";
        cancelBtn.addEventListener("click", () => api(`/api/timers/${encodeURIComponent(t.slug)}`, null, "DELETE"));
        row.append(main, cancelBtn);
        tmList.appendChild(row);
      }
    }

    // Spotify Connect state & media composer shuffle note
    renderSpotifyConnect(s.spotify || null);
    syncMediaComposer();

    // Logs sync (refresh full structured logs when marker changes while viewing Logs)
    const topEv = (s.events && s.events[0]) || null;
    const marker = `${s.log_count || 0}:${topEv ? (topEv.id || topEv.time) : ""}`;
    if (marker !== lastLogMarker) {
      lastLogMarker = marker;
      if (activeTab === "logs") fetchLogs(false);
    }
  }

  function handleInitialLocationState() {
    try {
      const url = new URL(window.location.href);
      const spParam = url.searchParams.get("spotify");
      const spErr = url.searchParams.get("spotify_error");
      if (spParam === "connected") {
        showToast("Spotify connected", "good");
        selectTab("media");
        url.searchParams.delete("spotify");
        url.hash = "#media";
        history.replaceState(null, "", url.pathname + (url.search || "") + url.hash);
      } else if (spErr !== null) {
        showToast(spErr || "Spotify authorization failed", "danger");
        selectTab("media");
        url.searchParams.delete("spotify_error");
        url.hash = "#media";
        history.replaceState(null, "", url.pathname + (url.search || "") + url.hash);
      } else if (url.hash) {
        const hashTab = url.hash.slice(1).toLowerCase();
        if (TABS.includes(hashTab)) selectTab(hashTab);
      }
    } catch {}
  }

  async function refresh(full = false) {
    try {
      const r = await fetch("/api/state" + (full ? "" : "?fast=1"), { headers: { Accept: "application/json" } });
      const data = await r.json();
      if (data.ok) render(data);
    } catch {}
  }

  handleInitialLocationState();
  refresh(true);
  setInterval(() => {
    if (!document.hidden) refresh(false);
  }, 5000);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopHoldRepeat(false);
    else refresh(false);
  });
})();
