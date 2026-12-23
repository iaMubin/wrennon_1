// ── Backend URL detection ──────────────────────────────────────────
const _RENDER_HOST = "wrennon-1.onrender.com";
const IS_LOCAL = window.location.hostname === 'localhost' || 
                 window.location.hostname === '127.0.0.1' || 
                 window.location.hostname === '0.0.0.0' || 
                 window.location.protocol === 'file:' || 
                 !window.location.hostname;

// Read config from script tag or window global
const _CURRENT_SCRIPT = document.currentScript;
const _URL_PARAMS = new URLSearchParams(window.location.search);
const _QUERY_TENANT = _URL_PARAMS.get("tenant_key") || (_URL_PARAMS.get("tenant") === "northbound" ? "wt_northbound_goods_live" : (_URL_PARAMS.get("tenant") === "wrennon" ? "wt_wrennon_live" : null));
const TENANT_KEY = _QUERY_TENANT || (_CURRENT_SCRIPT && _CURRENT_SCRIPT.dataset.tenantKey) || window.WRENNON_TENANT_KEY || "wt_wrennon_live";
const _EXPLICIT_BACKEND = (_CURRENT_SCRIPT && _CURRENT_SCRIPT.dataset.backendUrl) || window.WRENNON_BACKEND_URL || "";

const _STATIC_DEV_PORTS = ["3000", "5173", "8001", "8002", "8080"];
let BACKEND_URL;
if (_EXPLICIT_BACKEND) {
  BACKEND_URL = _EXPLICIT_BACKEND.replace(/\/+$/, "");
} else if (IS_LOCAL) {
  if (window.location.protocol !== 'file:' && window.location.origin && !_STATIC_DEV_PORTS.includes(window.location.port)) {
    BACKEND_URL = window.location.origin;
  } else {
    BACKEND_URL = `${window.location.protocol === 'https:' ? 'https:' : 'http:'}//${window.location.hostname || 'localhost'}:8000`;
  }
} else {
  BACKEND_URL = `https://${_RENDER_HOST}`;
}

const API_BASE = `${BACKEND_URL}/api`;

// WebSocket URL derived reliably from BACKEND_URL
const _WS_BASE = BACKEND_URL.replace(/^http:\/\//i, "ws://").replace(/^https:\/\//i, "wss://");
const WS_URL = `${_WS_BASE}/ws/customer`;

const STORAGE_KEY = `wrennon_session_id_${TENANT_KEY || 'default'}`;
const TOKEN_KEY = `wrennon_session_token_${TENANT_KEY || 'default'}`;
const HISTORY_KEY = `wrennon_chat_history_${TENANT_KEY || 'default'}`;
const QUEUE_KEY = `wrennon_offline_queue_${TENANT_KEY || 'default'}`;

const launcher = document.getElementById("launcher");
const panel = document.getElementById("panel");
const closeBtn = document.getElementById("close-btn");
const messagesEl = document.getElementById("messages");
const inputEl = document.getElementById("message-input");
const sendBtn = document.getElementById("send-btn");
const wsStatus = document.getElementById("ws-status");

function setPanelOpen(isOpen) {
  panel.classList.toggle("hidden", !isOpen);
  panel.setAttribute("aria-hidden", String(!isOpen));
  launcher.setAttribute("aria-expanded", String(isOpen));
}

function getWidgetThemePreference() {
  return localStorage.getItem("wrennon_widget_theme") || "widget-default";
}

function getEffectiveThemeMode() {
  const pref = getWidgetThemePreference();

  if (pref === "widget-dark") return "dark";
  if (pref === "widget-light") return "light";

  // System preference by default ("widget-default" or unset)
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  return prefersDark ? "dark" : "light";
}

function updateThemeMenuUI() {
  const pref = getWidgetThemePreference();
  let activeChoice = "system";
  if (pref === "widget-light") activeChoice = "light";
  else if (pref === "widget-dark") activeChoice = "dark";

  document.querySelectorAll(".chat-menu-item[data-theme-choice]").forEach((btn) => {
    const choice = btn.getAttribute("data-theme-choice");
    if (choice === activeChoice) {
      btn.classList.add("active");
      btn.setAttribute("aria-checked", "true");
    } else {
      btn.classList.remove("active");
      btn.setAttribute("aria-checked", "false");
    }
  });
}

function applyWidgetTheme() {
  const widgetTheme = getWidgetThemePreference();
  const widget = document.getElementById("wrennon-widget");
  const defaultHeader = document.getElementById("panel-header");
  const crispHeader = document.getElementById("panel-header-crisp");
  
  if (!widget) return;

  // 1. Crisp vs Default layout
  if (widgetTheme === "widget-crisp") {
    widget.classList.add("theme-crisp");
    if (defaultHeader) defaultHeader.style.display = "none";
    if (crispHeader) crispHeader.style.display = "flex";
  } else {
    widget.classList.remove("theme-crisp");
    if (defaultHeader) defaultHeader.style.display = "flex";
    if (crispHeader) crispHeader.style.display = "none";
  }

  // 2. Light vs Dark Mode (Scoped strictly to widget — demo page is left untouched)
  const mode = getEffectiveThemeMode();
  if (mode === "dark") {
    widget.classList.add("theme-dark");
    widget.classList.remove("theme-light");
    widget.setAttribute("data-theme", "dark");
  } else {
    widget.classList.remove("theme-dark");
    widget.classList.add("theme-light");
    widget.setAttribute("data-theme", "light");
  }

  updateThemeMenuUI();
}

function bindThemeMenuWrap(wrap) {
  if (!wrap || wrap.dataset.menuBound === "true") return;
  wrap.dataset.menuBound = "true";

  const btn = wrap.querySelector(".widget-menu-btn");
  const dropdown = wrap.querySelector(".chat-menu-dropdown");

  if (!btn || !dropdown) return;

  btn.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const willOpen = dropdown.classList.contains("hidden");

    // Close all other dropdowns
    document.querySelectorAll(".chat-menu-dropdown").forEach((d) => d.classList.add("hidden"));
    document.querySelectorAll(".widget-menu-btn").forEach((b) => b.setAttribute("aria-expanded", "false"));

    if (willOpen) {
      dropdown.classList.remove("hidden");
      btn.setAttribute("aria-expanded", "true");
    }
  });

  dropdown.querySelectorAll(".chat-menu-item").forEach((item) => {
    item.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const choice = item.getAttribute("data-theme-choice");
      if (choice === "system") {
        localStorage.setItem("wrennon_widget_theme", "widget-default");
      } else if (choice === "light") {
        localStorage.setItem("wrennon_widget_theme", "widget-light");
      } else if (choice === "dark") {
        localStorage.setItem("wrennon_widget_theme", "widget-dark");
      }
      applyWidgetTheme();
      dropdown.classList.add("hidden");
      btn.setAttribute("aria-expanded", "false");
    });
  });
}

function initWidgetThemeMenu() {
  const panel = document.getElementById("panel");
  if (!panel) return;

  // 1. Bind statically existing wraps
  panel.querySelectorAll(".chat-menu-wrap").forEach((wrap) => {
    bindThemeMenuWrap(wrap);
  });

  // 2. Ensure menu markup exists in any header that doesn't have it
  const headers = panel.querySelectorAll("header");
  headers.forEach((hdr) => {
    if (hdr.querySelector(".chat-menu-wrap")) {
      bindThemeMenuWrap(hdr.querySelector(".chat-menu-wrap"));
      return;
    }

    const wrap = document.createElement("div");
    wrap.className = "chat-menu-wrap";
    wrap.innerHTML = `
      <button type="button" class="chat-icon-btn widget-menu-btn" aria-label="Widget appearance & theme" aria-expanded="false" aria-haspopup="true" title="Theme options">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor">
          <circle cx="12" cy="5" r="1.75"/>
          <circle cx="12" cy="12" r="1.75"/>
          <circle cx="12" cy="19" r="1.75"/>
        </svg>
      </button>
      <div class="chat-menu-dropdown hidden" role="menu" aria-label="Theme settings">
        <div class="chat-menu-heading">Theme</div>
        <button type="button" class="chat-menu-item" data-theme-choice="system" role="menuitemradio">
          <span class="chat-menu-item__icon">
            <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <rect x="2" y="3" width="20" height="14" rx="2" ry="2"/>
              <line x1="8" y1="21" x2="16" y2="21"/>
              <line x1="12" y1="17" x2="12" y2="21"/>
            </svg>
          </span>
          <span class="chat-menu-item__label">System Auto</span>
          <span class="chat-menu-item__check">
            <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
          </span>
        </button>
        <button type="button" class="chat-menu-item" data-theme-choice="light" role="menuitemradio">
          <span class="chat-menu-item__icon">
            <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="12" cy="12" r="5"/>
              <line x1="12" y1="1" x2="12" y2="3"/>
              <line x1="12" y1="21" x2="12" y2="23"/>
              <line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/>
              <line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/>
              <line x1="1" y1="12" x2="3" y2="12"/>
              <line x1="21" y1="12" x2="23" y2="12"/>
              <line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/>
              <line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/>
            </svg>
          </span>
          <span class="chat-menu-item__label">Light</span>
          <span class="chat-menu-item__check">
            <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
          </span>
        </button>
        <button type="button" class="chat-menu-item" data-theme-choice="dark" role="menuitemradio">
          <span class="chat-menu-item__icon">
            <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>
            </svg>
          </span>
          <span class="chat-menu-item__label">Dark</span>
          <span class="chat-menu-item__check">
            <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
          </span>
        </button>
      </div>
    `;

    const actionsEl = hdr.querySelector(".chat-head-actions");
    const closeBtnEl = hdr.querySelector("#close-btn");
    if (actionsEl) {
      actionsEl.insertBefore(wrap, actionsEl.firstChild);
    } else if (closeBtnEl && closeBtnEl.parentNode) {
      closeBtnEl.parentNode.insertBefore(wrap, closeBtnEl);
    }
    bindThemeMenuWrap(wrap);
  });

  updateThemeMenuUI();
}

applyWidgetTheme();
initWidgetThemeMenu();

// Listen to system OS theme changes dynamically
if (window.matchMedia) {
  const colorSchemeQuery = window.matchMedia("(prefers-color-scheme: dark)");
  colorSchemeQuery.addEventListener("change", () => {
    applyWidgetTheme();
  });
}

