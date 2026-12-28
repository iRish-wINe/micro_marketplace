/* ==========================================================================
   BIZHUB ADMIN DESK — client engine
   Shared by the marketplace (index.html) and the admin dashboard (admin.html).
   Expects window.ADMIN_DESK_CONFIG = { csrf, isAdmin, username, role,
   showPill, launcher }.
   ========================================================================== */
(function () {
  "use strict";

  var cfg = window.ADMIN_DESK_CONFIG || {};
  if (cfg.enabled === false) return;

  var API = {
    status: "/api/admin-desk/status",
    messages: "/api/admin-desk/messages",
    people: "/api/admin-desk/people",
    send: "/api/admin-desk/send",
    typing: "/api/admin-desk/typing",
    read: "/api/admin-desk/read",
    heartbeat: "/api/admin-desk/heartbeat"
  };

  var MAX_FILE = 10 * 1024 * 1024;
  var MAX_VOICE_SECONDS = 60;
  // The pill stays for five seconds, steps away, then returns — until the desk
  // is opened or the admin goes offline. The soft chime rings with each
  // appearance, so the cycle is the chime cadence: once every 45 seconds.
  var PILL_VISIBLE_MS = 5000;
  var PILL_CYCLE_MS = 45000;

  var state = {
    csrf: cfg.csrf || "",
    isAdmin: !!cfg.isAdmin,
    identity: { username: cfg.username || "", role: cfg.role || "" },
    adminOnline: false,
    unread: 0,
    lastId: 0,
    rendered: {},
    threadGeneration: 0,
    open: false,
    replyTarget: null,
    privateReply: false,
    recipient: "__room__",
    peopleLoaded: false,
    pendingFile: null,
    voiceBlob: null,
    voiceUrl: "",
    recorder: null,
    recStream: null,
    recChunks: [],
    recTimer: null,
    recSeconds: 0,
    discardRecording: false,
    typingSentAt: 0,
    statusTimer: null,
    msgTimer: null,
    typingTimer: null,
    pillTimer: null,
    pillHideTimer: null,
    toastTimer: null,
    sending: false,
    lastToastId: 0,
    pillRemoved: false,
    adminOnlineKnown: false,
    audioCtx: null,
    audioUnlocked: false
  };

  var ui = {};

  var PILL_HIDDEN_KEY = "bhAdminDeskPillHidden";
  var REMOVE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M4 7h16"/><path d="M9.5 7V5.2A1.2 1.2 0 0 1 10.7 4h2.6a1.2 1.2 0 0 1 1.2 1.2V7"/><path d="M6.4 7l.8 11.1A1.9 1.9 0 0 0 9.1 20h5.8a1.9 1.9 0 0 0 1.9-1.9L17.6 7"/><path d="M10.2 11v5.2M13.8 11v5.2"/></svg>';

  /* ----------------------------- helpers ----------------------------- */

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function apiFetch(url, options) {
    options = options || {};
    options.headers = options.headers || {};
    options.headers["X-CSRF-Token"] = state.csrf;
    options.headers["X-Requested-With"] = "XMLHttpRequest";
    options.headers["Accept"] = "application/json";
    options.credentials = "same-origin";
    return fetch(url, options).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok || data.success === false) {
          throw new Error(data.error || "Something went wrong. Please try again.");
        }
        return data;
      });
    });
  }

  function formatBytes(bytes) {
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return Math.round(bytes / 1024) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function positionFloating() {
    var header = document.querySelector(".bh-global-header");
    var bottom = header ? header.getBoundingClientRect().bottom : 72;
    if (ui.pill) ui.pill.style.top = Math.max(8, bottom + 8) + "px";
    if (ui.toast) ui.toast.style.top = Math.max(8, bottom + 12) + "px";
  }

  /* ------------------------- pill lifecycle ------------------------- */

  function injectPillStyles() {
    if (document.getElementById("ad-pill-lifecycle-css")) return;
    var style = document.createElement("style");
    style.id = "ad-pill-lifecycle-css";
    style.textContent = [
      ".ad-pill,.ad-launcher{-webkit-user-select:none;user-select:none;-webkit-touch-callout:none;touch-action:manipulation}",
      ".ad-launcher{position:relative}",
      ".ad-pill{position:fixed;right:14px;z-index:99990;display:inline-flex;align-items:center;gap:8px;max-width:calc(100vw - 28px);padding:9px 14px;border-radius:999px;border:1px solid rgba(255,255,255,.22);background:linear-gradient(135deg,#0B192C,#12304A);color:#fff;font:inherit;font-size:12.5px;font-weight:800;letter-spacing:.01em;box-shadow:0 12px 30px rgba(2,6,23,.35);cursor:pointer;opacity:0;transform:translateY(8px);transition:opacity .28s ease,transform .28s ease}",
      ".ad-pill.is-visible{opacity:1;transform:translateY(0)}",
      ".ad-pill-dot{width:8px;height:8px;flex:0 0 8px;border-radius:50%;background:#22C55E;box-shadow:0 0 0 3px rgba(34,197,94,.22)}",
      ".ad-pill-text{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}",
      ".ad-pill-badge{min-width:18px;height:18px;padding:0 5px;border-radius:999px;background:#F6C75E;color:#3A2600;font-size:10px;font-weight:900;display:inline-flex;align-items:center;justify-content:center}",
      ".ad-pill-badge[hidden]{display:none}",
      "@media(max-width:420px){.ad-pill{right:10px;left:10px;justify-content:center;font-size:12px;padding:10px 12px;gap:7px}.ad-pill-text{white-space:normal;text-align:center;line-height:1.25}}",
      ".ad-pill.is-armed,.ad-launcher.is-armed{opacity:.34!important}",
      ".ad-remove-btn{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%) scale(.86);display:inline-flex;align-items:center;gap:4px;padding:5px 9px;border:1px solid rgba(255,255,255,.55);border-radius:999px;background:rgba(15,23,42,.94);color:#fff;font:inherit;font-size:9.5px;font-weight:800;letter-spacing:.02em;white-space:nowrap;cursor:pointer;opacity:0;pointer-events:none;z-index:6;box-shadow:0 6px 18px rgba(2,6,23,.35);transition:opacity .16s ease,transform .16s ease}",
      ".ad-remove-btn svg{width:13px;height:13px;display:block}",
      ".is-armed>.ad-remove-btn{opacity:1;pointer-events:auto;transform:translate(-50%,-50%) scale(1)}",
      ".ad-pill-removed{display:none!important}",
      ".ad-pill-hidden{opacity:0!important;visibility:hidden!important;pointer-events:none!important;transform:translateY(8px)!important}"
    ].join("");
    document.head.appendChild(style);
  }

  function pillNodes() {
    return [ui.pill, ui.launcher].filter(Boolean);
  }

  function syncRestoreRow() {
    var row = document.getElementById("bhAdkRestoreSection");
    if (!row) return;
    row.hidden = !state.pillRemoved;
  }

  function setPillRemoved(removed) {
    state.pillRemoved = !!removed;
    try {
      if (state.pillRemoved) localStorage.setItem(PILL_HIDDEN_KEY, "1");
      else localStorage.removeItem(PILL_HIDDEN_KEY);
    } catch (e) {}
    pillNodes().forEach(function (node) {
      node.classList.toggle("ad-pill-removed", state.pillRemoved);
      node.classList.remove("is-armed");
    });
    syncRestoreRow();
    if (!state.pillRemoved) syncFloatingVisibility();
  }

  function restorePill() {
    setPillRemoved(false);
    if (state.adminOnline) showPill();
  }

  function attachRemoveControl(node) {
    if (!node || node.dataset.adkRemove === "1") return;
    node.dataset.adkRemove = "1";
    var btn = document.createElement("span");
    btn.className = "ad-remove-btn";
    btn.setAttribute("role", "button");
    btn.setAttribute("tabindex", "0");
    btn.setAttribute("aria-label", "Remove the Admin Desk button from the screen");
    btn.innerHTML = REMOVE_ICON + "<span>Remove</span>";
    btn.addEventListener("click", function (event) {
      event.preventDefault();
      event.stopPropagation();
      setPillRemoved(true);
    });
    btn.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      event.stopPropagation();
      setPillRemoved(true);
    });
    node.appendChild(btn);

    var timer = null;
    var startX = 0;
    var startY = 0;
    function clear() {
      if (timer) { clearTimeout(timer); timer = null; }
    }
    // A long press must arm the delete control, never the browser's
    // copy/select callout.
    node.addEventListener("contextmenu", function (event) { event.preventDefault(); });
    node.addEventListener("selectstart", function (event) { event.preventDefault(); });
    node.addEventListener("pointerdown", function (event) {
      if (event.target.closest(".ad-remove-btn")) return;
      startX = event.clientX;
      startY = event.clientY;
      clear();
      timer = setTimeout(function () {
        node.classList.add("is-armed");
      }, 520);
    }, { passive: true });
    node.addEventListener("pointermove", function (event) {
      if (!timer) return;
      if (Math.abs(event.clientX - startX) > 12 || Math.abs(event.clientY - startY) > 12) clear();
    }, { passive: true });
    ["pointerup", "pointercancel"].forEach(function (name) {
      node.addEventListener(name, clear, { passive: true });
    });
    node.addEventListener("pointerleave", function (event) {
      if (event.pointerType === "mouse") clear();
    }, { passive: true });
    // A long press must never also open the desk.
    node.addEventListener("click", function (event) {
      if (event.target.closest(".ad-remove-btn")) return;
      if (!node.classList.contains("is-armed")) return;
      event.preventDefault();
      event.stopPropagation();
      node.classList.remove("is-armed");
    }, true);
    document.addEventListener("pointerdown", function (event) {
      if (!node.contains(event.target)) node.classList.remove("is-armed");
    }, { passive: true });
  }

  function aiBoxOpen() {
    var panel = document.getElementById("bizhubAiSupportPanel");
    if (panel) {
      var cs = getComputedStyle(panel);
      if (cs.display !== "none" && cs.visibility !== "hidden" && parseFloat(cs.opacity || "1") > 0.05) return true;
    }
    var toggle = document.getElementById("bizhubAiSupportToggle");
    if (toggle && toggle.getAttribute("aria-expanded") === "true") return true;
    var active = document.activeElement;
    return !!(active && active.closest && active.closest("#bizhubAiSupport"));
  }

  function sparkViewerOpen() {
    var viewer = document.getElementById("sparkViewer");
    if (!viewer || viewer.hidden) return false;
    var cs = getComputedStyle(viewer);
    return cs.display !== "none" && cs.visibility !== "hidden";
  }

  // The desk tab steps aside while its own box, the BizHub AI box or a Spark
  // is open, so it never sits on top of the content being read.
  function syncFloatingVisibility() {
    var hide = state.open || aiBoxOpen() || sparkViewerOpen();
    pillNodes().forEach(function (node) {
      node.classList.toggle("ad-pill-hidden", hide);
      node.setAttribute("aria-hidden", hide ? "true" : "false");
    });
  }

  function unlockAudio() {
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!state.audioCtx) state.audioCtx = new Ctx();
      if (state.audioCtx.state === "suspended" && state.audioCtx.resume) {
        state.audioCtx.resume().catch(function () {});
      }
      state.audioUnlocked = true;
    } catch (e) {}
  }

  function playAdminOnlineChime() {
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!state.audioCtx) state.audioCtx = new Ctx();
      var ctx = state.audioCtx;
      if (ctx.state === "suspended" && ctx.resume) ctx.resume().catch(function () {});
      // Browsers block audio until the first gesture; stay silent rather than
      // queue a chime that would ring late.
      if (!state.audioUnlocked && ctx.state !== "running") return;
      var now = ctx.currentTime;
      [880, 1174.66].forEach(function (freq, index) {
        var osc = ctx.createOscillator();
        var gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        var start = now + index * 0.16;
        gain.gain.setValueAtTime(0.0001, start);
        gain.gain.exponentialRampToValueAtTime(0.075, start + 0.04);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.42);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.46);
      });
    } catch (e) {}
  }

  /* ----------------------------- build UI ----------------------------- */

  function buildUi() {
    if (cfg.showPill !== false) {
      var pill = el("button", "ad-pill");
      pill.type = "button";
      pill.setAttribute("aria-live", "polite");
      pill.setAttribute("aria-label", "BizHub Admin is online. Open the Admin Desk chat.");
      pill.hidden = true;
      pill.appendChild(el("span", "ad-pill-dot"));
      pill.appendChild(el("span", "ad-pill-text", "BizHub Admin is online"));
      var pillBadge = el("span", "ad-pill-badge", "0");
      pillBadge.hidden = true;
      pill.appendChild(pillBadge);
      document.body.appendChild(pill);
      ui.pill = pill;
      ui.pillBadge = pillBadge;
      attachRemoveControl(pill);
    }

    var overlay = el("div", "ad-overlay");
    overlay.hidden = true;
    overlay.innerHTML = [
      '<div class="ad-modal" role="dialog" aria-modal="true" aria-labelledby="adTitle">',
      '  <header class="ad-head">',
      '    <div class="ad-head-main">',
      '      <span class="ad-head-icon" aria-hidden="true">💬</span>',
      '      <div>',
      '        <h2 id="adTitle">Admin Desk</h2>',
      '        <p class="ad-head-sub"><span class="ad-dot" id="adHeadDot"></span><span id="adHeadStatus">Connecting…</span></p>',
      '      </div>',
      '    </div>',
      '    <button type="button" class="ad-close" id="adClose" aria-label="Close chat">×</button>',
      '  </header>',
      '  <div class="ad-notice" id="adNotice"></div>',
      '  <div class="ad-stream" id="adStream" aria-live="polite"></div>',
      '  <div class="ad-typing" id="adTyping" hidden></div>',
      '  <div class="ad-admin-bar" id="adAdminBar" hidden>',
      '    <label class="ad-switch"><input type="checkbox" id="adPrivateToggle"><span>Reply privately</span></label>',
      '    <span class="ad-reply-chip" id="adReplyChip" hidden></span>',
      '  </div>',
      '  <div class="ad-user-bar" id="adUserBar" hidden>',
      '    <label for="adRecipient">Conversation</label>',
      '    <select id="adRecipient" aria-label="Choose a conversation"><option value="__room__">Public room</option><option value="__admin__">BizHub Admin — private</option></select>',
      '  </div>',
      '  <div class="ad-attach-preview" id="adAttachPreview" hidden>',
      '    <span class="ad-file-name" id="adAttachName"></span>',
      '    <button type="button" class="ad-chip-x" id="adAttachClear">Remove</button>',
      '  </div>',
      '  <div class="ad-recording" id="adRecording" hidden>',
      '    <span class="ad-rec-dot"></span><span>Recording</span>',
      '    <span class="ad-rec-time" id="adRecTime">0:00</span>',
      '    <button type="button" class="ad-chip-x" id="adRecStop">Stop</button>',
      '  </div>',
      '  <div class="ad-voice-preview" id="adVoicePreview" hidden>',
      '    <audio id="adVoiceAudio" controls></audio>',
      '    <button type="button" class="ad-chip-x" id="adVoiceClear">Discard</button>',
      '  </div>',
      '  <form class="ad-composer" id="adForm">',
      '    <textarea id="adInput" rows="1" maxlength="2000" placeholder="Message the admin…"></textarea>',
      '    <div class="ad-tools">',
      '      <button type="button" class="ad-tool" id="adAttachBtn" title="Attach a file" aria-label="Attach a file">📎</button>',
      '      <button type="button" class="ad-tool" id="adMicBtn" title="Record a voice note" aria-label="Record a voice note">🎙️</button>',
      '      <button type="submit" class="ad-send" id="adSendBtn">Send</button>',
      '    </div>',
      '    <input type="file" id="adFileInput" hidden accept=".png,.jpg,.jpeg,.webp,.gif,.mp4,.webm,.mov,.mp3,.wav,.ogg,.m4a,.pdf,.doc,.docx,.xls,.xlsx,.csv,.txt">',
      '  </form>',
      '</div>'
    ].join("");
    document.body.appendChild(overlay);

    ui.overlay = overlay;
    ui.modal = overlay.querySelector(".ad-modal");
    ui.close = overlay.querySelector("#adClose");
    ui.notice = overlay.querySelector("#adNotice");
    ui.stream = overlay.querySelector("#adStream");
    ui.typing = overlay.querySelector("#adTyping");
    ui.adminBar = overlay.querySelector("#adAdminBar");
    ui.privateToggle = overlay.querySelector("#adPrivateToggle");
    ui.replyChip = overlay.querySelector("#adReplyChip");
    ui.userBar = overlay.querySelector("#adUserBar");
    ui.recipientSelect = overlay.querySelector("#adRecipient");
    ui.attachPreview = overlay.querySelector("#adAttachPreview");
    ui.attachName = overlay.querySelector("#adAttachName");
    ui.attachClear = overlay.querySelector("#adAttachClear");
    ui.recording = overlay.querySelector("#adRecording");
    ui.recTime = overlay.querySelector("#adRecTime");
    ui.recStop = overlay.querySelector("#adRecStop");
    ui.voicePreview = overlay.querySelector("#adVoicePreview");
    ui.voiceAudio = overlay.querySelector("#adVoiceAudio");
    ui.voiceClear = overlay.querySelector("#adVoiceClear");
    ui.form = overlay.querySelector("#adForm");
    ui.input = overlay.querySelector("#adInput");
    ui.attachBtn = overlay.querySelector("#adAttachBtn");
    ui.micBtn = overlay.querySelector("#adMicBtn");
    ui.sendBtn = overlay.querySelector("#adSendBtn");
    ui.fileInput = overlay.querySelector("#adFileInput");
    ui.headDot = overlay.querySelector("#adHeadDot");
    ui.headStatus = overlay.querySelector("#adHeadStatus");

    var toast = el("div", "ad-toast");
    toast.hidden = true;
    toast.setAttribute("role", "status");
    toast.innerHTML = [
      '<span class="ad-toast-icon" aria-hidden="true">💬</span>',
      '<div class="ad-toast-body">',
      '  <p class="ad-toast-title" id="adToastTitle"></p>',
      '  <p class="ad-toast-text" id="adToastText"></p>',
      '</div>',
      '<button type="button" class="ad-toast-close" aria-label="Dismiss">×</button>'
    ].join("");
    document.body.appendChild(toast);
    ui.toast = toast;
    ui.toastTitle = toast.querySelector("#adToastTitle");
    ui.toastText = toast.querySelector("#adToastText");

    if (cfg.launcher) {
      var launcher = el("button", "ad-launcher");
      launcher.type = "button";
      launcher.setAttribute("aria-label", "Open the Admin Desk");
      launcher.innerHTML = '<span aria-hidden="true">💬</span><span>Admin Desk</span><span class="ad-launcher-badge" hidden>0</span>';
      document.body.appendChild(launcher);
      ui.launcher = launcher;
      ui.launcherBadge = launcher.querySelector(".ad-launcher-badge");
      attachRemoveControl(launcher);
    }
  }

  /* ----------------------------- presence ----------------------------- */

  function updateHeadStatus() {
    if (!ui.headStatus) return;
    ui.headStatus.textContent = state.recipient !== "__room__" && !state.isAdmin
      ? "Private conversation — messages are saved"
      : state.adminOnline
        ? "Admin is online"
        : "Admin is offline — messages are queued";
    ui.headDot.classList.toggle("is-online", state.adminOnline);
  }

  function showPill() {
    if (!ui.pill || !state.adminOnline || state.pillRemoved) return;
    var wasVisible = !ui.pill.hidden && ui.pill.classList.contains("is-visible");
    positionFloating();
    ui.pill.hidden = false;
    requestAnimationFrame(function () {
      ui.pill.classList.add("is-visible");
    });
    // The pill and the soft two-note chime arrive together, once per
    // appearance — never again while it is already on screen.
    if (!wasVisible) playAdminOnlineChime();
    clearTimeout(state.pillHideTimer);
    state.pillHideTimer = setTimeout(function () {
      if (state.unread > 0) return;
      hidePill();
    }, PILL_VISIBLE_MS);
  }

  function hidePill() {
    if (!ui.pill) return;
    ui.pill.classList.remove("is-visible");
    setTimeout(function () {
      if (!ui.pill.classList.contains("is-visible")) ui.pill.hidden = true;
    }, 320);
  }

  function startPillCycle() {
    stopPillCycle();
    showPill();
    state.pillTimer = setInterval(showPill, PILL_CYCLE_MS);
  }

  function stopPillCycle() {
    clearInterval(state.pillTimer);
    state.pillTimer = null;
    clearTimeout(state.pillHideTimer);
    hidePill();
  }

  function setAdminOnline(online) {
    if (online === state.adminOnline) return;
    state.adminOnline = online;
    state.adminOnlineKnown = true;
    updateHeadStatus();
    if (online) {
      // startPillCycle rings the chime with the first appearance.
      startPillCycle();
    } else {
      stopPillCycle();
    }
  }

  function setUnread(count) {
    state.unread = count;
    var label = count > 99 ? "99+" : String(count);
    if (ui.pillBadge) {
      ui.pillBadge.textContent = label;
      ui.pillBadge.hidden = count <= 0;
    }
    if (ui.launcherBadge) {
      ui.launcherBadge.textContent = label;
      ui.launcherBadge.hidden = count <= 0;
    }
    if (count > 0 && state.adminOnline) showPill();
  }

  /* ----------------------------- toast ----------------------------- */

  function showToastText(title, text, action) {
    if (!ui.toast) return;
    ui.toast.dataset.action = action || "none";
    ui.toastTitle.textContent = title;
    ui.toastText.textContent = text;
    ui.toast.hidden = false;
    positionFloating();
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(function () {
      ui.toast.hidden = true;
    }, 8000);
  }

  function showMessageToast(message) {
    var preview = message.body
      ? message.body
      : message.media_type === "audio"
        ? "Sent a voice note"
        : "Sent an attachment";
    showToastText(
      "New message from @" + message.username + " (" + message.role + ")",
      preview,
      "open"
    );
  }

  /* ----------------------------- polling ----------------------------- */

  var statusFailures = 0;
  var presenceOnly = false;

  function pollPresence() {
    fetch("/api/admin-desk/presence", {
      headers: { "Accept": "application/json" },
      credentials: "same-origin"
    }).then(function (res) {
      return res.ok ? res.json() : null;
    }).then(function (data) {
      if (data && typeof data.online !== "undefined") setAdminOnline(!!data.online);
    }).catch(function () {});
  }

  function pollStatus() {
    if (document.visibilityState === "hidden") return;
    if (presenceOnly) { pollPresence(); return; }
    apiFetch(API.status).then(function (data) {
      statusFailures = 0;
      if (data.csrf_token) state.csrf = data.csrf_token;
      if (data.identity) state.identity = data.identity;
      setAdminOnline(!!data.admin_online);
      setUnread(parseInt(data.unread, 10) || 0);
      if (state.isAdmin && data.latest && data.latest.id > state.lastToastId) {
        state.lastToastId = data.latest.id;
        try {
          sessionStorage.setItem("bizhub_ad_toast_last", String(state.lastToastId));
        } catch (e) {}
        showMessageToast(data.latest);
      }
    }).catch(function () {
      statusFailures++;
      // Some deployments only expose the presence endpoint. Fall back to it
      // instead of retrying a 404 every few seconds.
      if (statusFailures >= 2) presenceOnly = true;
      pollPresence();
    });
  }

  function heartbeat() {
    if (!state.isAdmin) return;
    apiFetch(API.heartbeat, { method: "POST" }).catch(function () {});
  }

  /* ----------------------------- messages ----------------------------- */

  function isNearBottom() {
    return ui.stream.scrollHeight - ui.stream.scrollTop - ui.stream.clientHeight < 90;
  }

  function scrollToBottom() {
    ui.stream.scrollTop = ui.stream.scrollHeight;
  }

  function renderEmpty() {
    var box = el("div", "ad-empty");
    box.appendChild(el("strong", null, "No messages yet"));
    box.appendChild(document.createTextNode(
      state.isAdmin
        ? "When someone writes to the Admin Desk it will appear here."
        : "Say hello — the admin will reply here."
    ));
    ui.stream.appendChild(box);
  }

  function buildMedia(message) {
    var wrap = el("div", "ad-media");
    if (message.media_type === "image") {
      var img = document.createElement("img");
      img.src = message.media_url;
      img.alt = message.media_name || "Shared image";
      img.loading = "lazy";
      img.addEventListener("click", function () {
        window.open(message.media_url, "_blank", "noopener");
      });
      wrap.appendChild(img);
    } else if (message.media_type === "video") {
      var video = document.createElement("video");
      video.src = message.media_url;
      video.controls = true;
      video.preload = "metadata";
      wrap.appendChild(video);
    } else if (message.media_type === "audio") {
      var audio = document.createElement("audio");
      audio.src = message.media_url;
      audio.controls = true;
      audio.preload = "metadata";
      wrap.appendChild(audio);
    } else {
      var link = document.createElement("a");
      link.className = "ad-file";
      link.href = message.media_url;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = "📄 " + (message.media_name || "Attachment");
      wrap.appendChild(link);
    }
    return wrap;
  }

  function buildMessage(message) {
    var row = el("div", "ad-msg");
    row.dataset.id = message.id;
    if (message.is_mine) row.classList.add("is-mine");
    if (message.is_admin) row.classList.add("is-admin");
    if (message.is_private) row.classList.add("is-private");

    var meta = el("div", "ad-msg-meta");
    meta.appendChild(el("span", "ad-msg-name", "@" + message.username));
    meta.appendChild(el("span", "ad-role ad-role-" + message.role, message.role));
    if (message.is_private) meta.appendChild(el("span", "ad-lock", "Private"));
    meta.appendChild(el("span", "ad-msg-time", message.time_label));
    row.appendChild(meta);

    if (message.reply_to_username) {
      row.appendChild(el("div", "ad-reply-ref", "↩ Replying to @" + message.reply_to_username));
    }

    var bubble = el("div", "ad-bubble");
    if (message.is_deleted) {
      bubble.classList.add("is-deleted");
      bubble.textContent = "This message was removed by the admin.";
    } else {
      if (message.body) bubble.appendChild(el("div", "ad-text", message.body));
      if (message.media_url) bubble.appendChild(buildMedia(message));
    }
    row.appendChild(bubble);

    if (state.isAdmin && !message.is_deleted) {
      var actions = el("div", "ad-msg-actions");
      var replyBtn = el("button", "ad-mini", "Reply");
      replyBtn.type = "button";
      replyBtn.addEventListener("click", function () { setReplyTarget(message); });
      actions.appendChild(replyBtn);
      var deleteBtn = el("button", "ad-mini ad-mini-danger", "Delete");
      deleteBtn.type = "button";
      deleteBtn.addEventListener("click", function () { deleteMessage(message.id); });
      actions.appendChild(deleteBtn);
      row.appendChild(actions);
    }
    return row;
  }

  function appendMessage(message) {
    if (state.rendered[message.id]) return;
    state.rendered[message.id] = true;
    if (message.id > state.lastId) state.lastId = message.id;
    var empty = ui.stream.querySelector(".ad-empty");
    if (empty) empty.remove();
    ui.stream.appendChild(buildMessage(message));
  }

  function loadHistory() {
    var generation = ++state.threadGeneration;
    ui.stream.innerHTML = "";
    state.rendered = {};
    state.lastId = 0;
    apiFetch(messagesUrl(0)).then(function (data) {
      if (generation !== state.threadGeneration) return;
      var list = data.messages || [];
      list.forEach(appendMessage);
      if (!list.length) renderEmpty();
      scrollToBottom();
      markRead();
    }).catch(function (err) {
      if (generation !== state.threadGeneration) return;
      ui.stream.innerHTML = "";
      var box = el("div", "ad-empty");
      box.appendChild(el("strong", null, "Could not load the room"));
      box.appendChild(document.createTextNode(err.message));
      ui.stream.appendChild(box);
    });
  }

  function messagesUrl(afterId) {
    var url = API.messages + "?after_id=" + afterId;
    if (!state.isAdmin && state.recipient !== "__room__") {
      url += "&with_username=" + encodeURIComponent(state.recipient);
    }
    return url;
  }

  function pollMessages() {
    if (!state.open || document.visibilityState === "hidden") return;
    var generation = state.threadGeneration;
    apiFetch(messagesUrl(state.lastId)).then(function (data) {
      if (generation !== state.threadGeneration) return;
      var list = data.messages || [];
      if (!list.length) return;
      var nearBottom = isNearBottom();
      list.forEach(appendMessage);
      if (nearBottom) scrollToBottom();
      markRead();
    }).catch(function () {});
  }

  function markRead() {
    if (!state.lastId) return;
    apiFetch(API.read, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ last_id: state.lastId })
    }).then(function () {
      setUnread(0);
    }).catch(function () {});
  }

  function deleteMessage(id) {
    if (!state.isAdmin) return;
    if (!window.confirm("Remove this message from the Admin Desk?")) return;
    apiFetch("/api/admin-desk/messages/" + id + "/delete", { method: "POST" })
      .then(function () {
        var node = ui.stream.querySelector('.ad-msg[data-id="' + id + '"]');
        if (!node) return;
        var bubble = node.querySelector(".ad-bubble");
        if (bubble) {
          bubble.className = "ad-bubble is-deleted";
          bubble.textContent = "This message was removed by the admin.";
        }
        var actions = node.querySelector(".ad-msg-actions");
        if (actions) actions.remove();
      })
      .catch(function (err) {
        showToastText("Could not delete", err.message);
      });
  }

  /* ----------------------------- typing ----------------------------- */

  function pingTyping() {
    if (!state.isAdmin && state.recipient !== "__room__") return;
    var now = Date.now();
    if (now - state.typingSentAt < 2500) return;
    state.typingSentAt = now;
    apiFetch(API.typing, { method: "POST" }).catch(function () {});
  }

  function pollTyping() {
    if (!state.open || document.visibilityState === "hidden") return;
    if (!state.isAdmin && state.recipient !== "__room__") {
      ui.typing.hidden = true;
      ui.typing.textContent = "";
      return;
    }
    var recipient = state.recipient;
    apiFetch(API.typing).then(function (data) {
      if (recipient !== state.recipient) return;
      var list = data.typing || [];
      if (!list.length) {
        ui.typing.hidden = true;
        ui.typing.textContent = "";
        return;
      }
      var labels = list.map(function (item) {
        return "@" + item.username + " (" + item.role + ")";
      });
      ui.typing.hidden = false;
      ui.typing.textContent = labels.join(", ") + (labels.length === 1 ? " is typing" : " are typing");
      var dots = el("span", "ad-typing-dots");
      ui.typing.appendChild(dots);
    }).catch(function () {});
  }

  /* ----------------------------- reply target ----------------------------- */

  function setReplyTarget(message) {
    state.replyTarget = {
      key: message.author_key,
      username: message.username,
      role: message.role
    };
    ui.replyChip.hidden = false;
    ui.replyChip.textContent = "";
    ui.replyChip.appendChild(el("span", null, "Replying to @" + message.username + " (" + message.role + ")"));
    var clear = el("button", null, "×");
    clear.type = "button";
    clear.setAttribute("aria-label", "Cancel reply");
    clear.addEventListener("click", clearReplyTarget);
    ui.replyChip.appendChild(clear);
    ui.input.focus();
  }

  function clearReplyTarget() {
    state.replyTarget = null;
    state.privateReply = false;
    ui.replyChip.hidden = true;
    ui.replyChip.textContent = "";
    ui.privateToggle.checked = false;
  }

  /* ----------------------------- attachments ----------------------------- */

  function clearAttachment() {
    state.pendingFile = null;
    ui.attachPreview.hidden = true;
    ui.attachName.textContent = "";
  }

  function onFilePicked(event) {
    var file = event.target.files && event.target.files[0];
    event.target.value = "";
    if (!file) return;
    if (file.size > MAX_FILE) {
      showToastText("File too large", "Attachments must be 10MB or smaller.");
      return;
    }
    var allowed = /\.(png|jpe?g|webp|gif|mp4|webm|mov|mp3|wav|ogg|m4a|pdf|docx?|xlsx?|csv|txt)$/i;
    if (!allowed.test(file.name)) {
      showToastText("Unsupported file", "Images, video, audio, PDF, Word, Excel, CSV and text files are supported.");
      return;
    }
    state.pendingFile = file;
    ui.attachName.textContent = file.name + " · " + formatBytes(file.size);
    ui.attachPreview.hidden = false;
  }

  /* ----------------------------- voice notes ----------------------------- */

  function releaseStream() {
    if (state.recStream) {
      state.recStream.getTracks().forEach(function (track) { track.stop(); });
      state.recStream = null;
    }
  }

  function clearVoice() {
    if (state.voiceUrl) URL.revokeObjectURL(state.voiceUrl);
    state.voiceUrl = "";
    state.voiceBlob = null;
    ui.voiceAudio.removeAttribute("src");
    ui.voicePreview.hidden = true;
  }

  function setVoiceBlob(blob, mime) {
    clearVoice();
    var ext = mime && mime.indexOf("mp4") >= 0 ? "m4a" : "webm";
    try {
      blob.name = "voice-note." + ext;
    } catch (e) {}
    state.voiceBlob = blob;
    state.voiceUrl = URL.createObjectURL(blob);
    ui.voiceAudio.src = state.voiceUrl;
    ui.voicePreview.hidden = false;
  }

  function startRecording() {
    if (state.recorder) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
      showToastText("Voice notes unavailable", "This browser cannot record audio. Try Chrome or Safari.");
      return;
    }
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      state.recStream = stream;
      var mime = "";
      if (MediaRecorder.isTypeSupported("audio/webm;codecs=opus")) mime = "audio/webm;codecs=opus";
      else if (MediaRecorder.isTypeSupported("audio/webm")) mime = "audio/webm";
      else if (MediaRecorder.isTypeSupported("audio/mp4")) mime = "audio/mp4";

      var recorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
      state.recorder = recorder;
      state.recChunks = [];
      state.discardRecording = false;

      recorder.addEventListener("dataavailable", function (event) {
        if (event.data && event.data.size) state.recChunks.push(event.data);
      });
      recorder.addEventListener("stop", function () {
        var type = recorder.mimeType || mime || "audio/webm";
        var blob = new Blob(state.recChunks, { type: type });
        state.recChunks = [];
        releaseStream();
        state.recorder = null;
        ui.recording.hidden = true;
        ui.micBtn.classList.remove("is-active");
        clearInterval(state.recTimer);
        if (!state.discardRecording && blob.size > 0) setVoiceBlob(blob, type);
        state.discardRecording = false;
      });

      recorder.start();
      ui.recording.hidden = false;
      ui.micBtn.classList.add("is-active");
      state.recSeconds = 0;
      ui.recTime.textContent = "0:00";
      state.recTimer = setInterval(function () {
        state.recSeconds += 1;
        var minutes = Math.floor(state.recSeconds / 60);
        var seconds = state.recSeconds % 60;
        ui.recTime.textContent = minutes + ":" + (seconds < 10 ? "0" : "") + seconds;
        if (state.recSeconds >= MAX_VOICE_SECONDS) stopRecording(false);
      }, 1000);
    }).catch(function () {
      showToastText("Microphone blocked", "Allow microphone access in your browser to record a voice note.");
    });
  }

  function stopRecording(discard) {
    clearInterval(state.recTimer);
    state.discardRecording = !!discard;
    if (state.recorder && state.recorder.state !== "inactive") {
      try { state.recorder.stop(); } catch (e) {}
    } else {
      releaseStream();
      ui.recording.hidden = true;
      ui.micBtn.classList.remove("is-active");
    }
  }

  /* ----------------------------- send ----------------------------- */

  function send() {
    if (state.sending) return;
    var body = ui.input.value.trim();
    if (!body && !state.pendingFile && !state.voiceBlob) return;
    if (state.privateReply && !state.replyTarget) {
      showToastText("Choose a recipient", "Tap Reply on the message you want to answer privately.");
      return;
    }

    var form = new FormData();
    form.append("body", body);
    form.append("csrf_token", state.csrf);
    if (!state.isAdmin && state.recipient !== "__room__") {
      form.append("recipient", state.recipient);
    } else if (state.replyTarget) {
      form.append("reply_to_key", state.replyTarget.key);
      form.append("reply_to_username", state.replyTarget.username);
    }
    if (state.privateReply) form.append("is_private", "1");
    if (state.pendingFile) form.append("media", state.pendingFile, state.pendingFile.name);
    if (state.voiceBlob) {
      form.append("media", state.voiceBlob, state.voiceBlob.name || "voice-note.webm");
      form.append("media_kind", "voice");
    }

    state.sending = true;
    ui.sendBtn.disabled = true;
    ui.sendBtn.textContent = "Sending…";

    apiFetch(API.send, { method: "POST", body: form }).then(function (data) {
      ui.input.value = "";
      ui.input.style.height = "auto";
      clearAttachment();
      clearVoice();
      clearReplyTarget();
      if (data.message) {
        appendMessage(data.message);
        scrollToBottom();
      }
      markRead();
    }).catch(function (err) {
      showToastText("Message not sent", err.message);
    }).then(function () {
      state.sending = false;
      ui.sendBtn.disabled = false;
      ui.sendBtn.textContent = "Send";
    });
  }

  /* ----------------------------- modal ----------------------------- */

  function openModal() {
    if (state.open) return;
    state.open = true;
    // Opening the desk ends the pill cycle until it is closed again.
    stopPillCycle();
    ui.overlay.hidden = false;
    document.body.style.overflow = "hidden";
    syncFloatingVisibility();
    ui.notice.textContent = state.isAdmin
      ? "You are the admin. Everyone sees public replies — tick “Reply privately” to answer one person only."
      : state.identity.username
        ? "Choose the public room or start a private conversation. Private messages are saved when someone is offline."
        : "Public room — everyone can see messages here. Sign in to start a private conversation.";
    ui.adminBar.hidden = !state.isAdmin;
    ui.userBar.hidden = state.isAdmin || !state.identity.username;
    ui.input.placeholder = state.isAdmin
      ? "Reply to the room…"
      : state.recipient === "__room__"
        ? "Message the public room…"
        : "Message privately…";
    updateHeadStatus();
    loadHistory();
    loadPeople();
    startChatPolling();
    setTimeout(function () { ui.input.focus(); }, 60);
  }

  function loadPeople() {
    if (state.isAdmin || !state.identity.username || state.peopleLoaded) return;
    state.peopleLoaded = true;
    apiFetch(API.people).then(function (data) {
      (data.people || []).forEach(function (person) {
        var option = el("option", null, "@" + person.username + " — private");
        option.value = person.username;
        ui.recipientSelect.appendChild(option);
      });
    }).catch(function (err) {
      state.peopleLoaded = false;
      showToastText("Could not load contacts", err.message);
    });
  }

  function closeModal() {
    if (!state.open) return;
    state.open = false;
    ui.overlay.hidden = true;
    document.body.style.overflow = "";
    stopChatPolling();
    stopRecording(true);
    clearAttachment();
    clearVoice();
    clearReplyTarget();
    syncFloatingVisibility();
    // The desk is closed again, so the presence pill resumes its cycle.
    if (state.adminOnline) startPillCycle();
  }

  function startChatPolling() {
    stopChatPolling();
    state.msgTimer = setInterval(pollMessages, 3000);
    state.typingTimer = setInterval(pollTyping, 2000);
    pollTyping();
  }

  function stopChatPolling() {
    clearInterval(state.msgTimer);
    clearInterval(state.typingTimer);
    state.msgTimer = null;
    state.typingTimer = null;
  }

  /* ----------------------------- events ----------------------------- */

  function bindEvents() {
    // Browsers only allow audio after a gesture. Unlock once, then every pill
    // appearance can ring its soft chime.
    ["pointerdown", "keydown", "touchstart"].forEach(function (name) {
      document.addEventListener(name, unlockAudio, { once: true, passive: true });
    });
    if (ui.pill) ui.pill.addEventListener("click", openModal);
    if (ui.launcher) ui.launcher.addEventListener("click", openModal);
    ui.close.addEventListener("click", closeModal);
    ui.overlay.addEventListener("click", function (event) {
      if (event.target === ui.overlay) closeModal();
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && state.open) closeModal();
    });

    ui.form.addEventListener("submit", function (event) {
      event.preventDefault();
      send();
    });
    ui.input.addEventListener("input", function () {
      ui.input.style.height = "auto";
      ui.input.style.height = Math.min(ui.input.scrollHeight, 120) + "px";
      if (ui.input.value.trim()) pingTyping();
    });
    ui.input.addEventListener("keydown", function (event) {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        send();
      }
    });

    ui.attachBtn.addEventListener("click", function () { ui.fileInput.click(); });
    ui.fileInput.addEventListener("change", onFilePicked);
    ui.attachClear.addEventListener("click", clearAttachment);

    ui.micBtn.addEventListener("click", function () {
      if (state.recorder) stopRecording(false);
      else startRecording();
    });
    ui.recStop.addEventListener("click", function () { stopRecording(false); });
    ui.voiceClear.addEventListener("click", clearVoice);

    ui.privateToggle.addEventListener("change", function () {
      state.privateReply = ui.privateToggle.checked;
      if (state.privateReply && !state.replyTarget) {
        showToastText("Choose a recipient", "Tap Reply on the message you want to answer privately.");
      }
    });

    ui.recipientSelect.addEventListener("change", function () {
      state.recipient = ui.recipientSelect.value || "__room__";
      ui.input.placeholder = state.recipient === "__room__"
        ? "Message the public room…"
        : "Message privately…";
      updateHeadStatus();
      loadHistory();
      pollTyping();
    });

    ui.toast.addEventListener("click", function (event) {
      if (event.target.closest(".ad-toast-close")) {
        ui.toast.hidden = true;
        return;
      }
      if (ui.toast.dataset.action === "open") {
        ui.toast.hidden = true;
        openModal();
      }
    });

    window.addEventListener("resize", positionFloating);
    window.addEventListener("scroll", positionFloating, { passive: true });

    // The BizHub AI box shares the bottom edge with the desk tab.
    var aiToggle = document.getElementById("bizhubAiSupportToggle");
    if (aiToggle) {
      aiToggle.addEventListener("click", function () {
        setTimeout(syncFloatingVisibility, 0);
        setTimeout(syncFloatingVisibility, 160);
      });
    }
    document.addEventListener("focusin", function (event) {
      if (event.target && event.target.closest && event.target.closest("#bizhubAiSupport")) syncFloatingVisibility();
    }, true);
    document.addEventListener("focusout", function (event) {
      if (event.target && event.target.closest && event.target.closest("#bizhubAiSupport")) {
        setTimeout(syncFloatingVisibility, 140);
      }
    }, true);
    setInterval(function () {
      if (document.visibilityState === "visible") syncFloatingVisibility();
    }, 3000);

    // React the instant a Spark opens or closes instead of waiting for the poll.
    var sparkViewer = document.getElementById("sparkViewer");
    if (sparkViewer && "MutationObserver" in window) {
      new MutationObserver(syncFloatingVisibility).observe(sparkViewer, {
        attributes: true,
        attributeFilter: ["hidden", "style", "class"]
      });
    }

    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState !== "visible") return;
      pollStatus();
      if (state.isAdmin) heartbeat();
      if (state.open) {
        pollMessages();
        pollTyping();
      }
    });
  }

  /* ----------------------------- boot ----------------------------- */

  function boot() {
    window.BizHubAdminDesk = { open: openModal, close: closeModal };
    window.bhRestoreAdminDeskPill = restorePill;
    try {
      state.lastToastId = parseInt(sessionStorage.getItem("bizhub_ad_toast_last") || "0", 10) || 0;
    } catch (e) {
      state.lastToastId = 0;
    }
    try {
      state.pillRemoved = localStorage.getItem(PILL_HIDDEN_KEY) === "1";
    } catch (e) {
      state.pillRemoved = false;
    }
    injectPillStyles();
    buildUi();
    bindEvents();
    positionFloating();
    setPillRemoved(state.pillRemoved);
    syncFloatingVisibility();
    if (state.isAdmin) heartbeat();
    pollStatus();
    state.statusTimer = setInterval(pollStatus, 30000);
    if (state.isAdmin) setInterval(heartbeat, 20000);
    if (location.hash === "#admin-desk") setTimeout(openModal, 350);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
