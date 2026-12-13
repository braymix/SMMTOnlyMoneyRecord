// ig-autopost — JS dell'interfaccia. Nessuno script inline (CSP script-src 'self').
(function () {
  "use strict";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const csrf = () => ($('meta[name="csrf-token"]') || {}).content || "";

  // --- HTMX: token CSRF su ogni richiesta -------------------------------------------------
  document.addEventListener("htmx:configRequest", (e) => { e.detail.headers["X-CSRF-Token"] = csrf(); });

  // --- conferma a due tocchi (niente dialog bloccanti) -------------------------------------
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-confirm]");
    if (!btn) return;
    if (btn.classList.contains("confirming")) return; // secondo tocco: procede
    e.preventDefault();
    const label = btn.textContent;
    btn.classList.add("confirming");
    btn.textContent = "Tocca di nuovo per confermare";
    btn.title = btn.dataset.confirm;
    setTimeout(() => { btn.classList.remove("confirming"); btn.textContent = label; }, 4000);
  }, true);

  // --- select che inviano il form ---------------------------------------------------------
  $$("select.auto-submit").forEach((s) => s.addEventListener("change", () => s.form.submit()));

  // --- service worker ---------------------------------------------------------------------
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {}));
  }

  // --- installazione PWA ------------------------------------------------------------------
  let installEvent = null;
  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    installEvent = e;
    const card = $("#install-card");
    if (card) card.hidden = false;
  });
  const installBtn = $("#install-btn");
  if (installBtn) installBtn.addEventListener("click", async () => {
    if (!installEvent) return;
    installEvent.prompt();
    await installEvent.userChoice;
    installEvent = null;
    $("#install-card").hidden = true;
  });

  // --- form post ---------------------------------------------------------------------------
  const form = $("#post-form");
  if (form) initPostForm(form);

  function initPostForm(form) {
    const list = $("#media-list");
    const input = $("#file-input");
    const drop = $("#dropzone");
    const progress = $("#upload-progress");
    const caption = $("#caption");
    const submit = $("#submit-btn");
    let pending = 0;

    const currentFormat = () => (form.querySelector('input[name="format"]:checked') || {}).value || "photo";
    const currentMode = () => (form.querySelector('input[name="mode"]:checked') || {}).value || "schedule";

    function refreshFormat() {
      const fmt = currentFormat();
      $$("[data-format-hint]").forEach((el) => { el.hidden = el.dataset.formatHint !== fmt; });
      $("#caption-box").hidden = fmt === "story";
      $("#share-feed").hidden = fmt !== "reel";
      input.multiple = fmt === "carousel";
      // I campi nascosti vengono anche disattivati: così non partono col form.
      const show = (el, on) => { el.hidden = !on; $$("input, textarea, select", el).forEach((i) => { i.disabled = !on; }); if (el.matches("input, textarea, select")) el.disabled = !on; };
      show($("#reel-box"), fmt === "reel");
      $$("[data-not-story]").forEach((el) => show(el, fmt !== "story"));
      $$("[data-story-only]").forEach((el) => { el.hidden = fmt !== "story"; });
      refreshCover();
      $$(".media-item", list).forEach(renderTags);
    }
    function refreshMode() {
      const when = $("#when-fields");
      const mode = currentMode();
      when.classList.toggle("disabled", mode === "now");
      $$("input", when).forEach((i) => { i.disabled = mode === "now"; i.required = mode === "schedule"; });
      if (!form.dataset.isEdit) submit.textContent = { now: "Pubblica ora", draft: "Salva bozza", schedule: "Programma" }[mode];
    }
    function refreshCaption() {
      const text = caption.value;
      const tags = (text.match(/(^|\s)#[^\s#]+/g) || []).length;
      $("#cap-len").textContent = text.length;
      $("#cap-tags").textContent = tags;
      $(".counter").classList.toggle("over", text.length > 2200 || tags > 30);
    }
    function ids() { return $$('input[name="media_ids"]', list).map((i) => i.value); }

    function setMessages(li, problems, warnings) {
      const box = $(".media-msg", li);
      box.textContent = "";
      (problems || []).forEach((p) => { const s = document.createElement("span"); s.className = "e"; s.textContent = p; box.appendChild(s); });
      (warnings || []).forEach((w) => { const s = document.createElement("span"); s.className = "w"; s.textContent = w; box.appendChild(s); });
      li.classList.toggle("bad", (problems || []).length > 0);
      const old = $(".crop-btn", li);
      if (old) old.remove();
      const ratioProblem = li.dataset.ratioProblem === "1" || (problems || []).some((p) => p.startsWith("Proporzioni"));
      if (ratioProblem && li.dataset.kind === "image") {
        const b = document.createElement("button");
        b.type = "button"; b.className = "icon-btn crop-btn"; b.dataset.crop = "";
        b.textContent = "✂"; b.title = "Ritaglia al formato ammesso"; b.setAttribute("aria-label", "Ritaglia al formato ammesso");
        const actions = $(".media-actions", li);
        if (actions) actions.prepend(b);
      }
    }

    function addItem(m) {
      const li = document.createElement("li");
      li.className = "media-item";
      li.dataset.id = m.id;
      li.dataset.kind = m.kind;
      li.dataset.url = m.url;
      if (m.ratio_problem) li.dataset.ratioProblem = "1";
      const hidden = document.createElement("input");
      hidden.type = "hidden"; hidden.name = "media_ids"; hidden.value = m.id;
      const tagsHidden = document.createElement("input");
      tagsHidden.type = "hidden"; tagsHidden.name = "item_tags"; tagsHidden.value = "[]";
      const altHidden = document.createElement("input");
      altHidden.type = "hidden"; altHidden.name = "alt_texts"; altHidden.value = "";
      const preview = document.createElement(m.kind === "video" ? "video" : "img");
      preview.src = m.url;
      if (m.kind === "video") { preview.muted = true; preview.playsInline = true; preview.preload = "metadata"; } else { preview.alt = ""; }
      const meta = document.createElement("span"); meta.className = "media-meta";
      const name = document.createElement("span"); name.className = "media-name"; name.textContent = m.name;
      const dims = document.createElement("span"); dims.className = "muted small";
      dims.textContent = `${m.width || "?"}×${m.height || "?"}` + (m.duration_s ? ` · ${m.duration_s.toFixed(1)} s` : "") + (m.converted ? " · convertita in JPEG" : "");
      const msg = document.createElement("span"); msg.className = "media-msg";
      meta.append(name, dims, msg);
      const actions = document.createElement("span"); actions.className = "media-actions";
      [["↑", "-1", "Sposta su"], ["↓", "1", "Sposta giù"]].forEach(([t, d, l]) => {
        const b = document.createElement("button"); b.type = "button"; b.className = "icon-btn"; b.dataset.move = d; b.textContent = t; b.setAttribute("aria-label", l); actions.appendChild(b);
      });
      const rm = document.createElement("button"); rm.type = "button"; rm.className = "icon-btn danger"; rm.dataset.remove = ""; rm.textContent = "✕"; rm.setAttribute("aria-label", "Rimuovi");
      actions.appendChild(rm);
      li.append(hidden, tagsHidden, altHidden, preview, meta, actions);
      list.appendChild(li);
      setMessages(li, m.problems, m.warnings);
      enhance(li);
    }

    // --- tag delle persone e testo alternativo, per ogni media -------------------------
    const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
    const readTags = (li) => { try { return JSON.parse($('input[name="item_tags"]', li).value || "[]"); } catch (_) { return []; } };
    const writeTags = (li, tags) => { $('input[name="item_tags"]', li).value = JSON.stringify(tags); renderTags(li); };
    const isImage = (li) => li.dataset.kind === "image";
    const needsPos = (li) => isImage(li) && currentFormat() !== "story";
    const canPos = (li) => isImage(li);

    function enhance(li) {
      if ($(".tag-panel", li)) return;
      const actions = $(".media-actions", li);
      const toggle = el("button", "icon-btn tag-toggle");
      toggle.type = "button"; toggle.dataset.tagsToggle = ""; toggle.setAttribute("aria-label", "Tag e testo alternativo"); toggle.setAttribute("aria-expanded", "false");
      actions.prepend(toggle);
      const panel = el("div", "tag-panel"); panel.hidden = true;
      if (isImage(li)) {
        const stage = el("div", "tag-stage");
        const img = el("img"); img.src = li.dataset.url; img.alt = "";
        stage.appendChild(img);
        stage.addEventListener("click", (e) => {
          if (e.target.closest(".tag-dot")) return;
          const r = img.getBoundingClientRect();
          const clamp = (v) => Math.min(1, Math.max(0, v));
          li._point = { x: +clamp((e.clientX - r.left) / r.width).toFixed(3), y: +clamp((e.clientY - r.top) / r.height).toFixed(3) };
          renderTags(li);
          $(".tag-user", panel).focus();
        });
        panel.appendChild(stage);
      }
      panel.appendChild(el("p", "hint tag-hint"));
      const row = el("div", "inline-form");
      const user = el("input", "tag-user"); user.type = "text"; user.placeholder = "@username"; user.autocapitalize = "none"; user.autocomplete = "off"; user.spellcheck = false;
      const add = el("button", "btn small", "Tagga"); add.type = "button";
      row.append(user, add);
      panel.append(row, el("p", "hint error-text tag-err"), el("ul", "tag-list"));
      const addTag = () => {
        const name = user.value.trim().replace(/^@+/, "");
        const err = $(".tag-err", panel);
        err.textContent = "";
        if (!/^[A-Za-z0-9._]{1,30}$/.test(name)) { err.textContent = "Username non valido"; return; }
        const tags = readTags(li);
        if (tags.some((t) => t.username.toLowerCase() === name.toLowerCase())) { err.textContent = `@${name} è già taggato`; return; }
        if (tags.length >= 20) { err.textContent = "Massimo 20 persone"; return; }
        const tag = { username: name };
        if (canPos(li) && li._point) Object.assign(tag, li._point);
        else if (needsPos(li)) Object.assign(tag, { x: 0.5, y: 0.5 });
        tags.push(tag); li._point = null; user.value = "";
        writeTags(li, tags);
      };
      add.addEventListener("click", addTag);
      user.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); addTag(); } });
      panel.addEventListener("click", (e) => {
        const rm = e.target.closest("[data-untag]");
        if (rm) writeTags(li, readTags(li).filter((t) => t.username !== rm.dataset.untag));
      });
      if (isImage(li)) {
        const altHidden = $('input[name="alt_texts"]', li);
        const lab = el("label", "field alt-field", "Testo alternativo ");
        lab.appendChild(el("span", "muted small", "(descrizione per chi usa lettori di schermo)"));
        const ta = el("textarea"); ta.rows = 2; ta.maxLength = 1000; ta.value = altHidden.value;
        ta.addEventListener("input", () => { altHidden.value = ta.value; });
        lab.appendChild(ta);
        panel.appendChild(lab);
      }
      li.appendChild(panel);
      renderTags(li);
    }

    function renderTags(li) {
      const panel = $(".tag-panel", li);
      if (!panel) return;
      const tags = readTags(li);
      const toggle = $(".tag-toggle", li);
      toggle.textContent = tags.length ? `🏷${tags.length}` : "🏷";
      const fmt = currentFormat();
      $(".tag-hint", panel).textContent = !isImage(li)
        ? "Nei video si taggano solo gli username, senza posizione."
        : fmt === "story"
          ? "Tocca la foto per posizionare il tag (facoltativo), poi scrivi lo username."
          : "Tocca la foto nel punto della persona, poi scrivi lo username.";
      const altField = $(".alt-field", panel);
      if (altField) altField.hidden = fmt === "story";
      const stage = $(".tag-stage", panel);
      if (stage) {
        $$(".tag-dot", stage).forEach((d) => d.remove());
        const dots = tags.filter((t) => t.x !== undefined).map((t) => ({ ...t, label: "@" + t.username }));
        if (li._point) dots.push({ ...li._point, label: "+", pending: true });
        dots.forEach((t) => {
          const d = el("span", "tag-dot" + (t.pending ? " pending" : ""), t.label);
          d.style.left = `${t.x * 100}%`; d.style.top = `${t.y * 100}%`;
          stage.appendChild(d);
        });
      }
      const ul = $(".tag-list", panel);
      ul.textContent = "";
      tags.forEach((t) => {
        const item = el("li", "chip", "@" + t.username + " ");
        const rm = el("button", "chip-x", "✕"); rm.type = "button"; rm.dataset.untag = t.username; rm.setAttribute("aria-label", `Togli @${t.username}`);
        item.appendChild(rm);
        ul.appendChild(item);
      });
    }
    $$(".media-item", list).forEach(enhance);

    // --- copertina del reel ---------------------------------------------------------------
    const coverId = $("#cover-id");
    const coverPrev = $("#cover-preview");
    const coverClear = $("#cover-clear");
    const coverMsg = $("#cover-msg");
    function refreshCover() {
      const has = !!(coverId && coverId.value);
      if (coverPrev) coverPrev.hidden = !has;
      if (coverClear) coverClear.hidden = !has;
      const thumb = $("#thumb-field");
      if (thumb) { thumb.hidden = has; $("input", thumb).disabled = has || currentFormat() !== "reel"; }
    }
    if (coverClear) coverClear.addEventListener("click", () => { coverId.value = ""; coverPrev.removeAttribute("src"); refreshCover(); });
    const coverInput = $("#cover-input");
    if (coverInput) coverInput.addEventListener("change", () => {
      const file = coverInput.files[0];
      coverInput.value = "";
      if (!file) return;
      coverMsg.textContent = `${file.name}: caricamento…`;
      pending += 1; submit.disabled = true;
      const data = new FormData();
      data.append("file", file);
      fetch("/uploads", { method: "POST", body: data, headers: { "X-CSRF-Token": csrf(), Accept: "application/json" } })
        .then(async (r) => {
          const body = await r.json().catch(() => ({}));
          if (r.status === 401) { window.location.href = "/login"; return; }
          if (!r.ok) { coverMsg.textContent = body.error || `Caricamento non riuscito (${r.status})`; return; }
          if (body.kind !== "image") { coverMsg.textContent = "La copertina deve essere una foto"; return; }
          coverId.value = body.id; coverPrev.src = body.url;
          coverMsg.textContent = "Copertina pronta.";
          refreshCover();
        })
        .catch(() => { coverMsg.textContent = "Connessione interrotta"; })
        .finally(() => { pending -= 1; if (pending === 0) submit.disabled = false; });
    });

    list.addEventListener("click", (e) => {
      const li = e.target.closest(".media-item");
      if (!li) return;
      if (e.target.closest("[data-remove]")) { li.remove(); return; }
      const tg = e.target.closest("[data-tags-toggle]");
      if (tg) {
        const panel = $(".tag-panel", li);
        panel.hidden = !panel.hidden;
        tg.setAttribute("aria-expanded", String(!panel.hidden));
        return;
      }
      const mv = e.target.closest("[data-move]");
      if (mv) {
        if (mv.dataset.move === "-1" && li.previousElementSibling) list.insertBefore(li, li.previousElementSibling);
        if (mv.dataset.move === "1" && li.nextElementSibling) list.insertBefore(li.nextElementSibling, li);
        return;
      }
      const cr = e.target.closest("[data-crop]");
      if (cr) {
        const data = new FormData();
        data.append("format", currentFormat());
        cr.disabled = true;
        fetch(`/uploads/${li.dataset.id}/crop`, { method: "POST", body: data, headers: { "X-CSRF-Token": csrf(), Accept: "application/json" } })
          .then(async (r) => {
            const body = await r.json().catch(() => ({}));
            if (!r.ok) { setMessages(li, [body.error || `Ritaglio non riuscito (${r.status})`], []); return; }
            li.dataset.id = body.id; li.dataset.url = body.url; delete li.dataset.ratioProblem;
            $('input[name="media_ids"]', li).value = body.id;
            const prev = $("img,video", li); if (prev) prev.src = body.url + "?t=" + Date.now();
            const dims = $(".muted.small", li); if (dims) dims.textContent = `${body.width || "?"}×${body.height || "?"}`;
            setMessages(li, body.problems, body.warnings);
          })
          .catch(() => setMessages(li, ["Connessione interrotta"], []))
          .finally(() => { cr.disabled = false; });
      }
    });

    function upload(file) {
      const row = document.createElement("div");
      row.className = "upload";
      const label = document.createElement("span"); label.textContent = file.name;
      const bar = document.createElement("progress"); bar.max = 100; bar.value = 0;
      row.append(label, bar);
      progress.appendChild(row);
      pending += 1; submit.disabled = true;
      const data = new FormData();
      data.append("file", file);
      data.append("format", currentFormat());
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/uploads");
      xhr.setRequestHeader("X-CSRF-Token", csrf());
      xhr.setRequestHeader("Accept", "application/json");
      xhr.upload.onprogress = (ev) => { if (ev.lengthComputable) bar.value = Math.round((ev.loaded / ev.total) * 100); };
      xhr.upload.onload = () => { label.textContent = `${file.name} — elaborazione…`; bar.removeAttribute("value"); };
      const done = () => { pending -= 1; if (pending === 0) submit.disabled = false; };
      xhr.onload = () => {
        done();
        let body = {};
        try { body = JSON.parse(xhr.responseText); } catch (_) { /* risposta non JSON */ }
        if (xhr.status === 200) {
          row.remove();
          if (currentFormat() !== "carousel") $$(".media-item", list).forEach((li) => li.remove());
          addItem(body);
        } else if (xhr.status === 401) {
          window.location.href = "/login";
        } else {
          row.classList.add("err");
          bar.remove();
          label.textContent = `${file.name}: ${body.error || "caricamento non riuscito (" + xhr.status + ")"}`;
        }
      };
      xhr.onerror = () => { done(); row.classList.add("err"); bar.remove(); label.textContent = `${file.name}: connessione interrotta`; };
      xhr.send(data);
    }

    input.addEventListener("change", () => { Array.from(input.files).forEach(upload); input.value = ""; });
    ["dragenter", "dragover"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.add("over"); }));
    ["dragleave", "drop"].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
    drop.addEventListener("drop", (e) => Array.from(e.dataTransfer.files).forEach(upload));

    async function recheck() {
      const current = ids();
      if (!current.length) return;
      const r = await fetch(`/uploads/check?format=${encodeURIComponent(currentFormat())}&ids=${current.join(",")}`, { headers: { Accept: "application/json" } });
      if (!r.ok) return;
      const body = await r.json();
      body.items.forEach((m) => { const li = list.querySelector(`.media-item[data-id="${m.id}"]`); if (li) setMessages(li, m.problems, m.warnings); });
    }

    form.addEventListener("change", (e) => {
      if (e.target.name === "format") { refreshFormat(); recheck(); }
      if (e.target.name === "mode") refreshMode();
    });
    caption.addEventListener("input", refreshCaption);
    form.addEventListener("submit", (e) => { if (pending > 0) e.preventDefault(); else submit.disabled = true; });
    if (form.action.match(/\/posts\/\d+$/)) form.dataset.isEdit = "1";
    refreshFormat(); refreshMode(); refreshCaption(); recheck();
  }

  // --- notifiche push ---------------------------------------------------------------------
  const pushCard = $("#push-card");
  if (pushCard && pushCard.dataset.pushEnabled === "true") initPush();

  function b64ToBytes(b64) {
    const pad = "=".repeat((4 - (b64.length % 4)) % 4);
    const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }
  async function postJSON(url, body) {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json", "X-CSRF-Token": csrf() }, body: JSON.stringify(body || {}) });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  }

  async function initPush() {
    const state = $("#push-state"), on = $("#push-on"), off = $("#push-off"), test = $("#push-test");
    const standalone = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone;
    const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent);
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      state.textContent = "Questo browser non supporta le notifiche push.";
      if (isIOS && !standalone) $("#push-ios-hint").hidden = false;
      return;
    }
    const reg = await navigator.serviceWorker.ready;
    async function render() {
      const sub = await reg.pushManager.getSubscription();
      const denied = Notification.permission === "denied";
      state.textContent = denied ? "Notifiche bloccate: riattivale dalle impostazioni del browser." : sub ? "Attive su questo dispositivo." : "Non attive su questo dispositivo.";
      on.hidden = !!sub || denied; off.hidden = !sub; test.hidden = !sub;
    }
    on.addEventListener("click", async () => {
      on.disabled = true;
      try {
        const perm = await Notification.requestPermission();
        if (perm !== "granted") { await render(); return; }
        const key = $('meta[name="vapid-key"]').content;
        const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) });
        await postJSON("/push/subscribe", sub.toJSON());
      } catch (err) { state.textContent = `Attivazione non riuscita: ${err.message}`; }
      on.disabled = false;
      await render();
    });
    off.addEventListener("click", async () => {
      const sub = await reg.pushManager.getSubscription();
      if (sub) { await postJSON("/push/unsubscribe", { endpoint: sub.endpoint }).catch(() => {}); await sub.unsubscribe(); }
      await render();
    });
    test.addEventListener("click", async () => {
      test.disabled = true;
      try { await postJSON("/push/test"); state.textContent = "Notifica di prova inviata."; } catch (err) { state.textContent = `Invio non riuscito: ${err.message}`; }
      test.disabled = false;
    });
    await render();
  }
})();