window.addEventListener("storage", (e) => {
  if (e.key === "wrennon_widget_theme") {
    applyWidgetTheme();
  }
});

// Create scroll-to-bottom button dynamically
const scrollToBottomBtn = document.createElement("button");
scrollToBottomBtn.id = "scroll-to-bottom-btn";
scrollToBottomBtn.className = "hidden";
scrollToBottomBtn.innerHTML = `New Message <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-left: 4px; vertical-align: middle;"><path d="M6 9l6 6 6-6"/></svg>`;
document.getElementById("panel").appendChild(scrollToBottomBtn);

// --- Transparency notice: AI disclosure + data-use statement -----------------
// Set PRIVACY_URL to your privacy policy (https only); the link is rendered only when it is set.
const PRIVACY_URL = "";
(function addTransparencyNotice() {
  const panel = document.getElementById("panel");
  if (!panel || document.getElementById("ai-disclosure")) return;
  if (PRIVACY_URL.startsWith("https://")) {
    const note = document.createElement("div");
    note.id = "ai-disclosure";
    note.style.cssText = "font-size:11px;line-height:1.4;padding:6px 14px 8px;text-align:center;color:var(--text-muted,#6b7280);";
    const a = document.createElement("a");
    a.href = PRIVACY_URL; a.target = "_blank"; a.rel = "noopener noreferrer";
    a.textContent = "Privacy policy";
    a.style.color = "inherit"; a.style.textDecoration = "underline";
    note.append(a);
    panel.appendChild(note);
  }
})();

// Live typing indicator bubble placed inside #messages
const typingIndicatorBar = document.createElement("div");
typingIndicatorBar.id = "typing-indicator-bar";
typingIndicatorBar.className = "bubble bubble-agent bubble-typing hidden";
typingIndicatorBar.setAttribute("role", "status");
typingIndicatorBar.setAttribute("aria-live", "polite");
typingIndicatorBar.innerHTML = `<span class="dot"></span><span class="dot"></span><span class="dot"></span>`;
// Do not append to messagesEl at initialization; appended dynamically at the end when shown

scrollToBottomBtn.addEventListener("click", () => {
  scrollToBottom(true);
  scrollToBottomBtn.classList.add("hidden");
});

messagesEl.addEventListener("scroll", () => {
  const isNearBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 100;
  if (isNearBottom) {
    scrollToBottomBtn.classList.add("hidden");
  }
});

let socket = null;
let hasLoadedHistory = false;
let SESSION_ID = null;
let SESSION_TOKEN = null;
let reconnectInterval = null;



// ── Session Management ─────────────────────────────────────────────
// Persist session_id in localStorage so the customer can continue
// their conversation after page refresh (within the 72-hour window).

async function resolveSessionId() {
  let stored = localStorage.getItem(STORAGE_KEY) || localStorage.getItem("wrennon_session_id");
  let storedToken = localStorage.getItem(TOKEN_KEY) || localStorage.getItem("wrennon_session_token");

  // Safeguard against literal "null" strings from past bugs
  if (stored === "null" || storedToken === "null") {
    stored = null;
    storedToken = null;
    localStorage.removeItem(STORAGE_KEY);
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem("wrennon_session_id");
    localStorage.removeItem("wrennon_session_token");
  }

  if (stored && storedToken) {
    try {
      const response = await fetch(`${API_BASE}/chat/${stored}/status`, {
        headers: { "Authorization": `Bearer ${storedToken}` }
      });
      if (response.ok) {
        const data = await response.json();
        if (data.status === "active" || data.status === "resolved_recent") {
          SESSION_ID = stored;
          SESSION_TOKEN = storedToken;
          if (data.status === "resolved_recent" || data.resolved) {
            window.__wrennon_session_resolved = true;
            window.__wrennon_csat_rating = data.csat_rating || null;
          }
          if (data.handoff_active) {
            window.__wrennon_handoff_active = true;
          }
          return;
        }
      }
    } catch (err) {
      console.error("Failed to check session status:", err);
    }
    localStorage.removeItem(STORAGE_KEY);
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem("wrennon_session_id");
    localStorage.removeItem("wrennon_session_token");
  }

  // No valid stored session — create a new one via backend
  try {
    const response = await fetch(`${API_BASE}/chat/init`, { method: "POST", headers: TENANT_KEY ? { "X-Wrennon-Tenant-Key": TENANT_KEY } : {} });
    if (response.ok) {
      const data = await response.json();
      SESSION_ID = data.session_id;
      SESSION_TOKEN = data.token;
      localStorage.setItem(STORAGE_KEY, SESSION_ID);
      localStorage.setItem(TOKEN_KEY, SESSION_TOKEN);
    }
  } catch (err) {
    console.error("Failed to init session:", err);
  }
}

// ── UI Event Handlers ──────────────────────────────────────────────

launcher.addEventListener("click", async (e) => {
  e.stopPropagation();
  if (panel.classList.contains("hidden")) {
    setPanelOpen(true);
    clearUnreadIndicator();
    scrollToBottom(true);
    if (!hasLoadedHistory || !socket || socket.readyState !== WebSocket.OPEN) {
      await resolveSessionId();
      await loadHistory();
      connectSocket();
      hasLoadedHistory = true;
    }
  } else {
    setPanelOpen(false);
  }
});

closeBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  setPanelOpen(false);
  launcher.focus();
});

document.addEventListener("keydown", (e) => {
  const lightbox = document.getElementById("chat-lightbox-overlay");
  const lightboxOpen = lightbox && lightbox.style.display !== "none";
  if (e.key === "Escape") {
    document.querySelectorAll(".chat-menu-dropdown:not(.hidden)").forEach((d) => d.classList.add("hidden"));
    document.querySelectorAll(".widget-menu-btn").forEach((b) => b.setAttribute("aria-expanded", "false"));

    if (!lightboxOpen && !panel.classList.contains("hidden")) {
      setPanelOpen(false);
      launcher.focus();
    }
  }
});

document.addEventListener("click", (e) => {
  document.querySelectorAll(".chat-menu-dropdown:not(.hidden)").forEach((d) => d.classList.add("hidden"));
  document.querySelectorAll(".widget-menu-btn").forEach((b) => b.setAttribute("aria-expanded", "false"));

  if (!panel.classList.contains("hidden") && !panel.contains(e.target) && !launcher.contains(e.target)) {
    setPanelOpen(false);
  }
});

panel.addEventListener("click", (e) => {
  e.stopPropagation();
  if (!e.target.closest(".chat-menu-wrap")) {
    document.querySelectorAll(".chat-menu-dropdown:not(.hidden)").forEach((d) => d.classList.add("hidden"));
    document.querySelectorAll(".widget-menu-btn").forEach((b) => b.setAttribute("aria-expanded", "false"));
  }
});

sendBtn.addEventListener("click", sendMessage);
inputEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});

// ── Typing indicator (customer -> backend) ──────────────────────────
// Mirrors agent.js's exact pattern 1:1 for stability/consistency: a single
// "typing" ping guarded by isTyping (not resent on every keystroke), and a
// "stopped_typing" fired 1.5s after the last keystroke via a reset timer.
// The backend uses this to decide when the AI should actually respond
// (see websocket_routes.py), and also relays it to the agent dashboard so
// a human agent can see "customer is typing" too.
let typingTimeout;
let isTyping = false;
inputEl.addEventListener("input", () => {
  inputEl.style.height = '44px';
  const newHeight = Math.min(inputEl.scrollHeight, 120);
  inputEl.style.height = newHeight + 'px';
  inputEl.style.overflowY = inputEl.scrollHeight > 120 ? 'auto' : 'hidden';

  if (!socket || socket.readyState !== WebSocket.OPEN) return;

  if (!isTyping) {
    socket.send(JSON.stringify({ type: "typing" }));
    isTyping = true;
  }

  clearTimeout(typingTimeout);
  typingTimeout = setTimeout(() => {
    socket.send(JSON.stringify({ type: "stopped_typing" }));
    isTyping = false;
  }, 1500);
});

async function handleFileUpload(file, inputElement, uploadInputElement, autoSend = false, sendFunction = null) {
  if (!file) return;
  
  const originalPlaceholder = inputElement.placeholder;
  inputElement.placeholder = "Uploading...";
  inputElement.disabled = true;
  
  const formData = new FormData();
  formData.append("file", file);
  
  try {
    const response = await fetch(`${API_BASE}/chat/upload/${SESSION_ID}`, {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${SESSION_TOKEN}`
      },
      body: formData
    });
    const data = await response.json();
    if (data.url) {
      let md = `[Document](${data.url})`;
      if (file.type.startsWith("image/")) md = `![Image](${data.url})`;
      else if (file.type.startsWith("audio/")) md = `[Audio](${data.url})`;
      else if (file.type.startsWith("video/")) md = `[Video](${data.url})`;
      
      inputElement.value = (inputElement.value + (inputElement.value ? " " : "") + md).trim();
      inputElement.dispatchEvent(new Event("input"));
      if (autoSend && sendFunction) {
        sendFunction();
      }
    }
  } catch (err) {
    console.error("Upload failed", err);
  } finally {
    inputElement.placeholder = originalPlaceholder;
    inputElement.disabled = false;
    inputElement.focus();
    if (uploadInputElement) uploadInputElement.value = "";
  }
}

// NOTE: General file upload removed for customers — customers can only
// send photos (via photo button) and voice messages. Agents retain full
// file upload capabilities through the agent dashboard.

const photoBtn = document.getElementById("photo-btn");
const photoUpload = document.getElementById("photo-upload");
if (photoBtn && photoUpload) {
  photoBtn.addEventListener("click", () => photoUpload.click());
  photoUpload.addEventListener("change", (e) => handleFileUpload(e.target.files[0], inputEl, photoUpload, true, sendMessage));
}

const voiceBtn = document.getElementById("voice-btn");
const voiceUpload = document.getElementById("voice-upload");
// --- Voice Recording Logic ---
let mediaRecorder;
let audioChunks = [];
let isRecording = false;

if (voiceBtn) {
  voiceBtn.addEventListener("click", async () => {
    if (!isRecording) {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        mediaRecorder = new MediaRecorder(stream);
        audioChunks = [];
        
        mediaRecorder.addEventListener("dataavailable", event => {
          audioChunks.push(event.data);
        });
        
        mediaRecorder.addEventListener("stop", () => {
          const audioBlob = new Blob(audioChunks, { type: 'audio/webm' });
          const file = new File([audioBlob], "voice_message.webm", { type: 'audio/webm' });
          handleFileUpload(file, inputEl, null, true, sendMessage);
          
          // Stop all tracks to release microphone
          stream.getTracks().forEach(track => track.stop());
        });
        
        mediaRecorder.start();
        isRecording = true;
        voiceBtn.style.color = "#EF4444"; // Red to indicate recording
        voiceBtn.style.animation = "pulse-glow 1s infinite";
      } catch (err) {
        console.error("Error accessing microphone:", err);
        alert("Could not access microphone.");
      }
    } else {
      mediaRecorder.stop();
      isRecording = false;
      voiceBtn.style.color = "";
      voiceBtn.style.animation = "none";
    }
  });
}

// ── History & WebSocket ────────────────────────────────────────────

// ── History & Offline Storage ──────────────────────────────────────

function getLocalHistory() {
  const data = localStorage.getItem(HISTORY_KEY);
  if (!data) return [];
  try {
    const history = JSON.parse(data);
    // Filter out messages older than 7 days
    const sevenDaysAgo = Date.now() - 7 * 24 * 60 * 60 * 1000;
    return history.filter(msg => msg.timestamp > sevenDaysAgo);
  } catch (e) {
    return [];
  }
}

function saveToHistory(role, text, timestamp = Date.now(), name = null) {
  const history = getLocalHistory();
  history.push({ role, text, timestamp, name });
  localStorage.setItem(HISTORY_KEY, JSON.stringify(history));
}

function getOfflineQueue() {
  const data = localStorage.getItem(QUEUE_KEY);
  return data ? JSON.parse(data) : [];
}

function addToOfflineQueue(text) {
  const queue = getOfflineQueue();
  queue.push(text);
  localStorage.setItem(QUEUE_KEY, JSON.stringify(queue));
}

function clearOfflineQueue() {
  localStorage.removeItem(QUEUE_KEY);
}

async function loadHistory() {
  // Always load from local storage to survive backend restarts
  const history = getLocalHistory();
  
  if (history.length === 0) {
    return;
  }
  
  let lastDateStr = null;
  for (const msg of history) {
    const dateObj = new Date(msg.timestamp);
    const dateStr = dateObj.toLocaleDateString();
    
    if (dateStr !== lastDateStr && msg.role !== "system") {
      const dateDiv = document.createElement("div");
      dateDiv.className = "date-separator";
      
      const todayStr = new Date().toLocaleDateString();
      const yesterdayDate = new Date();
      yesterdayDate.setDate(yesterdayDate.getDate() - 1);
      const yesterdayStr = yesterdayDate.toLocaleDateString();
      
      if (dateStr === todayStr) dateDiv.textContent = "Today";
      else if (dateStr === yesterdayStr) dateDiv.textContent = "Yesterday";
      else dateDiv.textContent = dateObj.toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'short', day: 'numeric' });
      
      messagesEl.appendChild(dateDiv);
      lastDateStr = dateStr;
    }
    
    if (msg.role === "activity") {
      renderToolActivityFromHistory(msg.text);
      continue;
    }
    appendMessage(msg.role, msg.text, false, msg.timestamp, msg.name); // false = don't re-save
  }
  if (window.__wrennon_session_resolved) {
    showCsatPrompt(window.__wrennon_csat_rating);
  }
}

async function resyncMissedMessages() {
  try {
    const response = await fetch(`${API_BASE}/chat/${SESSION_ID}/history`, {
      headers: { "Authorization": `Bearer ${SESSION_TOKEN}` }
    });
    if (!response.ok) return;
    const serverHistory = await response.json();

    // Local history mixes in client-only entries (role "system") that
    // the server never stores, so count only the customer/bot turns —
    // that's the same set the server endpoint returns.
    const localVisibleCount = getLocalHistory().filter(
      (m) => m.role !== "system" && m.role !== "activity"
    ).length;

    if (serverHistory.length <= localVisibleCount) return; // nothing missing

    const missing = serverHistory.slice(localVisibleCount);
    for (const msg of missing) {
      const ts = msg.created_at ? new Date(msg.created_at).getTime() : Date.now();
      appendMessage(msg.sender, msg.content, true, ts, msg.name || undefined);
    }
  } catch (err) {
    console.error("Failed to resync missed messages:", err);
  }
}

let widgetReconnectAttempts = 0;
let widgetReconnectTimeout = null;

function connectSocket() {
  if (widgetReconnectTimeout) clearTimeout(widgetReconnectTimeout);
  if (!SESSION_ID || !SESSION_TOKEN) {
    console.warn("connectSocket: Missing session ID or token.");
    return;
  }
  // Session token goes in the Sec-WebSocket-Protocol header, not the URL, so it
  // never lands in access logs / history / Referer.
  socket = new WebSocket(`${WS_URL}/${SESSION_ID}`, ["wrennon.v1", SESSION_TOKEN]);

  socket.onopen = () => {
    const wasReconnecting = widgetReconnectAttempts > 0;
    widgetReconnectAttempts = 0;
    if (widgetReconnectTimeout) {
      clearTimeout(widgetReconnectTimeout);
      widgetReconnectTimeout = null;
    }
    // Silently restore connection without system message
    // if (messagesEl.lastElementChild && messagesEl.lastElementChild.textContent.includes("Reconnecting")) {}
    
    // Send queued offline messages
    const queue = getOfflineQueue();
    if (queue.length > 0) {
      const combinedMessage = queue.join("\n\n");
      socket.send(JSON.stringify({ message: combinedMessage }));
      clearOfflineQueue();
    }

    // Identify customer if signed in on storefront
    try {
      const rawUser = localStorage.getItem('nb_user');
      if (rawUser) {
        const u = JSON.parse(rawUser);
        if (u && u.email && socket && socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: "identify", email: u.email }));
        }
      }
    } catch (e) {}

    // A reconnect has no way to redeliver anything sent while we were
    // disconnected (e.g. an agent reply). loadHistory() only reads
    // localStorage, which never received it either — so without this,
    // the customer would just be missing that message with no way to
    // see it short of manually clearing storage. Fill the gap instead.
    if (wasReconnecting) {
      resyncMissedMessages();
    }
  };

  socket.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data);
      
      // SECURITY: Client-side defense-in-depth — reject any message
      // with "internal" in the sender. This is the last line of defense
      // in case all server-side guards fail.
      const rawSender = String(data.sender || "").toLowerCase();
      if (rawSender.includes("internal")) {
        console.warn("SECURITY: Blocked internal message on client side.", data.sender);
        return;
      }
      
      if (data.type === "typing") {
        if (data.sender !== "bot") {
          showTypingIndicator();
        }
        return;
      } else if (data.type === "stopped_typing") {
        hideTypingIndicator();
        return;
      } else if (data.type === "handoff" || data.type === "handoff_status") {
        hideTypingIndicator();
        window.__wrennon_handoff_active = true;
        appendHandoffNotice(data.message || "Connected to human support. An agent will be with you shortly.");
        return;
      } else if (data.type === "handoff_ack") {
        hideTypingIndicator();
        window.__wrennon_handoff_active = true;
        return;
      } else if (data.type === "resolved") {
        hideTypingIndicator();
        window.__wrennon_session_resolved = true;
        showCsatPrompt();
        return;
      } else if ((data.type === "tool_call.started" || data.type === "tool_call.completed") && (data.call_id || data.id)) {
        renderToolActivity({ ...data, call_id: data.call_id || data.id, phase: data.type.endsWith("started") ? "started" : "completed" });
        return;
      } else if (data.type === "new_message" || data.reply || data.message || data.content) {
        hideTypingIndicator();
        const sender = data.sender || "bot";
        if (sender === "agent") {
          window.__wrennon_handoff_active = true;
        }
        const name = data.name || (sender === "agent" ? "Support Agent" : "AI Assistant");
        const text = data.reply || data.content || data.message;
        
        if (text) {
          appendMessage(sender, text, true, Date.now(), name);
        }
        if (data.is_resolved || data.resolved) {
          window.__wrennon_session_resolved = true;
          showCsatPrompt();
        } else if (window.__wrennon_session_resolved) {
          window.__wrennon_session_resolved = false;
          const oldCsat = document.getElementById("wrennon-csat-card");
          if (oldCsat) oldCsat.remove();
        }
        return;
      } else {
        console.warn("Unrecognized WebSocket message:", data);
        return;
      }
    } catch (err) {
      console.error("Failed to parse WebSocket message:", err);
    }
  };

  socket.onclose = (event) => {
    hideTypingIndicator();
    // 4409: this specific connection was superseded by a newer one for
    // the same session (see connection_manager.py's connect_customer) —
    // that newer connection already exists, so reconnecting here again
    // would just create another redundant connection. Do nothing.
    if (event.code === 4409) {
      return;
    }

    // 4401/4403: the session token itself is invalid/expired/cross-tenant —
    // clear stale tokens and re-init fresh so client doesn't retry forever with dead credentials.
    if (event.code === 4401 || event.code === 4403) {
      localStorage.removeItem(STORAGE_KEY);
      localStorage.removeItem(TOKEN_KEY);
      localStorage.removeItem("wrennon_session_id");
      localStorage.removeItem("wrennon_session_token");
      SESSION_ID = null;
      SESSION_TOKEN = null;
      widgetReconnectAttempts = 0;
      resolveSessionId().then(() => connectSocket());
      return;
    }

    widgetReconnectAttempts++;
    const delay = Math.min(1000 * Math.pow(2, widgetReconnectAttempts), 30000); // max 30s
    widgetReconnectTimeout = setTimeout(connectSocket, delay);
  };

  socket.onerror = (err) => {
    hideTypingIndicator();
    console.error("WebSocket error:", err);
  };
}

// ── Rendering ──────────────────────────────────────────────────────

function renderMarkdown(text) {
  if (!text) return "";
  const lines = text.split("\n");
  let html = "";
  let inList = false;
  let listTag = "ul";
  let inCodeBlock = false;
  let codeBlockLang = "";
  let codeBlockLines = [];

  const closeList = () => {
    if (inList) {
      html += `</${listTag}>`;
      inList = false;
    }
  };

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();

    // Fenced code blocks ```
    if (trimmed.startsWith("```")) {
      closeList();
      if (!inCodeBlock) {
        inCodeBlock = true;
        codeBlockLang = trimmed.slice(3).trim();
        codeBlockLines = [];
      } else {
        inCodeBlock = false;
        const codeContent = codeBlockLines.join("\n");
        html += `<pre class="chat-code-block"><code class="${codeBlockLang ? 'language-' + escapeAttr(codeBlockLang) : ''}">${escapeHtml(codeContent)}</code></pre>`;
        codeBlockLines = [];
      }
      continue;
    }

    if (inCodeBlock) {
      codeBlockLines.push(rawLine);
      continue;
    }

    if (!trimmed) {
      closeList();
      continue;
    }

    // Horizontal dividers
    if (/^(\*{3,}|-{3,}|_{3,})$/.test(trimmed)) {
      closeList();
      html += `<hr class="chat-divider" />`;
      continue;
    }

    // Headings (e.g. ### Title)
    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)/);
    if (headingMatch) {
      closeList();
      const level = Math.min(headingMatch[1].length + 1, 4);
      html += `<h${level} class="chat-heading">${inlineMarkdown(headingMatch[2])}</h${level}>`;
      continue;
    }

    const numbered = trimmed.match(/^(\d+)[.)]\s+(.*)/);
    const bulleted = trimmed.match(/^[-*•+⁃◦]\s+(.*)/);
    const blockquoted = trimmed.match(/^>\s*(.*)/);

    if (numbered || bulleted) {
      const tag = numbered ? "ol" : "ul";
      if (!inList || listTag !== tag) {
        closeList();
        html += `<${tag}>`;
        inList = true;
        listTag = tag;
      }
      const content = numbered ? numbered[2] : bulleted[1];
      html += `<li>${inlineMarkdown(content)}</li>`;
    } else if (blockquoted) {
      closeList();
      html += `<blockquote>${inlineMarkdown(blockquoted[1])}</blockquote>`;
    } else {
      closeList();
      html += `<p>${inlineMarkdown(trimmed)}</p>`;
    }
  }
  closeList();
  if (inCodeBlock && codeBlockLines.length > 0) {
    const codeContent = codeBlockLines.join("\n");
    html += `<pre class="chat-code-block"><code>${escapeHtml(codeContent)}</code></pre>`;
  }
  return html;
}

// ---- Link / media safety ---------------------------------------------------
// Chat text is attacker-influenced (customers, the AI, copilot output). Anything
// rendered from it must not (a) auto-load third-party resources, which leaks the
// viewer's IP/User-Agent and can carry data out in the URL, or (b) show a label
// that hides where a link really goes.
const CARRIER_DOMAINS = ['fedex.com', 'ups.com', 'dhl.com', 'usps.com'];

function parseHttpUrl(raw) {
  try {
    const u = new URL(String(raw).replace(/&amp;/g, '&'));
    return (u.protocol === 'https:' || u.protocol === 'http:') ? u : null;
  } catch (e) { return null; }
}

function hostMatches(host, domain) {
  return host === domain || host.endsWith('.' + domain);
}

function isOwnHost(host) {
  const own = [location.hostname, (parseHttpUrl(BACKEND_URL) || {}).hostname]
    .filter(Boolean).map(h => h.toLowerCase().replace(/^www\./, ''));
  return own.some(o => hostMatches(host, o));
}

function isTrustedHost(host) {
  return isOwnHost(host) || CARRIER_DOMAINS.some(d => hostMatches(host, d));
}

// Only files served by OUR backend's /uploads/ path may be auto-loaded as media.
function isOwnUploadUrl(raw) {
  const u = parseHttpUrl(raw);
  const b = parseHttpUrl(BACKEND_URL);
  return !!(u && b && u.origin === b.origin && u.pathname.startsWith('/uploads/'));
}

// " (example.com)" for links that leave our/known domains, so a friendly label
// ("Track on FedEx", "Help Center") can never hide the real destination.
function linkHostSuffix(url) {
  const u = parseHttpUrl(url);
  if (!u) return '';
  const host = u.hostname.toLowerCase().replace(/^www\./, '');
  return isTrustedHost(host) ? '' : ` (${host})`;
}

function blockedMediaHtml(kind, url) {
  const u = parseHttpUrl(url);
  const host = u ? u.hostname : 'unknown';
  return `<a href="${escapeAttr(url)}" target="_blank" rel="noopener noreferrer nofollow" title="${escapeAttr(url)}" style="color: var(--accent); text-decoration: underline;">External ${kind} not loaded (${escapeHtml(host)}) \u2014 open link</a>`;
}

function formatLinkTitle(url, existingText = '') {
  const cleanExisting = (existingText || '').trim();
  const isRawUrl = /^https?:\/\//i.test(cleanExisting) || 
                   /^www\./i.test(cleanExisting) || 
                   /^[a-z0-9-]+(\.[a-z0-9-]+)+([\/?#].*)?$/i.test(cleanExisting) ||
                   cleanExisting.toLowerCase() === url.trim().toLowerCase();

  if (cleanExisting && !isRawUrl) {
    return cleanExisting;
  }

  try {
    const parsed = new URL(url.startsWith('http') ? url : `https://${url}`);
    const host = parsed.hostname.toLowerCase().replace(/^www\./, '');
    const path = parsed.pathname.toLowerCase();

    // 1. Tracking links
    if (path.includes('track') || CARRIER_DOMAINS.some(d => hostMatches(host, d)) || host.includes('courier')) {
      // Carrier names only for the carrier's REAL domain (not fedex-login.evil.com).
      if (hostMatches(host, 'fedex.com')) return 'Track on FedEx';
      if (hostMatches(host, 'ups.com')) return 'Track on UPS';
      if (hostMatches(host, 'dhl.com')) return 'Track on DHL';
      if (hostMatches(host, 'usps.com')) return 'Track on USPS';
      return 'Track Shipment';
    }

    // 2. Invoices & Receipts
    if (path.includes('invoice') || path.includes('receipt') || path.includes('bill')) {
      const match = path.match(/(?:invoice|receipt)[\/-]?(\d+)/i);
      return match ? `View Invoice #${match[1]}` : 'View Invoice';
    }

    // 3. Orders
    if (path.includes('order')) {
      const match = path.match(/orders?[\/-]?(\d+)/i);
      return match ? `Order Details #${match[1]}` : 'Order Details';
    }

    // 4. Returns & Refunds
    if (path.includes('return') || path.includes('refund') || path.includes('rma')) {
      return 'Return & Refund Policy';
    }

    // 5. Help / FAQ / Support / Knowledge base
    if (path.includes('help') || path.includes('faq') || path.includes('support') || path.includes('kb') || path.includes('knowledge')) {
      return 'Help Center';
    }

    // 6. Products
    if (path.includes('/product') || path.includes('/item')) {
      const segments = path.split('/').filter(Boolean);
      const lastSeg = segments[segments.length - 1];
      if (lastSeg && lastSeg !== 'product' && lastSeg !== 'products') {
        const title = lastSeg
          .replace(/[-_]+/g, ' ')
          .replace(/\b\w/g, c => c.toUpperCase());
        return title.length <= 30 ? title : 'View Product';
      }
      return 'View Product';
    }

    // 7. Store / Brand domain
    if (isOwnHost(host)) {
      const cleanPath = path.replace(/^\/|\/$/g, '').replace(/[-_]+/g, ' ');
      if (cleanPath) {
        return cleanPath.replace(/\b\w/g, c => c.toUpperCase());
      }
      return 'Wrennon Store';
    }

    // 8. General domain fallback
    const domainParts = host.split('.');
    const mainName = domainParts.length >= 2 ? domainParts[domainParts.length - 2] : host;
    const capitalized = mainName.charAt(0).toUpperCase() + mainName.slice(1);
    return `Visit ${capitalized}`;
  } catch (e) {
    return 'View Link';
  }
}

function linkifyRawUrls(html) {
  return html.replace(/(<a\b[^>]*>.*?<\/a>|<[^>]+>)|((?:https?:\/\/|www\.)[^\s<)"']+)/gi, (match, tag, url) => {
    if (tag) return tag;
    let fullUrl = url;
    if (/^www\./i.test(fullUrl)) fullUrl = 'https://' + fullUrl;
    let trailing = '';
    const punctMatch = fullUrl.match(/[.,;:!?)]+$/);
    if (punctMatch) {
      trailing = punctMatch[0];
      fullUrl = fullUrl.slice(0, -trailing.length);
      url = url.slice(0, -trailing.length);
    }
    const maskedTitle = formatLinkTitle(fullUrl, '') + linkHostSuffix(fullUrl);
    return `<a href="${escapeAttr(fullUrl)}" target="_blank" rel="noopener noreferrer nofollow" title="${escapeAttr(fullUrl)}" style="color: var(--accent); text-decoration: underline;">${escapeHtml(maskedTitle)}</a>${trailing}`;
  });
}

function inlineMarkdown(text) {
  let escaped = escapeHtml(text);
  escaped = escaped.replace(/\[Audio\]\((https?:\/\/[^\)]+)\)/g, (match, url) => {
    if (!isOwnUploadUrl(url)) return blockedMediaHtml('audio', url);
    const safeUrl = escapeAttr(url);
    const playerId = 'vp_' + Math.random().toString(36).substr(2, 9);
    return `<div class="voice-player" id="${playerId}" data-src="${safeUrl}">` +
      `<button class="voice-player__btn" aria-label="Play voice message" onclick="toggleVoicePlayer('${playerId}')">` +
        `<svg class="voice-player__icon-play" width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg>` +
        `<svg class="voice-player__icon-pause" width="18" height="18" viewBox="0 0 24 24" fill="currentColor" style="display:none"><rect x="6" y="4" width="4" height="16"></rect><rect x="14" y="4" width="4" height="16"></rect></svg>` +
      `</button>` +
      `<div class="voice-player__waveform">` +
        Array.from({length: 20}, (_, i) => `<span class="voice-player__bar" style="animation-delay:${i * 0.05}s; height:${Math.floor(Math.random() * 60) + 20}%"></span>`).join('') +
      `</div>` +
      `<span class="voice-player__time">0:00</span>` +
      `<button class="voice-player__speed-btn" type="button" aria-label="Playback speed" onclick="cyclePlaybackRate(event, '${playerId}')" title="Playback speed" data-speed="1">1x</button>` +
      `<audio preload="metadata" src="${safeUrl}"></audio>` +
    `</div>`;
  });
  escaped = escaped.replace(/\[Video\]\((https?:\/\/[^\)]+)\)/g, (match, url) => {
    if (!isOwnUploadUrl(url)) return blockedMediaHtml('video', url);
    return `<video controls src="${escapeAttr(url)}" style="max-width: 100%; display: block; margin: 8px 0; border-radius: 8px;"></video>`;
  });
  escaped = escaped.replace(/!\[.*?\]\((https?:\/\/[^\)]+)\)/g, (match, url) => {
    // A remote <img> is a tracking pixel / data-exfiltration channel (the URL can
    // carry data and loads automatically). Only our own uploads are inlined.
    if (!isOwnUploadUrl(url)) return blockedMediaHtml('image', url);
    return `<img src="${escapeAttr(url)}" class="chat-lightbox-image" alt="Image" loading="lazy" onclick="openLightbox(this.src)" />`;
  });
  escaped = escaped.replace(/\[([^\]]+)\]\((https?:\/\/[^\)]+)\)/g, (match, linkText, url) => {
    const maskedTitle = formatLinkTitle(url, linkText) + linkHostSuffix(url);
    return `<a href="${escapeAttr(url)}" target="_blank" rel="noopener noreferrer nofollow" title="${escapeAttr(url)}" style="color: var(--accent); text-decoration: underline;">${escapeHtml(maskedTitle)}</a>`;
  });
  escaped = linkifyRawUrls(escaped);
  // Inline code tags (e.g. `order_id` or `track-123`)
  escaped = escaped.replace(/`([^`\n]+)`/g, '<code class="chat-code-inline">$1</code>');
  // Bold
  escaped = escaped.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  // Italics (single asterisk or underscore, avoiding HTML attribute quotes)
  escaped = escaped.replace(/(^|[^\w*])\*([^*\n]+)\*([^\w*]|$)/g, "$1<em>$2</em>$3");
  escaped = escaped.replace(/(^|[^\w_])_([^_\n]+)_([^\w_]|$)/g, "$1<em>$2</em>$3");
  // Strikethrough
  escaped = escaped.replace(/~~(.+?)~~/g, "<del>$1</del>");
  return escaped;
}

function escapeAttr(text) {
  // escapeHtml() (below) already neutralized & < > in the whole message
  // before these URL groups were captured out of it, but it does NOT
  // escape quote characters (browsers don't require that for plain text
  // node content). These captured URLs get interpolated straight into
  // double-quoted HTML attributes (href/src/data-src), so a URL
  // containing a literal " could otherwise break out of the attribute
  // and inject arbitrary attributes/event handlers — this closes that gap.
  return text.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text;
  // Escape quotes too: many call sites interpolate the result into
  // "double-quoted" attributes (data-content, href, title). Without this, a
  // message containing a literal " could inject attributes / event handlers
  // (stored XSS in the agent dashboard).
  return div.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// --- Voice Player Logic ---
function toggleVoicePlayer(playerId) {
  const container = document.getElementById(playerId);
  if (!container) return;
  const audio = container.querySelector('audio');
  const playIcon = container.querySelector('.voice-player__icon-play');
  const pauseIcon = container.querySelector('.voice-player__icon-pause');
  const timeEl = container.querySelector('.voice-player__time');
  const bars = container.querySelectorAll('.voice-player__bar');

  if (!audio._initialized) {
    audio.addEventListener('timeupdate', () => {
      const mins = Math.floor(audio.currentTime / 60);
      const secs = Math.floor(audio.currentTime % 60).toString().padStart(2, '0');
      timeEl.textContent = `${mins}:${secs}`;
      let pct = 0;
      if (audio.duration && audio.duration !== Infinity) {
        pct = audio.currentTime / audio.duration;
      }
      bars.forEach((bar, i) => {
        bar.style.opacity = (i / bars.length) <= pct ? '1' : '0.4';
      });
    });
    audio.addEventListener('ended', () => {
      playIcon.style.display = '';
      pauseIcon.style.display = 'none';
      container.classList.remove('voice-player--playing');
      bars.forEach(bar => bar.style.opacity = '0.4');
      const mins = Math.floor(audio.duration / 60);
      const secs = Math.floor(audio.duration % 60).toString().padStart(2, '0');
      timeEl.textContent = `${mins}:${secs}`;
    });
    audio.addEventListener('loadedmetadata', () => {
      const mins = Math.floor(audio.duration / 60);
      const secs = Math.floor(audio.duration % 60).toString().padStart(2, '0');
      timeEl.textContent = `${mins}:${secs}`;
    });
    audio._initialized = true;
  }

  document.querySelectorAll('.voice-player--playing').forEach(other => {
    if (other.id !== playerId) {
      const otherAudio = other.querySelector('audio');
      if (otherAudio) otherAudio.pause();
      other.classList.remove('voice-player--playing');
      other.querySelector('.voice-player__icon-play').style.display = '';
      other.querySelector('.voice-player__icon-pause').style.display = 'none';
    }
  });

  if (audio.paused) {
    const speedBtn = container.querySelector('.voice-player__speed-btn');
    if (speedBtn) {
      const desiredRate = parseFloat(speedBtn.getAttribute('data-speed')) || 1;
      if (audio.playbackRate !== desiredRate) {
        audio.playbackRate = desiredRate;
      }
    }
    audio.play().catch(err => {
      console.error("Audio playback error:", err);
      alert("Cannot play audio: " + err.message + "\nCheck if your browser supports playing this file.");
      playIcon.style.display = '';
      pauseIcon.style.display = 'none';
      container.classList.remove('voice-player--playing');
    });
    playIcon.style.display = 'none';
    pauseIcon.style.display = '';
    container.classList.add('voice-player--playing');
  } else {
    audio.pause();
    playIcon.style.display = '';
    pauseIcon.style.display = 'none';
    container.classList.remove('voice-player--playing');
  }
}

function cyclePlaybackRate(event, playerId) {
  if (event) {
    event.stopPropagation();
    event.preventDefault();
  }
  const container = document.getElementById(playerId);
  if (!container) return;
  const audio = container.querySelector('audio');
  const btn = container.querySelector('.voice-player__speed-btn');
  if (!audio || !btn) return;

  const speeds = [1, 1.25, 1.5, 2];
  const currentSpeed = parseFloat(btn.getAttribute('data-speed')) || audio.playbackRate || 1;
  let nextIdx = speeds.findIndex(s => Math.abs(s - currentSpeed) < 0.05) + 1;
  if (nextIdx >= speeds.length || nextIdx === -1) nextIdx = 0;

  const newSpeed = speeds[nextIdx];
  audio.playbackRate = newSpeed;
  btn.textContent = `${newSpeed}x`;
  btn.setAttribute('data-speed', newSpeed);
}

function formatTime(timestamp) {
  const d = new Date(timestamp);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

let lastMsgRole = null;
let lastMsgName = null;
let lastMsgTime = 0;

let hasUnreadIndicator = false;

function injectUnreadIndicator() {
  if (hasUnreadIndicator) return;
  const div = document.createElement("div");
  div.className = "date-separator unread-indicator";
  div.style.color = "var(--accent)";
  div.style.borderColor = "var(--accent-subtle)";
  div.textContent = "New Messages";
  messagesEl.appendChild(div);
  hasUnreadIndicator = true;
}

function clearUnreadIndicator() {
  const indicators = messagesEl.querySelectorAll(".unread-indicator");
  indicators.forEach(el => el.remove());
  hasUnreadIndicator = false;
}

function scrollToBottom(force = false) {
  const isNearBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 100;
  if (force || isNearBottom) {
    setTimeout(() => {
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }, 50);
  }
}

// Instant disconnect when customer closes tab or navigates away
window.addEventListener("beforeunload", () => {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.close(1000, "tab_closed");
  }
});
window.addEventListener("pagehide", () => {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.close(1000, "tab_closed");
  }
});

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    if (!panel.classList.contains("hidden")) {
      clearUnreadIndicator();
    }
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      if (SESSION_ID && SESSION_TOKEN) connectSocket();
    } else {
      socket.send(JSON.stringify({ type: "page_visibility", visible: true }));
    }
  } else if (document.visibilityState === "hidden") {
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: "page_visibility", visible: false }));
    }
  }
});

// Auto-connect presence as soon as visitor is on the website
async function initStorePresence() {
  try {
    if (!SESSION_ID || !SESSION_TOKEN) {
      await resolveSessionId();
    }
    if (SESSION_ID && SESSION_TOKEN) {
      if (!socket || socket.readyState !== WebSocket.OPEN) {
        connectSocket();
      }
    }
  } catch (e) {
    console.debug("Presence connection:", e);
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initStorePresence);
} else {
  initStorePresence();
}

function showCsatPrompt(initialRating = null) {
  const csatKey = `wrennon_csat_submitted_${SESSION_ID}`;
  const storedRating = initialRating || localStorage.getItem(csatKey);
  const alreadySubmitted = Boolean(storedRating);
  const ratingNum = Number(storedRating) || 0;

  // Always remove any previously rendered CSAT card so the prompt re-appears fresh at the bottom of the chat
  const existingCard = document.getElementById("wrennon-csat-card");
  if (existingCard) {
    existingCard.remove();
  }

  const card = document.createElement("div");
  card.id = "wrennon-csat-card";
  card.className = "csat-card";
  card.innerHTML = `
    <div class="csat-card__question">${alreadySubmitted ? "Thanks for your feedback!" : "How was your support experience?"}</div>
    <div class="csat-card__stars" role="radiogroup" aria-label="Rate your experience">
      ${[1, 2, 3, 4, 5].map(n => `<button type="button" class="csat-star${alreadySubmitted && n <= ratingNum ? ' csat-star--selected' : ''}" data-rating="${n}" aria-label="${n} star${n > 1 ? 's' : ''}">★</button>`).join("")}
    </div>
  `;
  messagesEl.appendChild(card);
  messagesEl.scrollTop = messagesEl.scrollHeight;

  const stars = card.querySelectorAll(".csat-star");
  const questionEl = card.querySelector(".csat-card__question");

  stars.forEach(star => {
    star.addEventListener("mouseenter", () => {
      const n = Number(star.dataset.rating);
      stars.forEach(s => s.classList.toggle("csat-star--hover", Number(s.dataset.rating) <= n));
    });
    star.addEventListener("mouseleave", () => {
      stars.forEach(s => s.classList.remove("csat-star--hover"));
    });
    star.addEventListener("click", () => {
      const rating = Number(star.dataset.rating);
      // Instant optimistic UI update — stars remain interactive so feedback can be changed anytime
      stars.forEach(s => {
        s.disabled = false;
        s.classList.toggle("csat-star--selected", Number(s.dataset.rating) <= rating);
      });
      localStorage.setItem(csatKey, String(rating));
      window.__wrennon_csat_rating = rating;
      if (questionEl) {
        questionEl.textContent = "Thanks for your feedback!";
      }

      fetch(`${API_BASE}/chat/${SESSION_ID}/csat`, {
        method: "POST",
        headers: { "Authorization": `Bearer ${SESSION_TOKEN}`, "Content-Type": "application/json" },
        body: JSON.stringify({ rating }),
      }).catch(err => {
        console.error("Failed to submit CSAT rating:", err);
      });
    });
  });
}

function formatWidgetTime(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  if (isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

function appendMessage(role, text, save = true, timestamp = Date.now(), name = null) {
  if (text && typeof text === "string" && text.includes("[SYSTEM_EVENT:")) {
    return;
  }
  const wasNearBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 100;
  const uiRole = role === "human" ? "user" : (role === "ai" ? "bot" : role);
  
  if (!save && uiRole !== "system") {
    // When loading history, don't show unread indicators.
  } else if ((panel.classList.contains("hidden") || document.hidden) && uiRole !== "system" && uiRole !== "user") {
    injectUnreadIndicator();
  }

  // Look for immediately preceding bubble in messagesEl
  let prevBubble = messagesEl.lastElementChild;
  while (prevBubble && (!prevBubble.classList.contains("bubble") || prevBubble.id === "typing-indicator-bar")) {
    prevBubble = prevBubble.previousElementSibling;
  }

  const isSameSender = Boolean(
    prevBubble &&
    prevBubble.classList.contains(`bubble-${uiRole}`) &&
    (uiRole !== "agent" || !name || !lastMsgName || name === lastMsgName)
  );

  const isGrouped = Boolean(
    isSameSender &&
    uiRole !== "system" &&
    lastMsgTime &&
    Math.abs(timestamp - lastMsgTime) < 600000 // 10 minutes cluster threshold (standard)
  );

  if (isGrouped && prevBubble) {
    // Hide previous bubble's timestamp so only the latest in the burst shows the time
    const prevMeta = prevBubble.querySelector(".msg-meta");
    if (prevMeta) {
      prevMeta.remove();
    }
    prevBubble.classList.add("bubble-grouped-prev");
  } else {
    lastMsgRole = uiRole;
    lastMsgName = name;
  }
  if (name) {
    lastMsgName = name;
  }
  lastMsgRole = uiRole;
  lastMsgTime = timestamp;

  let displayText = text || "";
  // Hide internal system annotations from the customer
  displayText = displayText.replace(/\[INTERNAL_IMAGE_DESC\][\s\S]*?\[\/INTERNAL_IMAGE_DESC\]/g, '');
  displayText = displayText.replace(/\(Transcript:\s*([\s\S]*?)\)/g, '');

  // Feature: WhatsApp style replies
  let replyHtml = '';
  const replyMatch = displayText.match(/^> \*\*Replying to:\*\*\n((?:> .*\n?)+)\n\n([\s\S]*)$/);
  if (replyMatch) {
    const quotedLines = replyMatch[1].split('\n').map(line => line.replace(/^> /, '')).join('\n').trim();
    displayText = replyMatch[2];
    
    replyHtml = `
      <div class="msg-reply-bubble" style="font-size: 11px; opacity: 0.8; margin-bottom: 4px; padding-bottom: 4px; border-bottom: 1px solid var(--line);">
        <div class="msg-reply-author" style="font-weight: 600;">Replied to</div>
        <div class="msg-reply-text">${escapeHtml(quotedLines)}</div>
      </div>
    `;
  }

  const trimmedDisplay = displayText.trim();
  const isImageOnly = /^\s*!\[.*?\]\([^\)]+\)\s*$/.test(trimmedDisplay);
  const isVoiceOnly = /^\s*\[Audio\]\([^\)]+\)\s*$/i.test(trimmedDisplay) ||
                      (/\[Audio\]\([^\)]+\)/i.test(trimmedDisplay) && trimmedDisplay.replace(/\[Audio\]\([^\)]+\)/gi, '').trim() === '');

  // Sender Name header for agent / bot (only on first message of a group)
  let nameHtml = '';
  if ((uiRole === "agent" || uiRole === "bot") && !isGrouped && !isImageOnly && !isVoiceOnly) {
    const authorName = name || (uiRole === "agent" ? "Support Agent" : "AI Assistant");
    const roleBadge = uiRole === "agent" ? "Agent" : "AI";
    nameHtml = `<div class="msg-name"><span class="msg-author">${escapeHtml(authorName)}</span><span class="msg-role-badge">${roleBadge}</span></div>`;
  }

  // Time & delivery ticks (matching Agent UI)
  let metaHtml = '';
  if (uiRole !== "system") {
    const timeStr = formatWidgetTime(timestamp);
    const ticks = uiRole === "user" ? `<span class="msg-ticks" title="Delivered"><svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6L7 17l-5-5"/><path d="M22 10l-7.5 7.5L13 16"/></svg></span>` : "";
    if (timeStr) {
      metaHtml = `<div class="msg-meta"><span class="msg-time">${timeStr}</span>${ticks}</div>`;
    }
  }

  const wrapper = document.createElement("div");
  wrapper.className = `bubble bubble-${uiRole} bubble-enter${isImageOnly ? ' bubble-image-only' : ''}${isVoiceOnly ? ' bubble-voice-only' : ''}${isGrouped ? ' bubble-grouped-next' : ''}`;
  wrapper.setAttribute("role", "listitem");
  if (uiRole === "agent" || uiRole === "bot") {
    wrapper.innerHTML = `<div class="bubble-box">${nameHtml}${replyHtml}${renderMarkdown(displayText)}</div>${metaHtml}`;
  } else {
    wrapper.innerHTML = nameHtml + replyHtml + renderMarkdown(displayText) + metaHtml;
  }

  if (wrapper.querySelector('.voice-player')) {
    const clone = wrapper.cloneNode(true);
    clone.querySelectorAll('.voice-player, .msg-reply-bubble, .msg-meta, .msg-name').forEach(el => el.remove());
    if (!clone.textContent.trim()) {
      wrapper.classList.add('bubble-voice-only');
      const nameEl = wrapper.querySelector('.msg-name');
      if (nameEl) nameEl.remove();
    }
  }

  if (wrapper.querySelector('.chat-lightbox-image')) {
    const clone = wrapper.cloneNode(true);
    clone.querySelectorAll('.chat-lightbox-image, .msg-reply-bubble, .msg-meta, .msg-name').forEach(el => el.remove());
    if (!clone.textContent.trim()) {
      wrapper.classList.add('bubble-image-only');
      const nameEl = wrapper.querySelector('.msg-name');
      if (nameEl) nameEl.remove();
    }
  }
  
  messagesEl.appendChild(wrapper);
  
  if (wasNearBottom || uiRole === 'user') {
    scrollToBottom(true);
  } else if (uiRole !== 'system') {
    scrollToBottomBtn.classList.remove("hidden");
  }
  
  if (save && uiRole !== "system") {
    saveToHistory(role, text, timestamp, name);
  }
}

function appendHandoffNotice(text) {
  const existing = messagesEl.querySelector(".bubble-handoff");
  if (existing) return;
  const notice = document.createElement("div");
  notice.className = "bubble bubble-system bubble-handoff";
  notice.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right:6px; vertical-align:-2px; flex-shrink:0;"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"></path><circle cx="9" cy="7" r="4"></circle><path d="M23 21v-2a4 4 0 0 0-3-3.87"></path><path d="M16 3.13a4 4 0 0 1 0 7.75"></path></svg><span>${escapeHtml(text)}</span>`;
  messagesEl.appendChild(notice);
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

// Tool activity shares a call_id across the start and completion packets, so
// the customer sees the actual outcome for the same action rather than a
// guessed status inferred from the assistant's later prose.
const toolActivityById = new Map();
const TOOL_ACTIVITY_ICONS = {
  search: '<circle cx="11" cy="11" r="6"/><path d="m20 20-4.2-4.2"/>',
  cart: '<circle cx="9" cy="20" r="1.4"/><circle cx="18" cy="20" r="1.4"/><path d="M3 4h3l2.4 11h10.2L21 8H7"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  minus: '<path d="M5 12h14"/>',
  pin: '<path d="M12 21s-6-5.2-6-10a6 6 0 1 1 12 0c0 4.8-6 10-6 10Z"/><circle cx="12" cy="11" r="2"/>',
  swap: '<path d="M7 8h11l-3-3.5M17 16H6l3 3.5"/>',
  refresh: '<path d="M20 11a8 8 0 0 0-14-4M4 4v4h4M4 13a8 8 0 0 0 14 4m2 3v-4h-4"/>',
  compare: '<path d="M8 4v16M16 4v16M4 8h8M12 16h8"/>'
};
function toolActivityIcon(name) {
  const path = TOOL_ACTIVITY_ICONS[name] || TOOL_ACTIVITY_ICONS.search;
  return `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;
}
function toolActivityCard(card, isStatic = false) {
  if (!card || !card.title || !Array.isArray(card.rows) || !card.rows.length) return null;
  const el = document.createElement("section");
  el.className = `tool-activity-card${isStatic ? " is-static" : ""}`;
  const title = document.createElement("div");
  title.className = "tool-activity-card__title";
  title.textContent = card.title;
  el.appendChild(title);
  card.rows.slice(0, 6).forEach((rowData) => {
    if (!Array.isArray(rowData) || rowData.length < 2) return;
    const row = document.createElement("div");
    row.className = "tool-activity-card__row";
    const label = document.createElement("span");
    label.textContent = String(rowData[0]).slice(0, 30);
    const value = document.createElement("strong");
    value.textContent = String(rowData[1]).slice(0, 70);
    row.append(label, value);
    el.appendChild(row);
  });
  return el;
}
function renderToolActivityFromHistory(text) {
  let saved;
  try { saved = JSON.parse(text); } catch (e) { return; }
  if (!saved || !saved.call_id) return;
  renderToolActivity({ ...saved, phase: "started" });
  const chip = toolActivityById.get(saved.call_id);
  if (!chip) return;
  chip.dataset.startedAt = "0"; // restored activity should not animate through the running state
  renderToolActivity({ ...saved, phase: "completed", restored: true });
}
function renderToolActivity(event) {
  let chip = toolActivityById.get(event.call_id);
  if (event.phase === "started") {
    if (chip) return; // tolerate duplicate delivery during reconnects
    chip = document.createElement("div");
    chip.className = `tool-activity kind-${event.kind === "write" ? "write" : "read"} is-running`;
    chip.dataset.callId = event.call_id;
    chip.dataset.startedAt = String(Date.now());
    chip.setAttribute("role", "status");
    chip.setAttribute("aria-live", "polite");
    chip.innerHTML = `<span class="tool-activity__leading">${toolActivityIcon(event.icon)}</span><span class="tool-activity__main"><span class="tool-activity__kind"></span><span class="tool-activity__label"></span><span class="tool-activity__detail"></span></span><span class="tool-activity__state"><span class="tool-activity__spinner" aria-hidden="true"></span></span>`;
    chip.querySelector(".tool-activity__kind").textContent = event.kind === "write" ? "UPDATE" : "LOOKUP";
    const runningLabel = event.label || "Checking that for you";
    chip.querySelector(".tool-activity__label").textContent = /[.…]$/.test(runningLabel) ? runningLabel : `${runningLabel}\u2026`;
    messagesEl.appendChild(chip);
    toolActivityById.set(event.call_id, chip);
    while (toolActivityById.size > 12) {
      const [oldestId, oldestChip] = toolActivityById.entries().next().value;
      oldestChip.remove();
      toolActivityById.delete(oldestId);
    }
    requestAnimationFrame(() => { messagesEl.scrollTop = messagesEl.scrollHeight; });
    return;
  }
  if (event.phase !== "completed") return;
  if (!chip) {
    // A completion may arrive after a short disconnect. Render the known final
    // result instead of leaving the customer with no explanation.
    renderToolActivity({ ...event, phase: "started", label: event.label || "Request checked" });
    chip = toolActivityById.get(event.call_id);
  }
  const elapsed = Date.now() - Number(chip.dataset.startedAt || Date.now());
  const minDuration = event.kind === "write" ? 1120 : 800;
  const settle = () => {
    if (chip.dataset.finished === "true") return;
    chip.dataset.finished = "true";
    const outcomeClass = event.outcome === "waiting"
      ? "is-waiting"
      : (event.ok === false ? "is-failed" : "is-complete");
    chip.classList.remove("is-running");
    chip.classList.add(outcomeClass);
    chip.querySelector(".tool-activity__label").textContent = event.label || (event.ok === false ? "Couldn't complete" : "Done");
    const state = chip.querySelector(".tool-activity__state");
    state.innerHTML = outcomeClass === "is-complete"
      ? '<svg class="tool-activity__check" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>'
      : `<span class="tool-activity__result-mark" aria-hidden="true">${outcomeClass === "is-waiting" ? "…" : "!"}</span>`;
    chip.setAttribute("aria-label", `${chip.classList.contains("kind-write") ? "Update" : "Lookup"}: ${chip.querySelector(".tool-activity__label").textContent}`);
    const detail = chip.querySelector(".tool-activity__detail");
    if (event.detail) {
      detail.textContent = event.detail;
      detail.dateTime = event.at || "";
    }
    const card = toolActivityCard(event.card, Boolean(event.restored));
    if (card && !chip.nextElementSibling?.classList.contains("tool-activity-card")) {
      chip.after(card);
    }
    if (!event.restored) {
      try {
        saveToHistory("activity", JSON.stringify({
          call_id: event.call_id,
          kind: event.kind === "write" ? "write" : "read",
          icon: event.icon || "search",
          label: event.label || (event.ok === false ? "Couldn't complete" : "Done"),
          outcome: event.outcome || "done",
          ok: event.ok !== false,
          card: event.card || null,
          at: event.at || new Date().toISOString()
        }));
      } catch (e) { /* local history may be unavailable or full */ }
    }
  };
  window.setTimeout(settle, event.restored ? 0 : Math.max(0, minDuration - elapsed));
  requestAnimationFrame(() => { messagesEl.scrollTop = messagesEl.scrollHeight; });
}

let typingIndicatorTimeout = null;
function showTypingIndicator() {
  clearTimeout(typingIndicatorTimeout);
  if (typingIndicatorBar.parentNode !== messagesEl) {
    messagesEl.appendChild(typingIndicatorBar);
  } else {
    // Keep typing indicator anchored at the very bottom of messages
    messagesEl.appendChild(typingIndicatorBar);
  }
  typingIndicatorBar.classList.remove("hidden");
  
  // Smooth auto-scroll so the live indicator is fully visible in viewport
  requestAnimationFrame(() => {
    messagesEl.scrollTop = messagesEl.scrollHeight;
    try {
      typingIndicatorBar.scrollIntoView({ behavior: "smooth", block: "end" });
    } catch (_) {}
  });

  // Auto-hide after 45s (above backend 40s turn timeout) to avoid premature disappearance
  typingIndicatorTimeout = setTimeout(() => {
    hideTypingIndicator();
  }, 45000);
}

function hideTypingIndicator() {
  clearTimeout(typingIndicatorTimeout);
  typingIndicatorBar.classList.add("hidden");
  if (typingIndicatorBar.parentNode) {
    typingIndicatorBar.parentNode.removeChild(typingIndicatorBar);
  }
}

function sendMessage() {
  const text = inputEl.value.trim();
  if (!text) return;

  if (window.__wrennon_session_resolved) {
    window.__wrennon_session_resolved = false;
    const oldCsat = document.getElementById("wrennon-csat-card");
    if (oldCsat) oldCsat.remove();
    localStorage.removeItem(`wrennon_csat_submitted_${SESSION_ID}`);
    window.__wrennon_csat_rating = null;
  }

  appendMessage("user", text);
  inputEl.value = "";
  inputEl.style.height = '44px';
  inputEl.style.overflowY = 'hidden';

  // A sent message means typing has definitely ended — tell the backend
  // right away instead of waiting for the 1.5s idle timeout to expire on
  // its own, so the AI's grace period can start immediately.
  if (isTyping) {
    clearTimeout(typingTimeout);
    isTyping = false;
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: "stopped_typing" }));
    }
  }

  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ type: "message", message: text }));
  } else {
    // Backend is down or disconnected
    addToOfflineQueue(text);
    if (!SESSION_ID || !SESSION_TOKEN) {
      resolveSessionId().then(() => connectSocket());
    } else if (!socket || socket.readyState === WebSocket.CLOSED) {
      connectSocket();
    }
  }
}

// --- Proactive AI Engagement ---
let proactiveTriggered = false;
setTimeout(() => {
    if (!proactiveTriggered && panel.classList.contains("hidden")) {
        proactiveTriggered = true;
        const history = getLocalHistory();
        if (history.length === 0) {
            // We want the backend to trigger a proactive message
            if (!hasLoadedHistory) {
                resolveSessionId().then(() => {
                    loadHistory().then(() => {
                        connectSocket();
                        hasLoadedHistory = true;
                        setTimeout(() => {
                            if (socket && socket.readyState === WebSocket.OPEN) {
                                socket.send(JSON.stringify({ type: "page_event", event: "page_stall", context: "User has been on the storefront for 12 seconds without interaction." }));
                            }
                        }, 500);
                    });
                });
            } else {
                if (socket && socket.readyState === WebSocket.OPEN) {
                    socket.send(JSON.stringify({ type: "page_event", event: "page_stall", context: "User has been on the storefront for 12 seconds without interaction." }));
                }
            }
        }
    }
}, 12000); // 12 seconds

// --- Lightbox Logic ---
let lightboxImages = [];
let currentLightboxIndex = 0;
let lightboxZoom = 1;
let lightboxRotation = 0;
let lightboxTranslate = { x: 0, y: 0 };
let isLightboxDragging = false;
let lightboxDragStart = { x: 0, y: 0 };

function applyLightboxTransform() {
  const imgEl = document.getElementById('chat-lightbox-img');
  const zoomText = document.getElementById('chat-lightbox-zoom-val');
  if (imgEl) {
    imgEl.style.transform = `translate(${lightboxTranslate.x}px, ${lightboxTranslate.y}px) scale(${lightboxZoom}) rotate(${lightboxRotation}deg)`;
    imgEl.style.cursor = lightboxZoom > 1 ? (isLightboxDragging ? 'grabbing' : 'grab') : 'zoom-in';
  }
  if (zoomText) {
    zoomText.textContent = `${Math.round(lightboxZoom * 100)}%`;
  }
}

function resetLightboxTransform() {
  lightboxZoom = 1;
  lightboxRotation = 0;
  lightboxTranslate = { x: 0, y: 0 };
  applyLightboxTransform();
}

window.lightboxZoomIn = function(e) {
  if (e) e.stopPropagation();
  lightboxZoom = Math.min(lightboxZoom + 0.25, 4.0);
  applyLightboxTransform();
};

window.lightboxZoomOut = function(e) {
  if (e) e.stopPropagation();
  lightboxZoom = Math.max(lightboxZoom - 0.25, 0.5);
  if (lightboxZoom <= 1) lightboxTranslate = { x: 0, y: 0 };
  applyLightboxTransform();
};

window.lightboxResetZoom = function(e) {
  if (e) e.stopPropagation();
  resetLightboxTransform();
};

window.lightboxRotate = function(e) {
  if (e) e.stopPropagation();
  lightboxRotation = (lightboxRotation + 90) % 360;
  applyLightboxTransform();
};

window.lightboxDownload = async function(e) {
  if (e) e.stopPropagation();
  const currentSrc = lightboxImages[currentLightboxIndex];
  if (!currentSrc) return;
  try {
    const res = await fetch(currentSrc, { mode: 'cors' });
    const blob = await res.blob();
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = blobUrl;
    const parts = currentSrc.split('/');
    let filename = parts[parts.length - 1].split('?')[0] || 'image.jpg';
    if (!/\.(jpg|jpeg|png|webp|gif|svg)$/i.test(filename)) filename += '.jpg';
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
    showLightboxToast('Image download started');
  } catch (err) {
    const a = document.createElement('a');
    a.href = currentSrc;
    a.target = '_blank';
    a.download = 'image.jpg';
    a.click();
  }
};

window.lightboxShare = async function(e) {
  if (e) e.stopPropagation();
  const currentSrc = lightboxImages[currentLightboxIndex];
  if (!currentSrc) return;

  // 1. Try Web Share API (native OS share dialog: WhatsApp, Messenger, AirDrop, etc.)
  if (navigator.share) {
    try {
      let fileToShare = null;
      try {
        const res = await fetch(currentSrc, { mode: 'cors' });
        const blob = await res.blob();
        const parts = currentSrc.split('/');
        let filename = parts[parts.length - 1].split('?')[0] || 'shared-image.jpg';
        if (!/\.(jpg|jpeg|png|webp|gif|svg)$/i.test(filename)) filename += '.jpg';
        fileToShare = new File([blob], filename, { type: blob.type || 'image/jpeg' });
      } catch (_) {}

      if (fileToShare && navigator.canShare && navigator.canShare({ files: [fileToShare] })) {
        await navigator.share({
          title: 'Shared Image',
          files: [fileToShare]
        });
        return;
      } else {
        await navigator.share({
          title: 'Shared Image',
          url: currentSrc
        });
        return;
      }
    } catch (err) {
      if (err.name === 'AbortError') return; // User closed the native share menu
    }
  }

  // 2. Fallback: Copy direct image URL to clipboard
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(currentSrc);
      showLightboxToast('Image link copied to clipboard');
      return;
    } catch (_) {}
  }
  showLightboxToast('Image: ' + currentSrc);
};

function showLightboxToast(msg) {
  const lightbox = document.getElementById('chat-lightbox-overlay');
  if (!lightbox) return;
  let toast = lightbox.querySelector('.chat-lightbox-toast');
  if (!toast) {
    toast = document.createElement('div');
    toast.className = 'chat-lightbox-toast';
    lightbox.appendChild(toast);
  }
  toast.textContent = msg;
  toast.classList.add('show');
  setTimeout(() => toast.classList.remove('show'), 2200);
}

window.openLightbox = function(src) {
  const imgs = Array.from(document.querySelectorAll('.chat-lightbox-image'));
  if (imgs.length === 0 && src) {
    lightboxImages = [src];
  } else {
    lightboxImages = imgs.map(img => img.src);
    if (src && !lightboxImages.includes(src)) lightboxImages.unshift(src);
  }
  currentLightboxIndex = lightboxImages.indexOf(src);
  if (currentLightboxIndex === -1) currentLightboxIndex = 0;
  
  let lightbox = document.getElementById('chat-lightbox-overlay');
  if (!lightbox) {
    lightbox = document.createElement('div');
    lightbox.id = 'chat-lightbox-overlay';
    lightbox.className = 'chat-lightbox-overlay';
    lightbox.innerHTML = `
      <div class="chat-lightbox-topbar" onclick="event.stopPropagation()">
        <div class="chat-lightbox-counter" id="chat-lightbox-counter">1 / 1</div>
        <div class="chat-lightbox-tools">
          <button class="chat-lightbox-btn" onclick="lightboxZoomIn(event)" title="Zoom in (+)">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line><line x1="11" y1="8" x2="11" y2="14"></line><line x1="8" y1="11" x2="14" y2="11"></line></svg>
          </button>
          <button class="chat-lightbox-btn" onclick="lightboxZoomOut(event)" title="Zoom out (-)">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line><line x1="8" y1="11" x2="14" y2="11"></line></svg>
          </button>
          <button class="chat-lightbox-btn" onclick="lightboxResetZoom(event)" title="Fit to screen">
            <span id="chat-lightbox-zoom-val" style="font-size:12px; font-weight:600;">100%</span>
          </button>
          <button class="chat-lightbox-btn" onclick="lightboxRotate(event)" title="Rotate clockwise">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
          </button>
          <button class="chat-lightbox-btn" onclick="lightboxShare(event)" title="Share / Copy link">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/></svg>
          </button>
          <button class="chat-lightbox-btn" onclick="lightboxDownload(event)" title="Download image">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
          </button>
          <button class="chat-lightbox-btn chat-lightbox-btn--close" onclick="closeLightbox(event)" title="Close (Esc)">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
          </button>
        </div>
      </div>
      <div class="chat-lightbox-nav prev" onclick="lightboxPrev(event)">
        <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="15 18 9 12 15 6"></polyline></svg>
      </div>
      <div class="chat-lightbox-stage">
        <div class="chat-lightbox-img-wrapper">
          <img id="chat-lightbox-img" src="" alt="Preview" draggable="false" />
        </div>
      </div>
      <div class="chat-lightbox-nav next" onclick="lightboxNext(event)">
        <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="9 18 15 12 9 6"></polyline></svg>
      </div>
    `;
    
    lightbox.addEventListener('click', (e) => {
      if (e.target === lightbox || e.target.classList.contains('chat-lightbox-stage') || e.target.classList.contains('chat-lightbox-img-wrapper')) {
        closeLightbox();
      }
    });

    const imgEl = lightbox.querySelector('#chat-lightbox-img');
    imgEl.addEventListener('mousedown', (e) => {
      if (lightboxZoom > 1) {
        isLightboxDragging = true;
        lightboxDragStart = { x: e.clientX - lightboxTranslate.x, y: e.clientY - lightboxTranslate.y };
        imgEl.style.cursor = 'grabbing';
        e.preventDefault();
      }
    });

    window.addEventListener('mousemove', (e) => {
      if (isLightboxDragging) {
        lightboxTranslate = {
          x: e.clientX - lightboxDragStart.x,
          y: e.clientY - lightboxDragStart.y
        };
        applyLightboxTransform();
      }
    });

    window.addEventListener('mouseup', () => {
      if (isLightboxDragging) {
        isLightboxDragging = false;
        applyLightboxTransform();
      }
    });

    lightbox.addEventListener('wheel', (e) => {
      e.preventDefault();
      if (e.deltaY < 0) {
        lightboxZoom = Math.min(lightboxZoom + 0.15, 4.0);
      } else {
        lightboxZoom = Math.max(lightboxZoom - 0.15, 0.5);
        if (lightboxZoom <= 1) lightboxTranslate = { x: 0, y: 0 };
      }
      applyLightboxTransform();
    }, { passive: false });

    imgEl.addEventListener('dblclick', (e) => {
      e.stopPropagation();
      if (lightboxZoom > 1) {
        resetLightboxTransform();
      } else {
        lightboxZoom = 2;
        applyLightboxTransform();
      }
    });
    
    document.body.appendChild(lightbox);
    document.addEventListener('keydown', handleLightboxKeydown);
  }
  
  resetLightboxTransform();
  updateLightbox();
  lightbox.style.display = 'flex';
  setTimeout(() => lightbox.style.opacity = '1', 10);
};

window.closeLightbox = function(e) {
  if (e) e.stopPropagation();
  const lightbox = document.getElementById('chat-lightbox-overlay');
  if (lightbox) {
    lightbox.style.opacity = '0';
    setTimeout(() => {
      lightbox.style.display = 'none';
      resetLightboxTransform();
    }, 200);
  }
};

window.lightboxNext = function(e) {
  if (e) e.stopPropagation();
  if (currentLightboxIndex < lightboxImages.length - 1) {
    currentLightboxIndex++;
    resetLightboxTransform();
    updateLightbox();
  }
};

window.lightboxPrev = function(e) {
  if (e) e.stopPropagation();
  if (currentLightboxIndex > 0) {
    currentLightboxIndex--;
    resetLightboxTransform();
    updateLightbox();
  }
};

function updateLightbox() {
  const imgEl = document.getElementById('chat-lightbox-img');
  if (!imgEl) return;
  imgEl.src = lightboxImages[currentLightboxIndex] || '';
  
  const counter = document.getElementById('chat-lightbox-counter');
  if (counter) {
    counter.textContent = `${currentLightboxIndex + 1} / ${Math.max(lightboxImages.length, 1)}`;
  }

  const prevBtn = document.querySelector('.chat-lightbox-nav.prev');
  const nextBtn = document.querySelector('.chat-lightbox-nav.next');
  if (prevBtn) prevBtn.style.visibility = (currentLightboxIndex > 0) ? 'visible' : 'hidden';
  if (nextBtn) nextBtn.style.visibility = (currentLightboxIndex < lightboxImages.length - 1) ? 'visible' : 'hidden';
}

function handleLightboxKeydown(e) {
  const lightbox = document.getElementById('chat-lightbox-overlay');
  if (!lightbox || lightbox.style.display === 'none') return;
  
  if (e.key === 'Escape') {
    closeLightbox();
    return;
  }
  if (e.key === 'ArrowRight') {
    lightboxNext();
    return;
  }
  if (e.key === 'ArrowLeft') {
    lightboxPrev();
    return;
  }

  // Intercept zoom shortcuts: + / = / - / _ / 0 (with or without Ctrl / Cmd)
  // Prevent browser page zoom when lightbox is active!
  if (e.key === '+' || e.key === '=' || e.code === 'NumpadAdd' || e.code === 'Equal') {
    e.preventDefault();
    e.stopPropagation();
    lightboxZoomIn();
    return;
  }
  if (e.key === '-' || e.key === '_' || e.code === 'NumpadSubtract' || e.code === 'Minus') {
    e.preventDefault();
    e.stopPropagation();
    lightboxZoomOut();
    return;
  }
  if (e.key === '0' || e.code === 'Numpad0' || e.code === 'Digit0') {
    if (e.ctrlKey || e.metaKey || (!e.ctrlKey && !e.metaKey)) {
      e.preventDefault();
      e.stopPropagation();
      resetLightboxTransform();
      return;
    }
  }
  if (e.key === 'r' || e.key === 'R') {
    if (!e.ctrlKey && !e.metaKey) {
      lightboxRotate();
      return;
    }
  }
}

// ── Suggested questions in the welcome block ───────────────────────
// Each chip sends its data-message as if the customer had typed it.
// (CSS hides the chips once the customer has sent anything.)
document.querySelectorAll(".chat-suggestion").forEach((btn) => {
  btn.addEventListener("click", () => {
    const text = btn.dataset.message;
    if (!text) return;
    inputEl.value = text;
    sendMessage();
  });
});
