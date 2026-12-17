// ── Backend URL detection ──────────────────────────────────────────
const _RENDER_HOST = "wrennon-1.onrender.com";
const isLocalHost = window.location.hostname === 'localhost' || 
                    window.location.hostname === '127.0.0.1' || 
                    window.location.hostname === '0.0.0.0' || 
                    window.location.protocol === 'file:' || 
                    !window.location.hostname;

const _STATIC_DEV_PORTS = ["3000", "5173", "8001", "8002", "8080"];

function resolveBackendUrl() {
  if (window.TENANT_CONFIG && window.TENANT_CONFIG.api_base) {
    return window.TENANT_CONFIG.api_base.replace(/\/+$/, "");
  }
  if (isLocalHost) {
    if (window.location.protocol !== 'file:' && window.location.origin && !_STATIC_DEV_PORTS.includes(window.location.port)) {
      return window.location.origin;
    }
    const proto = window.location.protocol === 'https:' ? 'https:' : 'http:';
    const host = window.location.hostname || '127.0.0.1';
    return `${proto}//${host}:8000`;
  }
  return `https://${_RENDER_HOST}`;
}

function resolveWsUrl() {
  if (window.TENANT_CONFIG && window.TENANT_CONFIG.ws_base) {
    return `${window.TENANT_CONFIG.ws_base.replace(/\/+$/, "")}/ws/agent`;
  }
  const backend = resolveBackendUrl();
  return `${backend.replace(/^http:\/\//i, "ws://").replace(/^https:\/\//i, "wss://")}/ws/agent`;
}

const BACKEND_URL = resolveBackendUrl();
const API_BASE = `${BACKEND_URL}/api`;
const WS_URL = resolveWsUrl();

window.showToast = function(msg, type = 'info') {
    const toast = document.createElement('div');
    toast.style.position = 'fixed';
    toast.style.bottom = '24px';
    toast.style.right = '24px';
    toast.style.padding = '12px 24px';
    toast.style.background = type === 'error' ? 'var(--danger-bg)' : 'var(--bg-elevated)';
    toast.style.color = type === 'error' ? 'var(--danger-ink)' : 'var(--ink)';
    toast.style.border = '1px solid ' + (type === 'error' ? 'var(--danger-border)' : 'var(--border)');
    toast.style.borderRadius = '8px';
    toast.style.boxShadow = 'var(--shadow-lg)';
    toast.style.zIndex = '99999';
    toast.style.fontFamily = "'Inter', sans-serif";
    toast.style.fontWeight = '500';
    toast.style.animation = 'fadeInBounce 0.3s ease-out';
    toast.innerText = msg;
    document.body.appendChild(toast);
    
    toast.style.cursor = 'pointer';
    toast.onclick = () => toast.remove();
    
    setTimeout(() => {
        if(toast.parentElement) {
            toast.style.animation = 'fadeOut 0.3s ease-in forwards';
            setTimeout(() => toast.remove(), 300);
        }
    }, 8000);
};

if (!document.getElementById('toast-styles')) {
    const style = document.createElement('style');
    style.id = 'toast-styles';
    style.textContent = `
        @keyframes fadeInBounce {
            0% { transform: translateY(20px) scale(0.9); opacity: 0; }
            60% { transform: translateY(-5px) scale(1.02); opacity: 1; }
            100% { transform: translateY(0) scale(1); opacity: 1; }
        }
        @keyframes fadeOut {
            to { opacity: 0; transform: translateY(10px); }
        }
    `;
    document.head.appendChild(style);
}

let socket = null;
// True only when the backend says it is serving demo/mock data (see /order-context "demo").
// Safe by default: anything synthetic or third-party-keyed-by-customer stays off until proven demo.
window.WRENNON_DEMO = false;
// Customer avatars come from a third-party service keyed by the customer's email, so that
// is demo-only. Real customers get the local default avatar (no PII leaves the browser).
function customerAvatarUrl() {
  // Customers have no photo on record; initials are drawn locally (see initialsAvatar).
  return 'images/default-avatar.png?v=2';
}

// Initials avatar. Nothing is requested from an image service, so no customer email leaves the browser.
function avatarInitials(label) {
  let s = String(label || '').trim();
  if (s.includes('@')) s = s.split('@')[0];
  const words = s.split(/[\s._\-+]+/).filter(w => /[\p{L}\p{N}]/u.test(w));
  if (!words.length) return '?';
  const first = (w) => (Array.from(w.replace(/[^\p{L}\p{N}]/gu, ''))[0] || '');
  const out = words.length === 1 ? first(words[0]) : first(words[0]) + first(words[1]);
  return (out || '?').toUpperCase();
}
function avatarTone(key) {
  let h = 0; const s = String(key || '');
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0;
  return Math.abs(h) % 7;
}
function initialsAvatar(label, key, size) {
  const px = size || 28;
  return `<span class="av av-${avatarTone(key || label)}" style="--av:${px}px" aria-hidden="true">${avatarInitials(label)}</span>`;
}
let activeSessionId = null;
const conversationUnreadCounts = {};
const readSessionIds = new Set();
// SECURITY: the JWT lives ONLY in the httpOnly access_token cookie. It must never be
// readable by page JS (any XSS would otherwise steal the session). Purge copies that
// older builds persisted to localStorage.
let _agentToken = localStorage.getItem("agent_token") || null;

function getActiveTenantContext() {
  if (window.TENANT_CONFIG && window.TENANT_CONFIG.tenant_id) {
    return window.TENANT_CONFIG.tenant_id;
  }
  return "wrennon";
}

function getAuthToken() {
  const tid = getActiveTenantContext();
  const t = localStorage.getItem("agent_token_" + tid) || _agentToken || localStorage.getItem("agent_token");
  if (t) return t;
  return "";
}

function getAuthHeaders(extra = {}) {
  const activeTenant = getActiveTenantContext();
  const headers = {
    "X-Wrennon-Client": "agent-dashboard",
    "X-Tenant-ID": activeTenant,
    ...extra,
  };
  const auth = getAuthToken();
  if (auth) {
    headers["Authorization"] = auth.startsWith("Bearer ") ? auth : `Bearer ${auth}`;
  }
  return headers;
}

let activeSection = "active"; // "attention" | "active" | "all"
const drafts = {};

// --- Elements ---
const loginScreen = document.getElementById("login-screen");
const dashboard = document.getElementById("dashboard");
const loginForm = document.getElementById("login-form");
const loginError = document.getElementById("login-error");
const logoutBtn = document.getElementById("logout-btn");
const connectionDot = document.getElementById("connection-dot");
const sectionTabs = document.querySelectorAll(".tab");
const conversationList = document.getElementById("conversation-list");
const attentionCount = document.getElementById("attention-count");
const activeCount = document.getElementById("active-count");
const emptyState = document.getElementById("empty-state");
const activeConversationEl = document.getElementById("active-conversation");
const conversationEmail = document.getElementById("conversation-email");
const agentMessages = document.getElementById("agent-messages");
const agentInput = document.getElementById("agent-message-input");

function initConversationListScrollbar() {
  if (!conversationList) return;
  const sidebar = document.getElementById("sidebar");
  if (!sidebar || sidebar.querySelector(".conversation-list-scrollbar")) return;

  const scrollbar = document.createElement("div");
  scrollbar.className = "conversation-list-scrollbar";
  scrollbar.setAttribute("role", "scrollbar");
  scrollbar.setAttribute("aria-label", "Conversation list scroll position");
  scrollbar.setAttribute("aria-controls", "conversation-list");
  scrollbar.setAttribute("aria-orientation", "vertical");
  scrollbar.setAttribute("aria-valuemin", "0");
  scrollbar.setAttribute("aria-valuemax", "100");
  scrollbar.tabIndex = -1;

  const thumb = document.createElement("span");
  thumb.className = "conversation-list-scrollbar__thumb";
  scrollbar.appendChild(thumb);
  sidebar.appendChild(scrollbar);

  let hideTimer = 0;
  let isDragging = false;
  let dragOffset = 0;
  let thumbHeight = 0;

  const update = () => {
    const maxScroll = conversationList.scrollHeight - conversationList.clientHeight;
    const canScroll = conversationList.clientHeight > 0 && maxScroll > 1;
    scrollbar.classList.toggle("is-available", canScroll);
    scrollbar.tabIndex = canScroll ? 0 : -1;
    if (!canScroll) {
      scrollbar.style.height = "0px";
      scrollbar.removeAttribute("aria-valuenow");
      scrollbar.removeAttribute("aria-valuetext");
      return;
    }

    const sidebarRect = sidebar.getBoundingClientRect();
    const listRect = conversationList.getBoundingClientRect();
    const topInset = 7;
    const bottomInset = 12;
    const trackTop = Math.max(0, listRect.top - sidebarRect.top + topInset);
    const trackBottom = Math.min(sidebar.clientHeight, listRect.bottom - sidebarRect.top - bottomInset);
    const trackHeight = Math.max(0, trackBottom - trackTop);
    thumbHeight = Math.min(trackHeight, Math.max(26, trackHeight * conversationList.clientHeight / conversationList.scrollHeight));
    const thumbTravel = Math.max(0, trackHeight - thumbHeight);
    const scrollRatio = Math.min(1, Math.max(0, conversationList.scrollTop / maxScroll));

    scrollbar.style.top = `${trackTop}px`;
    scrollbar.style.height = `${trackHeight}px`;
    thumb.style.height = `${thumbHeight}px`;
    thumb.style.transform = `translateY(${thumbTravel * scrollRatio}px)`;
    scrollbar.setAttribute("aria-valuenow", String(Math.round(scrollRatio * 100)));
    scrollbar.setAttribute("aria-valuetext", `${Math.round(scrollRatio * 100)}%`);
  };

  const reveal = () => {
    update();
    if (!scrollbar.classList.contains("is-available")) return;
    scrollbar.classList.add("is-visible");
    window.clearTimeout(hideTimer);
    hideTimer = window.setTimeout(() => scrollbar.classList.remove("is-visible"), 850);
  };

  conversationList.addEventListener("scroll", reveal, { passive: true });

  scrollbar.addEventListener("pointerdown", (event) => {
    if (!scrollbar.classList.contains("is-available")) return;
    event.preventDefault();
    update();
    const bounds = scrollbar.getBoundingClientRect();
    const thumbBounds = thumb.getBoundingClientRect();
    const onThumb = event.target === thumb;
    dragOffset = onThumb ? event.clientY - thumbBounds.top : thumbHeight / 2;
    if (!onThumb) {
      const travel = Math.max(1, bounds.height - thumbHeight);
      const nextTop = Math.min(travel, Math.max(0, event.clientY - bounds.top - dragOffset));
      conversationList.scrollTop = (nextTop / travel) * (conversationList.scrollHeight - conversationList.clientHeight);
    }
    isDragging = true;
    scrollbar.classList.add("is-dragging");
    scrollbar.setPointerCapture(event.pointerId);
    reveal();
  });

  scrollbar.addEventListener("pointermove", (event) => {
    if (!isDragging) return;
    const bounds = scrollbar.getBoundingClientRect();
    const travel = Math.max(1, bounds.height - thumbHeight);
    const nextTop = Math.min(travel, Math.max(0, event.clientY - bounds.top - dragOffset));
    conversationList.scrollTop = (nextTop / travel) * (conversationList.scrollHeight - conversationList.clientHeight);
    reveal();
  });

  const stopDragging = () => {
    isDragging = false;
    scrollbar.classList.remove("is-dragging");
  };
  scrollbar.addEventListener("pointerup", stopDragging);
  scrollbar.addEventListener("pointercancel", stopDragging);
  scrollbar.addEventListener("lostpointercapture", stopDragging);

  scrollbar.addEventListener("keydown", (event) => {
    const page = Math.max(48, conversationList.clientHeight * 0.85);
    let next = null;
    if (event.key === "ArrowDown") next = conversationList.scrollTop + 40;
    else if (event.key === "ArrowUp") next = conversationList.scrollTop - 40;
    else if (event.key === "PageDown") next = conversationList.scrollTop + page;
    else if (event.key === "PageUp") next = conversationList.scrollTop - page;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = conversationList.scrollHeight;
    if (next === null) return;
    event.preventDefault();
    conversationList.scrollTop = next;
    reveal();
  });

  const contentObserver = new MutationObserver(update);
  contentObserver.observe(conversationList, { childList: true, subtree: true, characterData: true });
  if (typeof ResizeObserver === "function") {
    const resizeObserver = new ResizeObserver(update);
    resizeObserver.observe(conversationList);
    resizeObserver.observe(sidebar);
  }
  window.addEventListener("resize", update, { passive: true });
  requestAnimationFrame(update);
}

initConversationListScrollbar();

// --- Agent Preferences ---
let agentSuggestionsEnabled = true;

function updateSuggestionsUI() {
  const pill = document.getElementById("current-suggestions-pill");
  if (pill) {
    pill.textContent = agentSuggestionsEnabled ? "On" : "Off";
  }
  const switchEl = document.getElementById("settings-suggestions-switch");
  if (switchEl) {
    switchEl.checked = !!agentSuggestionsEnabled;
  }
  const statusEl = document.getElementById("settings-suggestions-status-pill");
  if (statusEl) {
    statusEl.textContent = agentSuggestionsEnabled ? "Synced to profile" : "Paused";
    statusEl.className = agentSuggestionsEnabled
      ? "ag-status-pill ag-status-pill--accent"
      : "ag-status-pill";
  }
}

async function setSuggestionsEnabled(enabled, saveToBackend = true) {
  agentSuggestionsEnabled = !!enabled;
  updateSuggestionsUI();
  const currentUsername = localStorage.getItem("agent_username") || "default";
  localStorage.setItem("agent_suggestions_enabled_" + currentUsername, agentSuggestionsEnabled ? "true" : "false");

  if (saveToBackend) {
    try {
      await authedFetch("/agent/preferences", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ suggestions_enabled: agentSuggestionsEnabled })
      });
    } catch (err) {
      console.error("Failed to save suggestions preference", err);
    }
  }
}

// Initialize preference from local storage for current agent
const initialSavedUsername = localStorage.getItem("agent_username");
if (initialSavedUsername) {
  const localPref = localStorage.getItem("agent_suggestions_enabled_" + initialSavedUsername);
  agentSuggestionsEnabled = localPref !== "false";
} else {
  agentSuggestionsEnabled = true;
}

// ── Audio & Notification Chimes ──────────────────────────────────
function playChime(type = "message", forcePreview = false) {
  if (!forcePreview) {
    const soundEnabled = localStorage.getItem("wrennon_sound_notifications") !== "false";
    if (!soundEnabled) return;
    if (type === "urgent" && localStorage.getItem("wrennon_urgent_sound") === "false") return;
  }

  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    if (ctx.state === "suspended") {
      ctx.resume();
    }
    const now = ctx.currentTime;

    if (type === "urgent") {
      // 2-tone alert chime (F5 to A5)
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(698.46, now); // F5
      osc.frequency.exponentialRampToValueAtTime(880.00, now + 0.14); // A5
      gain.gain.setValueAtTime(0.18, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.42);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.42);
    } else {
      // Soft executive 3-tone arpeggio (E5, G#5, B5)
      const notes = [659.25, 830.61, 987.77];
      notes.forEach((freq, i) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        const startTime = now + (i * 0.07);
        osc.frequency.setValueAtTime(freq, startTime);
        gain.gain.setValueAtTime(0.12, startTime);
        gain.gain.exponentialRampToValueAtTime(0.001, startTime + 0.38);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(startTime);
        osc.stop(startTime + 0.38);
      });
    }
  } catch (err) {
    console.debug("Web Audio chime notice:", err);
  }
}

function updateSettingsLiveClock() {
  const clockEl = document.getElementById("settings-live-clock");
  const tzEl = document.getElementById("settings-live-timezone");
  if (!clockEl) return;
  
  const now = new Date();
  const format = localStorage.getItem("wrennon_time_format") || "12h";
  let timeStr = "";
  if (format === "24h") {
    timeStr = now.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } else {
    timeStr = now.toLocaleTimeString([], { hour12: true, hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }
  
  const dateStr = now.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric", year: "numeric" });
  clockEl.textContent = `${dateStr} · ${timeStr}`;
  
  if (tzEl) {
    try {
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "Local Time";
      const offsetMinutes = -now.getTimezoneOffset();
      const offsetHours = Math.floor(Math.abs(offsetMinutes) / 60);
      const offsetMins = Math.abs(offsetMinutes) % 60;
      const gmtSign = offsetMinutes >= 0 ? "+" : "-";
      const gmtStr = `GMT${gmtSign}${offsetHours.toString().padStart(2, '0')}:${offsetMins.toString().padStart(2, '0')}`;
      tzEl.textContent = `${tz} (${gmtStr})`;
    } catch (e) {
      tzEl.textContent = "Local System Timezone";
    }
  }
}

function syncAgentMetadata(data) {
  if (!data || typeof data !== "object") return;
  if (data.username) localStorage.setItem("agent_username", data.username);
  if (data.role) localStorage.setItem("agent_role", data.role);
  if (data.employee_id) localStorage.setItem("agent_employee_id", data.employee_id);
  else if ("employee_id" in data) localStorage.removeItem("agent_employee_id");
  if (data.full_name) localStorage.setItem("agent_full_name", data.full_name);
  else if ("full_name" in data) localStorage.removeItem("agent_full_name");
  if (data.dp_url) localStorage.setItem("agent_dp_url", data.dp_url);
  else if ("dp_url" in data) localStorage.removeItem("agent_dp_url");
  if (typeof data.totp_enabled === "boolean") {
    localStorage.setItem("agent_totp_enabled", data.totp_enabled ? "true" : "false");
  }
  if (typeof data.can_manage_api_keys === "boolean") {
    localStorage.setItem("agent_can_manage_api_keys", data.can_manage_api_keys ? "true" : "false");
  }
  if (typeof window.syncSettingsAccountInfo === "function") window.syncSettingsAccountInfo();
  if (typeof window.update2FAStatusUI === "function") window.update2FAStatusUI();
  if (typeof window.updateApiKeysAccessUI === "function") window.updateApiKeysAccessUI();
  if (typeof window.updateAdminShortcutVisibility === "function") window.updateAdminShortcutVisibility();
}

function syncSettingsAccountInfo() {
  const avatar = document.getElementById("settings-agent-avatar");
  const initialsEl = document.getElementById("settings-agent-initials");
  const nameEl = document.getElementById("settings-agent-name");
  const roleEl = document.getElementById("settings-agent-role");
  const userEl = document.getElementById("settings-agent-username");
  const empEl = document.getElementById("settings-agent-empid");
  const profileDp = document.getElementById("agent-profile-dp");
  const profileName = document.getElementById("profile-dropdown-name");
  const profileRole = document.getElementById("profile-dropdown-role");

  const fullName = localStorage.getItem("agent_full_name");
  const username = localStorage.getItem("agent_username");
  const role = localStorage.getItem("agent_role");
  const empId = localStorage.getItem("agent_employee_id");
  const displayName = (fullName && fullName !== "null" ? fullName : "") || username || (profileName && profileName.textContent) || "Active Agent";
  const dp = localStorage.getItem("agent_dp_url");

  if (avatar && initialsEl) {
    if (dp && dp !== "null") {
      avatar.src = dp;
      avatar.classList.remove("hidden");
      initialsEl.classList.add("hidden");
    } else {
      avatar.classList.add("hidden");
      initialsEl.classList.remove("hidden");
      initialsEl.textContent = avatarInitials(displayName);
    }
  } else if (avatar) {
    const fallbackDp = dp || (profileDp && profileDp.src);
    if (fallbackDp) avatar.src = fallbackDp;
  }
  if (nameEl) nameEl.textContent = displayName;
  const navFallback = document.getElementById("agent-profile-fallback");
  if (navFallback) navFallback.textContent = avatarInitials(displayName);
  if (roleEl) {
    const rawRole = role || (profileRole && profileRole.textContent) || "agent";
    roleEl.textContent = rawRole.charAt(0).toUpperCase() + rawRole.slice(1);
  }
  if (userEl) userEl.textContent = username ? `@${username}` : "@agent";
  if (empEl) empEl.textContent = empId && empId !== "null" ? `ID ${empId}` : "Standard Workstation";
}
window.syncSettingsAccountInfo = syncSettingsAccountInfo;

function updateDesktopNotifUI() {
  const badge = document.getElementById("settings-desktop-notif-badge");
  const text = document.getElementById("settings-desktop-notif-text");
  const btn = document.getElementById("settings-req-desktop-notif-btn");
  const testBtn = document.getElementById("settings-test-desktop-notif-btn");
  if (!badge || !text) return;
  if (!window.Notification) {
    badge.className = "ag-status-pill";
    text.textContent = "Unsupported";
    if (btn) { btn.textContent = "Not Supported"; btn.disabled = true; }
    if (testBtn) testBtn.classList.add("hidden");
    return;
  }
  const perm = Notification.permission;
  if (perm === "granted") {
    badge.className = "ag-status-pill granted";
    text.textContent = "Enabled";
    if (btn) {
      btn.textContent = "Permission Granted";
      btn.disabled = true;
    }
    if (testBtn) testBtn.classList.remove("hidden");
  } else if (perm === "denied") {
    badge.className = "ag-status-pill denied";
    text.textContent = "Blocked in Browser";
    if (btn) {
      btn.textContent = "Blocked by Browser";
      btn.disabled = true;
    }
    if (testBtn) testBtn.classList.add("hidden");
  } else {
    badge.className = "ag-status-pill";
    text.textContent = "Not Enabled";
    if (btn) {
      btn.textContent = "Enable Alerts";
      btn.disabled = false;
    }
    if (testBtn) testBtn.classList.add("hidden");
  }
}

function flashSettingsFooterStatus(msg) {
  const el = document.getElementById("settings-footer-status-text");
  if (!el) return;
  el.textContent = msg;
  clearTimeout(window.__settingsStatusTimer);
  window.__settingsStatusTimer = setTimeout(() => {
    el.textContent = "All preferences saved automatically";
  }, 2400);
}

function setAgentPresenceStatus(status) {
  const normalized = ["online", "away", "offline"].includes(status) ? status : "online";
  localStorage.setItem("wrennon_agent_presence", normalized);

  document.querySelectorAll("#profile-dropdown .status-option").forEach(opt => {
    const active = opt.dataset.status === normalized;
    opt.classList.toggle("active", active);
    opt.setAttribute("aria-checked", active ? "true" : "false");
    const svg = opt.querySelector(".status-check");
    if (svg) svg.style.display = active ? "block" : "none";
  });

  document.querySelectorAll(".settings-presence-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.status === normalized);
  });

  const dot = document.getElementById("connection-dot");
  if (dot) {
    dot.classList.remove("dot--online", "dot--offline", "dot--away");
    dot.style.backgroundColor = "";
    if (normalized === "online") {
      dot.classList.add("dot--online");
      dot.title = "Online (Available)";
    } else if (normalized === "away") {
      dot.classList.add("dot--away");
      dot.title = "Away (Break)";
    } else {
      dot.classList.add("dot--offline");
      dot.title = "Offline (Hidden)";
    }
  }
}

function setupSettingsModal() {
  const modal = document.getElementById("settings-modal");
  if (!modal) return;
  let settingsReturnFocus = null;
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  const modLabel = isMac ? "⌘" : "Ctrl";
  const searchKbd = document.getElementById("settings-search-kbd");
  if (searchKbd) searchKbd.textContent = `${modLabel} F`;
  modal.querySelectorAll(".ag-mod-key").forEach(el => { el.textContent = modLabel; });

  const searchInput = document.getElementById("settings-search-input");
  const searchClear = document.getElementById("settings-search-clear");
  const settingsNavItems = Array.from(modal.querySelectorAll(".settings-nav-item[data-settings-tab]"));
  const settingsPanels = Array.from(modal.querySelectorAll(".settings-panel[data-settings-panel]"));
  settingsNavItems.forEach((item) => {
    const tab = item.dataset.settingsTab;
    const panel = settingsPanels.find((candidate) => candidate.dataset.settingsPanel === tab);
    if (!panel) return;
    item.id ||= `settings-nav-${tab}`;
    panel.id ||= `settings-panel-${tab}`;
    item.setAttribute("aria-controls", panel.id);
    panel.setAttribute("role", "region");
    panel.setAttribute("aria-labelledby", item.id);
  });

  function syncSettingsControlsState() {
    const density = localStorage.getItem("wrennon_density") === "compact" ? "compact" : "comfortable";
    document.documentElement.classList.toggle("density-compact", density === "compact");
    modal.querySelectorAll(".density-btn").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.density === density);
    });

    const widgetTheme = localStorage.getItem("wrennon_widget_theme") || "widget-default";
    modal.querySelectorAll(".widget-theme-btn").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.widgetTheme === widgetTheme);
    });

    const copilotMode = localStorage.getItem("wrennon_copilot_mode") || "replace";
    modal.querySelectorAll(".copilot-mode-btn").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.copilotMode === copilotMode);
    });

    const soundToggleEl = document.getElementById("settings-sound-toggle");
    if (soundToggleEl) soundToggleEl.checked = localStorage.getItem("wrennon_sound_notifications") !== "false";
    const urgentEl = document.getElementById("settings-urgent-sound-toggle");
    if (urgentEl) urgentEl.checked = localStorage.getItem("wrennon_urgent_sound") !== "false";
    const autoscrollEl = document.getElementById("settings-autoscroll-toggle");
    if (autoscrollEl) autoscrollEl.checked = localStorage.getItem("wrennon_autoscroll") !== "false";
    const macroEl = document.getElementById("settings-macro-autocomplete");
    if (macroEl) macroEl.checked = localStorage.getItem("wrennon_macro_autocomplete") !== "false";
    const confirmResolveEl = document.getElementById("settings-confirm-resolve-toggle");
    if (confirmResolveEl) confirmResolveEl.checked = localStorage.getItem("wrennon_confirm_resolve") === "true";

    updateTimeFormatUI(getTimeFormatSetting());
    setAgentPresenceStatus(localStorage.getItem("wrennon_agent_presence") || "online");

    const resolvedLabel = document.getElementById("settings-system-resolved-label");
    if (resolvedLabel) {
      const osDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
      resolvedLabel.textContent = `(Currently ${osDark ? "Matte Black" : "Soft Mono"})`;
    }
  }

  window.updateAdminShortcutVisibility = function() {
    const adminShortcut = document.getElementById("settings-admin-shortcut");
    const role = localStorage.getItem("agent_role");
    if (adminShortcut) {
      adminShortcut.classList.toggle("hidden", role !== "manager" && role !== "admin");
    }
  };

  window.updateApiKeysAccessUI = function() {
    const role = localStorage.getItem("agent_role");
    const explicit = localStorage.getItem("agent_can_manage_api_keys");
    const allowed = explicit === "true" || role === "admin" || role === "manager";
    const banner = document.getElementById("api-keys-permission-banner");
    const creator = document.getElementById("api-keys-creator-section");
    if (banner) banner.classList.toggle("hidden", allowed);
    if (creator) creator.classList.toggle("hidden", !allowed);
  };

  window.update2FAStatusUI = function() {
    const enabled = localStorage.getItem("agent_totp_enabled") === "true";
    const badge = document.getElementById("settings-2fa-status-badge");
    const btn = document.getElementById("settings-2fa-toggle-btn");
    const currentCodeWrap = document.getElementById("settings-2fa-current-code-wrap");
    if (badge) {
      badge.textContent = enabled ? "Enabled" : "Not Enabled";
      badge.className = enabled ? "ag-status-pill granted" : "ag-status-pill";
    }
    if (btn) btn.textContent = enabled ? "Rotate 2FA Key" : "Set Up 2FA";
    if (currentCodeWrap) currentCodeWrap.classList.toggle("hidden", !enabled);
  };

  window.openSettingsModal = function(tabName = "appearance") {
    const normalizedTab = tabName === "execution" ? "workspace" : tabName;
    const isOpening = modal.classList.contains("hidden") || modal.style.display === "none";
    if (isOpening) {
      settingsReturnFocus = document.activeElement;
      if (searchInput?.value) {
        searchInput.value = "";
        searchInput.dispatchEvent(new Event("input"));
      }
    }
    modal.classList.remove("hidden");
    modal.style.display = "flex";
    const menuBtn = document.getElementById("theme-menu-btn");
    if (menuBtn) menuBtn.setAttribute("aria-expanded", "true");

    if (normalizedTab) {
      const navItems = modal.querySelectorAll(".settings-nav-item[data-settings-tab]");
      const panels = modal.querySelectorAll(".settings-panel");
      navItems.forEach(item => {
        item.classList.toggle("active", item.dataset.settingsTab === normalizedTab);
        if (item.dataset.settingsTab === normalizedTab) item.setAttribute("aria-current", "page");
        else item.removeAttribute("aria-current");
      });
      panels.forEach(panel => {
        panel.classList.toggle("active", panel.dataset.settingsPanel === normalizedTab);
      });
      const scroller = document.getElementById("settings-content-container");
      if (scroller) scroller.scrollTop = 0;
      if (normalizedTab === "api-keys" && typeof window.loadApiKeys === "function") {
        window.loadApiKeys();
      }
    }
    syncSettingsAccountInfo();
    syncSettingsControlsState();
    updateDesktopNotifUI();
    updateSettingsLiveClock();
    updateSuggestionsUI();
    window.update2FAStatusUI();
    window.updateApiKeysAccessUI();
    window.updateAdminShortcutVisibility();
    window.requestAnimationFrame(() => searchInput?.focus());
  };

  window.closeSettingsModal = function() {
    modal.classList.add("hidden");
    modal.style.display = "none";
    const menuBtn = document.getElementById("theme-menu-btn");
    if (menuBtn) menuBtn.setAttribute("aria-expanded", "false");
    if (settingsReturnFocus && typeof settingsReturnFocus.focus === "function") settingsReturnFocus.focus();
    settingsReturnFocus = null;
  };

  document.getElementById("settings-modal-close-btn")?.addEventListener("click", (e) => {
    e.preventDefault();
    window.closeSettingsModal();
  });
  document.getElementById("settings-done-btn")?.addEventListener("click", (e) => {
    e.preventDefault();
    window.closeSettingsModal();
  });

  // Backdrop click to close
  modal.addEventListener("click", (e) => {
    if (e.target === modal) {
      window.closeSettingsModal();
    }
  });
  modal.addEventListener("keydown", (e) => {
    if (e.key !== "Tab") return;
    const focusable = Array.from(modal.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])'))
      .filter((el) => el.getClientRects().length > 0 && !el.closest(".hidden"));
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (e.shiftKey && (document.activeElement === first || !modal.contains(document.activeElement))) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (document.activeElement === last || !modal.contains(document.activeElement))) {
      e.preventDefault();
      first.focus();
    }
  });

  settingsNavItems.forEach(btn => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const targetTab = btn.getAttribute("data-settings-tab");
      if (targetTab) {
        if (searchInput?.value) {
          searchInput.value = "";
          searchInput.dispatchEvent(new Event("input"));
        }
        window.openSettingsModal(targetTab);
      }
    });
  });

  document.getElementById("settings-admin-shortcut")?.addEventListener("click", () => {
    window.closeSettingsModal();
    window.location.href = "admin_dashboard.html?v=" + Date.now();
  });

  // Keyboard shortcut: Ctrl+, or Cmd+,
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === ",") {
      if (document.getElementById("login-screen") && !document.getElementById("login-screen").classList.contains("hidden")) return;
      e.preventDefault();
      if (!modal.classList.contains("hidden") && modal.style.display !== "none") {
        window.closeSettingsModal();
      } else {
        window.openSettingsModal("appearance");
      }
    } else if (e.key === "Escape") {
      if (!modal.classList.contains("hidden") && modal.style.display !== "none") {
        window.closeSettingsModal();
      }
    }
  });

  // Clock interval
  setInterval(updateSettingsLiveClock, 1000);
  updateSettingsLiveClock();

  // Density buttons
  modal.querySelectorAll(".density-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      const density = btn.dataset.density === "compact" ? "compact" : "comfortable";
      localStorage.setItem("wrennon_density", density);
      document.documentElement.classList.toggle("density-compact", density === "compact");
      modal.querySelectorAll(".density-btn").forEach(b => b.classList.toggle("active", b === btn));
      flashSettingsFooterStatus(`Density set to ${density}`);
    });
  });

  // Widget theme segmented buttons
  modal.querySelectorAll(".widget-theme-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      const val = btn.dataset.widgetTheme || "widget-default";
      localStorage.setItem("wrennon_widget_theme", val);
      modal.querySelectorAll(".widget-theme-btn").forEach(b => b.classList.toggle("active", b === btn));
      flashSettingsFooterStatus("Customer widget theme updated");
    });
  });

  // Copilot insertion mode buttons
  modal.querySelectorAll(".copilot-mode-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.copilotMode === "append" ? "append" : "replace";
      localStorage.setItem("wrennon_copilot_mode", mode);
      modal.querySelectorAll(".copilot-mode-btn").forEach(b => b.classList.toggle("active", b === btn));
      flashSettingsFooterStatus(`Copilot mode set to ${mode}`);
    });
  });

  // Notification audio controls
  const soundToggle = document.getElementById("settings-sound-toggle");
  if (soundToggle) {
    soundToggle.checked = localStorage.getItem("wrennon_sound_notifications") !== "false";
    soundToggle.addEventListener("change", () => {
      localStorage.setItem("wrennon_sound_notifications", soundToggle.checked ? "true" : "false");
      flashSettingsFooterStatus(soundToggle.checked ? "Inbound sound enabled" : "Inbound sound muted");
    });
  }

  const urgentSoundToggle = document.getElementById("settings-urgent-sound-toggle");
  if (urgentSoundToggle) {
    urgentSoundToggle.checked = localStorage.getItem("wrennon_urgent_sound") !== "false";
    urgentSoundToggle.addEventListener("change", () => {
      localStorage.setItem("wrennon_urgent_sound", urgentSoundToggle.checked ? "true" : "false");
      flashSettingsFooterStatus(urgentSoundToggle.checked ? "Urgent alert enabled" : "Urgent alert muted");
    });
  }

  document.getElementById("settings-test-chime-btn")?.addEventListener("click", () => playChime("message", true));
  document.getElementById("settings-test-urgent-chime-btn")?.addEventListener("click", () => playChime("urgent", true));

  document.getElementById("settings-req-desktop-notif-btn")?.addEventListener("click", async () => {
    if (window.Notification) {
      await Notification.requestPermission();
      updateDesktopNotifUI();
      flashSettingsFooterStatus("Notification permission updated");
    }
  });

  document.getElementById("settings-test-desktop-notif-btn")?.addEventListener("click", () => {
    if (window.Notification && Notification.permission === "granted") {
      new Notification("Wrennon Workspace Test", {
        body: "Desktop alerts are working cleanly for incoming customer messages.",
        icon: "images/default-avatar.png"
      });
      flashSettingsFooterStatus("Test desktop notification sent");
    }
  });

  // AI suggestions switch
  document.getElementById("settings-suggestions-switch")?.addEventListener("change", (e) => {
    setSuggestionsEnabled(e.target.checked, true);
    flashSettingsFooterStatus("AI Copilot preference synced");
  });

  // Auto-scroll toggle
  const autoscrollToggle = document.getElementById("settings-autoscroll-toggle");
  if (autoscrollToggle) {
    autoscrollToggle.checked = localStorage.getItem("wrennon_autoscroll") !== "false";
    autoscrollToggle.addEventListener("change", () => {
      localStorage.setItem("wrennon_autoscroll", autoscrollToggle.checked ? "true" : "false");
      flashSettingsFooterStatus(autoscrollToggle.checked ? "Auto-scroll enabled" : "Auto-scroll paused");
    });
  }

  // Macro & mention popup toggle
  const macroToggle = document.getElementById("settings-macro-autocomplete");
  if (macroToggle) {
    macroToggle.checked = localStorage.getItem("wrennon_macro_autocomplete") !== "false";
    macroToggle.addEventListener("change", () => {
      localStorage.setItem("wrennon_macro_autocomplete", macroToggle.checked ? "true" : "false");
      if (!macroToggle.checked) document.getElementById("slash-command-popup")?.classList.remove("active");
      flashSettingsFooterStatus("Composer autocomplete updated");
    });
  }

  // Confirm before resolving toggle
  const confirmResolveToggle = document.getElementById("settings-confirm-resolve-toggle");
  if (confirmResolveToggle) {
    confirmResolveToggle.checked = localStorage.getItem("wrennon_confirm_resolve") === "true";
    confirmResolveToggle.addEventListener("change", () => {
      localStorage.setItem("wrennon_confirm_resolve", confirmResolveToggle.checked ? "true" : "false");
      flashSettingsFooterStatus("Resolve confirmation preference saved");
    });
  }

  // Bulk multi-select quick launcher
  document.getElementById("settings-toggle-bulk-btn")?.addEventListener("click", () => {
    window.closeSettingsModal();
    if (typeof window.switchView === "function") window.switchView("conversations");
    document.getElementById("sidebar")?.classList.add("bulk-mode-active");
    if (window.showToast) window.showToast("Multi-select mode enabled in your inbox.", "info");
  });

  // Shortcuts launchers
  document.getElementById("settings-open-cmdk-btn")?.addEventListener("click", () => {
    window.closeSettingsModal();
    if (typeof window.openCommandPalette === "function") window.openCommandPalette();
  });
  document.getElementById("settings-open-help-btn")?.addEventListener("click", () => {
    window.closeSettingsModal();
    if (typeof window.openShortcutHelp === "function") window.openShortcutHelp();
  });

  // Refresh API keys & show revoked filter
  document.getElementById("settings-refresh-keys-btn")?.addEventListener("click", () => {
    if (typeof window.loadApiKeys === "function") window.loadApiKeys();
  });
  document.getElementById("api-keys-show-revoked")?.addEventListener("change", () => {
    if (typeof window.loadApiKeys === "function") window.loadApiKeys();
  });

  // Settings logout button
  document.getElementById("settings-logout-btn")?.addEventListener("click", () => {
    window.closeSettingsModal();
    if (typeof logout === "function") logout();
  });

  // Presence status buttons in Settings Modal
  modal.querySelectorAll(".settings-presence-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      setAgentPresenceStatus(btn.dataset.status);
      flashSettingsFooterStatus(`Queue status set to ${btn.dataset.status}`);
    });
  });

  // Two-Factor Authentication enrollment & rotation
  const twoFaDrawer = document.getElementById("settings-2fa-setup-panel");
  const twoFaToggleBtn = document.getElementById("settings-2fa-toggle-btn");
  const twoFaStartBtn = document.getElementById("settings-2fa-start-btn");
  const twoFaCancelBtn = document.getElementById("settings-2fa-cancel-btn");
  const twoFaVerifyBox = document.getElementById("settings-2fa-verify-step");
  const twoFaFeedback = document.getElementById("settings-2fa-feedback");
  let currentTotpUri = "";

  function set2FAFeedback(msg, kind = "info") {
    if (!twoFaFeedback) return;
    if (!msg) {
      twoFaFeedback.classList.add("hidden");
      twoFaFeedback.textContent = "";
      return;
    }
    twoFaFeedback.textContent = msg;
    twoFaFeedback.className = "ag-2fa-feedback" + (kind === "error" ? " is-error" : kind === "success" ? " is-success" : "");
    twoFaFeedback.classList.remove("hidden");
  }

  twoFaToggleBtn?.addEventListener("click", () => {
    if (!twoFaDrawer) return;
    const willOpen = twoFaDrawer.classList.contains("hidden");
    twoFaDrawer.classList.toggle("hidden", !willOpen);
    set2FAFeedback("");
    if (willOpen) {
      window.update2FAStatusUI();
      document.getElementById("settings-2fa-password")?.focus();
    }
  });

  twoFaCancelBtn?.addEventListener("click", () => {
    twoFaDrawer?.classList.add("hidden");
    twoFaVerifyBox?.classList.add("hidden");
    set2FAFeedback("");
    const pwd = document.getElementById("settings-2fa-password");
    const cur = document.getElementById("settings-2fa-current-code");
    const ver = document.getElementById("settings-2fa-verify-code");
    if (pwd) pwd.value = "";
    if (cur) cur.value = "";
    if (ver) ver.value = "";
  });

  twoFaStartBtn?.addEventListener("click", async () => {
    const current_password = document.getElementById("settings-2fa-password")?.value || "";
    const code = document.getElementById("settings-2fa-current-code")?.value.trim() || null;
    if (!current_password) {
      set2FAFeedback("Please enter your current password to continue.", "error");
      return;
    }
    set2FAFeedback("");
    twoFaStartBtn.disabled = true;
    twoFaStartBtn.textContent = "Generating...";
    try {
      const res = await fetch(`${API_BASE}/agent/2fa/setup`, {
        method: "POST",
        credentials: "include",
        headers: getAuthHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ current_password, code })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        set2FAFeedback(data.detail || "Unable to initiate 2FA setup.", "error");
        return;
      }
      currentTotpUri = data.uri || "";
      let secret = "";
      try {
        const parsed = new URL(currentTotpUri);
        secret = parsed.searchParams.get("secret") || "";
      } catch (_) {
        const m = currentTotpUri.match(/secret=([A-Z2-7]+)/i);
        secret = m ? m[1] : "";
      }
      const secretEl = document.getElementById("settings-2fa-secret");
      if (secretEl) secretEl.textContent = secret || currentTotpUri;
      twoFaVerifyBox?.classList.remove("hidden");
      set2FAFeedback("Add this key to your authenticator app, then enter the 6-digit verification code below.", "info");
      document.getElementById("settings-2fa-verify-code")?.focus();
    } catch (err) {
      set2FAFeedback("Network error while starting 2FA setup.", "error");
    } finally {
      twoFaStartBtn.disabled = false;
      twoFaStartBtn.textContent = "Generate Setup Key";
    }
  });

  document.getElementById("settings-2fa-copy-secret")?.addEventListener("click", () => {
    const secret = document.getElementById("settings-2fa-secret")?.textContent || "";
    if (secret && secret !== "—") {
      navigator.clipboard?.writeText(secret);
      set2FAFeedback("Manual secret key copied to clipboard.", "success");
    }
  });

  document.getElementById("settings-2fa-copy-uri")?.addEventListener("click", () => {
    if (currentTotpUri) {
      navigator.clipboard?.writeText(currentTotpUri);
      set2FAFeedback("otpauth:// provisioning URI copied to clipboard.", "success");
    }
  });

  document.getElementById("settings-2fa-confirm-btn")?.addEventListener("click", async () => {
    const code = document.getElementById("settings-2fa-verify-code")?.value.trim() || "";
    if (!code) {
      set2FAFeedback("Enter the 6-digit code from your authenticator app.", "error");
      return;
    }
    const confirmBtn = document.getElementById("settings-2fa-confirm-btn");
    if (confirmBtn) { confirmBtn.disabled = true; confirmBtn.textContent = "Verifying..."; }
    try {
      const res = await fetch(`${API_BASE}/agent/2fa/verify`, {
        method: "POST",
        credentials: "include",
        headers: getAuthHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ code })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        set2FAFeedback(data.detail || "Invalid 2FA verification code.", "error");
        return;
      }
      localStorage.setItem("agent_totp_enabled", "true");
      window.update2FAStatusUI();
      twoFaVerifyBox?.classList.add("hidden");
      set2FAFeedback("Two-factor authentication is now enabled for your account.", "success");
      if (window.showToast) window.showToast("Two-factor authentication enabled.", "success");
      flashSettingsFooterStatus("2FA verified and enabled");
    } catch (err) {
      set2FAFeedback("Network error verifying 2FA code.", "error");
    } finally {
      if (confirmBtn) { confirmBtn.disabled = false; confirmBtn.textContent = "Verify & Activate"; }
    }
  });

  // Reset to Defaults
  document.getElementById("settings-reset-defaults-btn")?.addEventListener("click", () => {
    localStorage.setItem("wrennon_theme", "system");
    localStorage.setItem("wrennon_widget_theme", "widget-default");
    localStorage.setItem("wrennon_density", "comfortable");
    localStorage.setItem("wrennon_autoscroll", "true");
    localStorage.setItem("wrennon_macro_autocomplete", "true");
    localStorage.setItem("wrennon_confirm_resolve", "false");
    localStorage.setItem("wrennon_copilot_mode", "replace");
    localStorage.setItem("wrennon_sound_notifications", "true");
    localStorage.setItem("wrennon_urgent_sound", "true");
    applyTimeFormat("12h");
    if (typeof window.__applyWrennonTheme === "function") {
      window.__applyWrennonTheme("system");
    } else {
      const isDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
      document.documentElement.setAttribute("data-theme", isDark ? "dark-matte" : "light-mono");
    }
    syncSettingsControlsState();
    updateSettingsLiveClock();
    flashSettingsFooterStatus("Workspace preferences reset to defaults");
    if (window.showToast) window.showToast("Workspace preferences restored to defaults.", "info");
  });

  // Live Search Filter
  if (searchInput) {
    searchInput.setAttribute("aria-controls", "settings-content-container");
    let tabBeforeSearch = null;
    searchInput.addEventListener("input", (e) => {
      const q = e.target.value.trim().toLowerCase();
      if (searchClear) searchClear.classList.toggle("hidden", !q);
      const emptyStateId = "settings-search-empty-state";
      document.getElementById(emptyStateId)?.remove();
      const matchedTabs = [];
      const searchable = ".ag-setting-row, .ag-theme-card, .ag-shortcut-line, .ag-shortcut-card, .ag-key-row, .ag-presence-pill";

      if (!q) {
        if (tabBeforeSearch) {
          const restoreTab = tabBeforeSearch;
          settingsNavItems.forEach((item) => {
            item.classList.toggle("active", item.dataset.settingsTab === restoreTab);
            if (item.dataset.settingsTab === restoreTab) item.setAttribute("aria-current", "page");
            else item.removeAttribute("aria-current");
          });
          settingsPanels.forEach((panel) => panel.classList.toggle("active", panel.dataset.settingsPanel === restoreTab));
        }
        settingsNavItems.forEach((item) => item.classList.remove("settings-search-hidden"));
        modal.querySelectorAll(".ag-nav-group-label").forEach((label) => label.classList.remove("settings-search-hidden"));
        settingsPanels.forEach((panel) => panel.querySelectorAll(searchable).forEach((item) => item.classList.remove("settings-search-hidden")));
        tabBeforeSearch = null;
        return;
      }

      if (!tabBeforeSearch) tabBeforeSearch = settingsNavItems.find((item) => item.classList.contains("active"))?.dataset.settingsTab || "appearance";
      settingsPanels.forEach((panel) => {
        const items = Array.from(panel.querySelectorAll(searchable));
        let panelMatches = false;
        if (items.length) {
          items.forEach((item) => {
            const match = (item.textContent || "").toLowerCase().includes(q);
            item.classList.toggle("settings-search-hidden", !match);
            if (match) panelMatches = true;
          });
        } else {
          panelMatches = (panel.textContent || "").toLowerCase().includes(q);
        }
        panel.classList.toggle("active", panelMatches);
        if (panelMatches) matchedTabs.push(panel.dataset.settingsPanel);
      });
      settingsNavItems.forEach((item) => {
        const match = matchedTabs.includes(item.dataset.settingsTab);
        item.classList.toggle("settings-search-hidden", !match);
        item.classList.toggle("active", match && item.dataset.settingsTab === matchedTabs[0]);
        if (match && item.dataset.settingsTab === matchedTabs[0]) item.setAttribute("aria-current", "page");
        else item.removeAttribute("aria-current");
      });
      modal.querySelectorAll(".ag-nav-group-label").forEach((label) => {
        let sibling = label.nextElementSibling;
        let hasVisibleItem = false;
        while (sibling && !sibling.classList.contains("ag-nav-group-label")) {
          if (sibling.classList.contains("ag-nav-item") && !sibling.classList.contains("settings-search-hidden")) hasVisibleItem = true;
          sibling = sibling.nextElementSibling;
        }
        label.classList.toggle("settings-search-hidden", !hasVisibleItem);
      });
      if (!matchedTabs.length) {
        const emptyState = document.createElement("div");
        emptyState.id = emptyStateId;
        emptyState.className = "ag-search-empty-state";
        emptyState.setAttribute("role", "status");
        emptyState.setAttribute("aria-live", "polite");
        emptyState.innerHTML = '<span class="ag-search-empty-icon" aria-hidden="true"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"></circle><path d="m20 20-4-4"></path></svg></span><strong>No matching settings</strong><span>Try searching for theme, time, notification, copilot, shortcut, API key, or 2FA.</span>';
        document.getElementById("settings-content-container")?.appendChild(emptyState);
      }
    });

    searchInput.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && searchInput.value) {
        e.stopPropagation();
        searchInput.value = "";
        searchInput.dispatchEvent(new Event("input"));
      }
    });

    searchClear?.addEventListener("click", () => {
      searchInput.value = "";
      searchInput.dispatchEvent(new Event("input"));
      searchInput.focus();
    });
  }

  // Ctrl+F / Cmd+F inside modal focuses search (Ctrl+, and Esc are handled above)
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f") {
      if (!modal.classList.contains("hidden") && modal.style.display !== "none") {
        e.preventDefault();
        if (searchInput) searchInput.focus();
      }
    }
  });
}

// ── Theme Management ───────────────────────────────────────────────
function setupThemeDropdown() {
  const menuBtn = document.getElementById("theme-menu-btn");
  const options = document.querySelectorAll(".theme-option[data-theme-value]");
  const timeFormatOptions = document.querySelectorAll(".time-format-option");

  function applyTheme(themeValue) {
    if (!themeValue) return;
    if (themeValue.startsWith("widget-")) {
      localStorage.setItem("wrennon_widget_theme", themeValue);
      document.querySelectorAll(".widget-theme-btn").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.widgetTheme === themeValue);
      });
    } else {
      // Map legacy names to modern verified theme suite
      if (themeValue === "light-professional" || themeValue === "light-neutral-gray") themeValue = "light-mono";
      else if (themeValue === "light-corporate-blue") themeValue = "light-chrome-grey";
      else if (themeValue === "dark-professional") themeValue = "dark-matte";
      else if (themeValue === "dark-navy") themeValue = "dark-chrome-grey";

      localStorage.setItem("wrennon_theme", themeValue);
      if (themeValue === "system") {
        const isDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
        document.documentElement.setAttribute("data-theme", isDark ? "dark-matte" : "light-mono");
      } else {
        document.documentElement.setAttribute("data-theme", themeValue);
      }

      if (window.refreshCharts) {
        setTimeout(window.refreshCharts, 50);
      }
    }

    options.forEach(opt => {
      if (opt.dataset.themeValue) {
        const isWidgetOpt = opt.dataset.themeValue.startsWith("widget-");
        const isWidgetTheme = themeValue.startsWith("widget-");
        if (isWidgetOpt === isWidgetTheme) {
          opt.classList.toggle("active", opt.dataset.themeValue === themeValue);
        }
      }
    });
  }
  window.__applyWrennonTheme = applyTheme;

  setupSettingsModal();

  if (menuBtn) {
    menuBtn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const profileDropdown = document.getElementById("profile-dropdown");
      if (profileDropdown) profileDropdown.classList.add("hidden");
      if (typeof window.openSettingsModal === "function") {
        window.openSettingsModal("appearance");
      }
    });
  }

  timeFormatOptions.forEach(opt => {
    opt.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const fmt = opt.dataset.timeFormat;
      if (fmt) {
        applyTimeFormat(fmt);
        updateSettingsLiveClock();
        flashSettingsFooterStatus(`Clock format set to ${fmt === "24h" ? "24-hour" : "12-hour"}`);
      }
    });
  });

  updateSuggestionsUI();

  options.forEach(opt => {
    opt.addEventListener("click", () => {
      if (!opt.dataset.themeValue) return;
      applyTheme(opt.dataset.themeValue);
      flashSettingsFooterStatus("Workspace theme updated");
    });
  });

  const currentTheme = localStorage.getItem("wrennon_theme") || "system";
  const currentWidgetTheme = localStorage.getItem("wrennon_widget_theme") || "widget-default";
  applyTheme(currentTheme);
  applyTheme(currentWidgetTheme);
  updateTimeFormatUI(getTimeFormatSetting());

  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", e => {
    if (localStorage.getItem("wrennon_theme") === "system") {
      document.documentElement.setAttribute("data-theme", e.matches ? "dark-matte" : "light-mono");
    }
    const resolvedLabel = document.getElementById("settings-system-resolved-label");
    if (resolvedLabel) {
      resolvedLabel.textContent = `(Currently ${e.matches ? "Matte Black" : "Soft Mono"})`;
    }
  });
}

function setupProfileDropdown() {
  const profileBtn = document.getElementById("agent-profile-btn");
  const dropdown = document.getElementById("profile-dropdown");
  const logoutBtn = document.getElementById("profile-logout-btn");

  if (!profileBtn || !dropdown) return;

  profileBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const willOpen = dropdown.classList.contains("hidden");
    profileBtn.setAttribute("aria-expanded", willOpen ? "true" : "false");

    const nameEl = document.getElementById("profile-dropdown-name");
    const roleEl = document.getElementById("profile-dropdown-role");
    const dpMenuEl = document.getElementById("profile-dropdown-dp");
    if (nameEl) {
      const fullName = localStorage.getItem("agent_full_name");
      const username = localStorage.getItem("agent_username");
      if (fullName && fullName !== "null") nameEl.textContent = fullName;
      else if (username) nameEl.textContent = username;
    }
    if (roleEl) {
      const role = localStorage.getItem("agent_role");
      if (role) roleEl.textContent = role;
    }
    if (dpMenuEl) {
      const dp = localStorage.getItem("agent_dp_url");
      if (dp && dp !== "null") dpMenuEl.src = dp;
      else dpMenuEl.src = "images/default-avatar.png?v=2";
    }

    dropdown.classList.toggle("hidden");
  });

  document.addEventListener("click", (e) => {
    if (!e.target.closest("#profile-dropdown") && !e.target.closest("#agent-profile-btn")) {
      dropdown.classList.add("hidden");
      profileBtn.setAttribute("aria-expanded", "false");
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      dropdown.classList.add("hidden");
      profileBtn.setAttribute("aria-expanded", "false");
    }
  });

  const closeProfilePopover = () => {
    dropdown.classList.add("hidden");
    profileBtn.setAttribute("aria-expanded", "false");
  };

  document.getElementById("profile-settings-btn")?.addEventListener("click", () => {
    closeProfilePopover();
    if (typeof window.openSettingsModal === "function") window.openSettingsModal("account");
  });

  document.getElementById("profile-appearance-btn")?.addEventListener("click", () => {
    closeProfilePopover();
    if (typeof window.openSettingsModal === "function") window.openSettingsModal("appearance");
  });

  document.getElementById("profile-help-btn")?.addEventListener("click", () => {
    closeProfilePopover();
    if (typeof window.openSettingsModal === "function") window.openSettingsModal("shortcuts");
  });

  if (logoutBtn) {
    logoutBtn.addEventListener("click", () => {
      closeProfilePopover();
      if (typeof logout === "function") logout();
    });
  }

  dropdown.querySelectorAll(".status-option").forEach(opt => {
    opt.addEventListener("click", () => {
      setAgentPresenceStatus(opt.dataset.status);
      closeProfilePopover();
    });
  });

  setAgentPresenceStatus(localStorage.getItem("wrennon_agent_presence") || "online");
}

setupThemeDropdown();
setupProfileDropdown();

if (logoutBtn) {
  logoutBtn.addEventListener("click", logout);
}

let typingTimeout;
let isTyping = false;

function stopAgentTypingImmediately(sessionId = activeSessionId) {
  if (isTyping && sessionId && socket && socket.readyState === WebSocket.OPEN) {
    clearTimeout(typingTimeout);
    isTyping = false;
    try {
      socket.send(JSON.stringify({ type: "stopped_typing", session_id: sessionId }));
    } catch (_) {}
  } else {
    clearTimeout(typingTimeout);
    isTyping = false;
  }
}

function autoResizeAgentInput() {
  if (!agentInput) return;
  agentInput.style.setProperty('height', 'auto', 'important');
  const scrollH = agentInput.scrollHeight;
  const standardMaxHeight = 120; // Standard comfortable multi-line height (max 120px)
  const newHeight = Math.min(Math.max(scrollH, 26), standardMaxHeight);
  agentInput.style.setProperty('height', newHeight + 'px', 'important');
  agentInput.style.setProperty('overflow-y', scrollH > standardMaxHeight ? 'auto' : 'hidden', 'important');
}
window.autoResizeAgentInput = autoResizeAgentInput;

agentInput.addEventListener("input", (e) => {
  autoResizeAgentInput();

  if (agentInput.value.length > 0) {
    stopRotatingPlaceholder();
  } else {
    resumeRotatingPlaceholderIfNeeded();
  }

  if (!activeSessionId || !socket || socket.readyState !== WebSocket.OPEN) return;
  const noteTypeSelectEl = document.getElementById("note-type-select");
  const isInternal = noteTypeSelectEl && noteTypeSelectEl.value === "internal";
  if (isInternal) {
    stopAgentTypingImmediately(activeSessionId);
    return;
  }

  // If agent emptied or deleted all text, cancel typing immediately
  if (agentInput.value.trim().length === 0) {
    stopAgentTypingImmediately(activeSessionId);
    return;
  }
  
  if (!isTyping) {
    socket.send(JSON.stringify({ type: "typing", session_id: activeSessionId }));
    isTyping = true;
  }
  
  clearTimeout(typingTimeout);
  typingTimeout = setTimeout(() => {
    stopAgentTypingImmediately(activeSessionId);
  }, 1500);
});

agentInput.addEventListener("paste", () => {
  setTimeout(autoResizeAgentInput, 0);
});

agentInput.addEventListener("blur", () => {
  stopAgentTypingImmediately();
});

const noteTypeSelectEl = document.getElementById("note-type-select");
if (noteTypeSelectEl) {
  noteTypeSelectEl.addEventListener("change", () => {
    if (noteTypeSelectEl.value === "internal") {
      stopAgentTypingImmediately();
    }
  });
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopAgentTypingImmediately();
  }
});

window.addEventListener("beforeunload", () => {
  stopAgentTypingImmediately();
});

const agentSendBtn = document.getElementById("agent-send-btn");
const resolveBtn = document.getElementById("resolve-btn");

// --- Password Toggle ---
const togglePwdBtn = document.getElementById("toggle-pwd");
if (togglePwdBtn) {
  const pwdInput = document.getElementById("password");
  const eyePaths = togglePwdBtn.querySelectorAll(".eye");
  const slashLine = togglePwdBtn.querySelector(".eye-slash");
  
  togglePwdBtn.addEventListener("click", () => {
    if (pwdInput.type === "password") {
      pwdInput.type = "text";
      eyePaths.forEach(p => p.classList.add("hidden"));
      slashLine.classList.remove("hidden");
    } else {
      pwdInput.type = "password";
      eyePaths.forEach(p => p.classList.remove("hidden"));
      slashLine.classList.add("hidden");
    }
  });
}

// --- Login ---
loginForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  loginError.classList.add("hidden");

  const username = (document.getElementById("username").value || "").trim();
  const password = document.getElementById("password").value;
  const totpGroup = document.getElementById("login-totp-group");
  const totpInput = document.getElementById("totp-code");
  const totpCode = totpInput ? totpInput.value.trim() : "";
  const activeTenant = getActiveTenantContext();
  const body = new URLSearchParams({ username, password });
  if (totpCode) body.append("totp_code", totpCode);

  try {
    const response = await fetch(`${API_BASE}/agent/login`, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Tenant-ID": activeTenant,
      },
      body,
      credentials: "include",
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => ({}));
      if (errData.detail === "2FA_REQUIRED") {
        totpGroup?.classList.remove("hidden");
        loginError.textContent = "Enter the 6-digit code from your authenticator app.";
        loginError.classList.remove("hidden");
        totpInput?.focus();
        return;
      }
      loginError.textContent = errData.detail || "Incorrect username or password.";
      loginError.classList.remove("hidden");
      return;
    }

    const data = await response.json();
    if (totpInput) totpInput.value = "";
    totpGroup?.classList.add("hidden");
    if (data.access_token) {
      _agentToken = data.access_token;
      localStorage.setItem("agent_token", data.access_token);
      localStorage.setItem("agent_token_" + (data.tenant_id || activeTenant), data.access_token);
    }
    localStorage.setItem("agent_username", data.username || username); // Save username to identify self
    localStorage.setItem("agent_role", data.role); // Save role to show admin btn
    if (data.tenant_id) {
      localStorage.setItem("agent_tenant_id", data.tenant_id);
    }
    syncAgentMetadata(data);
    if (data.dp_url) {
      document.getElementById("agent-profile-dp").src = data.dp_url;
    } else {
      document.getElementById("agent-profile-dp").src = "images/default-avatar.png?v=2";
    }

    if (typeof data.suggestions_enabled === "boolean") {
      agentSuggestionsEnabled = data.suggestions_enabled;
    } else {
      const localVal = localStorage.getItem("agent_suggestions_enabled_" + username);
      agentSuggestionsEnabled = localVal !== "false";
    }
    localStorage.setItem("agent_suggestions_enabled_" + username, agentSuggestionsEnabled ? "true" : "false");
    updateSuggestionsUI();
    
    if (data.role === "manager" || data.role === "admin") {
      document.getElementById("admin-dashboard-btn").classList.remove("hidden");
      document.getElementById("admin-dashboard-btn").addEventListener("click", () => {
        window.location.href = "admin_dashboard.html?v=" + new Date().getTime();
      });
    }

    loginScreen.classList.add("hidden");
    loginScreen.style.setProperty("display", "none", "important");
    dashboard.classList.remove("hidden");
    dashboard.style.removeProperty("display");

    _isLoggedOut = false;
    connectSocket();
    await loadConversations();
    loadAgents();
    loadMacros();
  } catch (err) {
    loginError.textContent = "Unable to connect to server: " + (err.message || err);
    loginError.classList.remove("hidden");
    console.error(err);
  }
});

// --- WebSocket ---
let reconnectAttempts = 0;
let reconnectTimeout = null;
let _wsOpenSyncTimeout = null;
let _intentionalSocketClose = false;
let _isLoggedOut = false;

function isAgentLoggedIn() {
  return !_isLoggedOut && Boolean(_agentToken || localStorage.getItem("agent_username"));
}

function connectSocket() {
  if (reconnectTimeout) {
    clearTimeout(reconnectTimeout);
    reconnectTimeout = null;
  }
  if (_wsOpenSyncTimeout) {
    clearTimeout(_wsOpenSyncTimeout);
    _wsOpenSyncTimeout = null;
  }
  if (!isAgentLoggedIn()) {
    return;
  }

  if (socket && (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN)) {
    const prev = socket;
    prev.onopen = null;
    prev.onclose = null;
    prev.onerror = null;
    prev.onmessage = null;
    try { prev.close(); } catch (_) {}
  }
  _intentionalSocketClose = false;

  // No token query param: the backend already accepts the httpOnly
  // access_token cookie for /ws/agent (see Cookie(None) in
  // websocket_routes.py), and the browser attaches it to the WS
  // handshake automatically. Putting the raw JWT in the URL used to mean
  // it would show up in server access logs, browser history, and any
  // Referer header — a plain credential leak with no upside now that the
  // cookie path works. If the cookie is missing/expired/invalid, the
  // server closes with 4401 and onclose() below sends the agent back to
  // login — no client-side pre-check needed.
  // The JWT travels in the Sec-WebSocket-Protocol header ("wrennon.v1, <jwt>"),
  // NOT in the URL: query strings end up in access logs and browser history.
  // Without a stored token we fall back to the httpOnly cookie.
  const token = getAuthToken();
  const ws = token ? new WebSocket(WS_URL, ["wrennon.v1", token]) : new WebSocket(WS_URL);
  socket = ws;

  ws.onopen = () => {
    if (_intentionalSocketClose || !isAgentLoggedIn() || socket !== ws) return;
    const wasReconnecting = reconnectAttempts > 0;

    // Wait briefly before resetting backoff or firing resync fetches: the
    // backend accepts the handshake before validating auth so it can deliver a
    // custom 4401 close frame immediately after. Deferring avoids firing
    // 4 parallel 401 requests (and resetting backoff) on a rejected token.
    _wsOpenSyncTimeout = setTimeout(() => {
      _wsOpenSyncTimeout = null;
      if (_intentionalSocketClose || !isAgentLoggedIn() || socket !== ws || ws.readyState !== WebSocket.OPEN) {
        return;
      }
      reconnectAttempts = 0;
      connectionDot.classList.remove("dot--offline");
      connectionDot.classList.add("dot--online");
      connectionDot.title = "Connected";

      // A WebSocket reconnect has no way to redeliver whatever happened
      // while we were disconnected (network blip, server restart, Render
      // free-tier idling, etc.) — without this, a message sent during that
      // gap would just be silently missing until the agent happened to
      // reopen the conversation (which is effectively what refreshing the
      // page did as a workaround). Resync here instead of waiting for that.
      if (wasReconnecting) {
        if (activeSessionId) {
          fetchAndRenderMessages(activeSessionId);
        }
        loadConversations();
        loadMacros();
      }
    }, 250);
  };

  ws.onclose = (event) => {
    if (_wsOpenSyncTimeout) {
      clearTimeout(_wsOpenSyncTimeout);
      _wsOpenSyncTimeout = null;
    }
    connectionDot.classList.remove("dot--online");
    connectionDot.classList.add("dot--offline");

    if (_intentionalSocketClose || _isLoggedOut || socket !== ws) {
      return;
    }

    // The backend closes with code 4401/4403 specifically for auth failures
    // (missing/expired/invalid/revoked token — see websocket_routes.py).
    // Retrying an auth failure with the same dead token forever helps no one
    // — stop immediately and send the agent back to login.
    if (event.code === 4401 || event.code === 4403) {
      connectionDot.title = "Session expired. Please log in again.";
      logout();
      return;
    }

    // Any other disconnect (network blip, server restart, etc.) — keep the
    // existing exponential backoff retry behavior.
    reconnectAttempts++;
    const delay = Math.min(1000 * Math.pow(2, reconnectAttempts), 30000); // max 30s
    connectionDot.title = `Disconnected. Reconnecting in ${delay/1000}s...`;

    reconnectTimeout = setTimeout(connectSocket, delay);
  };

  ws.onmessage = (event) => {
    let data;
    try { data = JSON.parse(event.data); } catch (err) { return; }

    if (data.type === "handoff" || data.type === "reopen") {
      if (data.type === "handoff") playChime("urgent");
      loadConversations();
      if (data.session_id === activeSessionId) {
        if (data.summary) {
          appendMessage("system", `📋 ${data.summary}`);
        }
        updateResolveUI(!!data.is_resolved, data.updated_at || (data.is_resolved ? new Date().toISOString() : null));
      }
    } else if (data.type === "new_message") {
      const isCustomerMsg = (data.sender === "human" || data.sender === "user" || data.sender === "customer");
      if (isCustomerMsg) {
        if (data.session_id === activeSessionId) {
          conversationUnreadCounts[data.session_id] = 0;
          readSessionIds.add(data.session_id);
        } else {
          readSessionIds.delete(data.session_id);
          conversationUnreadCounts[data.session_id] = (conversationUnreadCounts[data.session_id] || 0) + 1;
        }
      } else if (data.sender === "agent") {
        conversationUnreadCounts[data.session_id] = 0;
        readSessionIds.add(data.session_id);
      }

      if (data.session_id === activeSessionId) {
        hideCustomerTypingIndicator();
        appendMessage(data.sender, data.content, new Date().toISOString(), data.sender === "agent_internal", data.message_id, data.author_username, data.author_role);
        // Refresh order context whenever a new message arrives (human or bot/ai may trigger order fetching)
        fetchOrderContext(data.session_id);
        updateResolveUI(!!data.is_resolved, data.updated_at);
        if (data.sender === "human" || data.sender === "user") {
          const activeSla = currentTicketProperties?.sla_status || (window.__wrennonConversations?.find(c => c.session_id === data.session_id)?.sla_status) || null;
          updateConversationHeaderWaitBadge(new Date().toISOString(), true, activeSla);
          updateWaitBadgeInList(data.session_id, new Date().toISOString(), true, activeSla);
          document.getElementById("chat-seen-indicator")?.remove();
        } else if (data.sender === "agent") {
          document.getElementById("chat-seen-indicator")?.remove();
        }
      }
      // Audio notification chime & desktop push for incoming customer replies
      if (data.sender === "human" || data.sender === "user") {
        playChime("message");
        if (document.hidden && window.Notification && Notification.permission === "granted") {
          try {
            new Notification("New Customer Message", {
              body: data.content ? (data.content.length > 80 ? data.content.slice(0, 77) + "..." : data.content) : "Customer sent a message",
              icon: "images/default-avatar.png"
            });
          } catch (e) {
            console.debug("Notification display error:", e);
          }
        }
      }
      const smoothlyUpdated = updateConversationListItemOnNewMessage(data.session_id, data.content, data.sender, data.updated_at);
      if (!smoothlyUpdated) {
        loadConversations();
      }
    } else if (data.type === "seen_update") {
      if (data.session_id === activeSessionId) {
        renderSeenIndicator(data.seen_by, data.seen_at);
      }
    } else if (data.type === "typing" || data.type === "stopped_typing") {
      // Customer -> agent typing indicator (mirrors the agent -> customer
      // one in widget.js). Only relevant if we're currently looking at
      // that customer's conversation.
      if (data.session_id === activeSessionId) {
        if (data.type === "typing") {
          showCustomerTypingIndicator();
        } else {
          hideCustomerTypingIndicator();
        }
      }
    } else if (data.type === "viewers_update") {
      if (data.session_id === activeSessionId) {
        renderCollisionBadge(data.viewers || []);
      }
    } else if (data.type === "csat_submitted") {
      if (data.session_id === activeSessionId) {
        renderCsatBadge(data.rating, data.comment);
      }
      const conv = conversations.find(c => c.session_id === data.session_id);
      if (conv) {
        conv.csat_rating = data.rating;
        conv.csat_comment = data.comment;
      }
      loadConversations();
      if (window.showToast) {
        const starStr = "★".repeat(data.rating) + "☆".repeat(5 - data.rating);
        window.showToast(`⭐ Customer rating received for session ${data.session_id.substring(0,8)}: ${starStr} (${data.rating}/5)`, "success");
      }
    } else if (data.type === "conversation_resolved") {
      conversationUnreadCounts[data.session_id] = 0;
      readSessionIds.add(data.session_id);
      if (data.session_id === activeSessionId) {
        updateResolveUI(true, data.resolved_at || new Date().toISOString());
        document.getElementById("chat-seen-indicator")?.remove();
      }
      updateWaitBadgeInList(data.session_id, null, false);
      const conv = conversations.find(c => c.session_id === data.session_id);
      if (conv) {
        conv.resolved = true;
        conv.resolved_at = data.resolved_at;
        conv.handled_by = data.handled_by;
      }
      loadConversations();
    } else if (data.type === "low_csat_alert") {
      if (window.showToast) {
        window.showToast(`🚨 Low CSAT Alert! Session ${data.session_id.substring(0,8)} received a ${data.rating}-star rating: "${data.comment || 'No comment'}"`, 'error');
      }
    } else if (data.type === "customer_presence") {
      if (window.CustomerPanel && typeof window.CustomerPanel.setCustomerPresence === "function") {
        window.CustomerPanel.setCustomerPresence(data.session_id, data.is_online, data.email);
      }
    } else if (data.type === "presence") {
      const badge = document.getElementById("team-online-badge");
      if (badge && Array.isArray(data.online_agents)) {
        badge.textContent = `${data.online_agents.length} online`;
      }
    } else if (data.type === "agent_mention") {
      if (window.showToast && Array.isArray(data.mentioned_usernames) && data.mentioned_usernames.length) {
        window.showToast(`💬 ${data.author_username || 'Teammate'} mentioned @${data.mentioned_usernames.join(', @')} in #${(data.session_id || '').substring(0, 8)}`, 'info');
      }
    } else {
      console.warn("Unrecognized WebSocket message:", data);
    }
  };
}

// --- Collision detection: "another agent has this ticket open too" ---
function renderCollisionBadge(viewers) {
  const badge = document.getElementById("collision-badge");
  if (!badge) return;
  const myUsername = localStorage.getItem("agent_username");
  const others = viewers.filter(v => v !== myUsername);
  if (others.length === 0) {
    badge.classList.add("hidden");
    badge.textContent = "";
    return;
  }
  badge.classList.remove("hidden");
  badge.textContent = others.length === 1
    ? `⚠ ${others[0]} is also viewing this ticket`
    : `⚠ ${others.length} other agents are also viewing this ticket`;
}

// --- Seen by agent indicator ---
function renderSeenIndicator(seenBy, seenAt) {
  const existing = document.getElementById("chat-seen-indicator");
  if (!seenBy || !activeSessionId) {
    if (existing) existing.remove();
    return;
  }

  // Check if active conversation is resolved
  const activeConv = window.__wrennonConversations?.find(c => c.session_id === activeSessionId);
  const isResolved = activeConv?.resolved || document.getElementById("resolve-btn")?.classList.contains("is-resolved");
  if (isResolved) {
    if (existing) existing.remove();
    return;
  }

  // Check if an agent already replied after the latest customer message
  const msgEls = agentMessages?.querySelectorAll(".msg-content");
  if (msgEls && msgEls.length > 0) {
    for (let i = msgEls.length - 1; i >= 0; i--) {
      const el = msgEls[i];
      if (el.id === "customer-typing-wrapper") continue;
      if (el.classList.contains("msg-content--human") || el.classList.contains("msg-content--user")) {
        break; // Latest message is from customer, agent hasn't replied yet
      }
      if (el.classList.contains("msg-content--agent") && !el.classList.contains("msg-content--internal")) {
        if (existing) existing.remove();
        return; // Agent already replied!
      }
    }
  }

  const myUsername = localStorage.getItem("agent_username") || "";
  const displayName = seenBy === myUsername ? "You" : seenBy;

  let timeText = "";
  if (seenAt) {
    const d = new Date(seenAt);
    if (!isNaN(d.getTime())) {
      const diffSec = Math.floor((Date.now() - d.getTime()) / 1000);
      if (diffSec < 60) timeText = "Just now";
      else if (diffSec < 3600) timeText = `${Math.floor(diffSec / 60)}m ago`;
      else timeText = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    }
  }

  const indicator = existing || document.createElement("div");
  indicator.id = "chat-seen-indicator";
  indicator.className = "chat-seen-indicator";
  indicator.innerHTML = `
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"></path>
      <circle cx="12" cy="12" r="3"></circle>
    </svg>
    <span>Seen by <strong>${escapeHtml(displayName)}</strong>${timeText ? ` · <span class="seen-time">${escapeHtml(timeText)}</span>` : ""}</span>
  `;

  if (!existing && agentMessages) {
    agentMessages.appendChild(indicator);
  }
  if (agentMessages) {
    agentMessages.scrollTop = agentMessages.scrollHeight;
  }
}

// --- In-place smooth conversation list item update on new message ---
function updateConversationListItemOnNewMessage(sessionId, content, sender, updatedAt) {
  if (!conversationList) return false;
  const item = conversationList.querySelector(`.conv-item[data-session-id="${sessionId}"]`);
  if (!item) return false;

  // 1. Update preview snippet
  const snippet = item.querySelector(".conv-item-snippet");
  if (snippet) {
    let previewText = content || "";
    if (previewText.startsWith("[SYSTEM_EVENT:")) previewText = "";
    snippet.textContent = previewText || "No messages yet";
  }

  // 2. Update time
  const timeEl = item.querySelector(".conv-item-time");
  if (timeEl) {
    timeEl.textContent = formatSidebarTime(updatedAt || new Date().toISOString());
  }

  // 3. Update unread count and badge
  let unreadCount = conversationUnreadCounts[sessionId] || 0;
  if (sessionId === activeSessionId) {
    unreadCount = 0;
  }

  const previewRow = item.querySelector(".conv-item-preview");
  let badge = previewRow?.querySelector(".whatsapp-unread-badge");

  if (unreadCount > 0 && sessionId !== activeSessionId) {
    const unreadDisplay = unreadCount > 99 ? "99+" : unreadCount;
    if (!badge && previewRow) {
      badge = document.createElement("span");
      badge.className = "whatsapp-unread-badge badge--pop";
      previewRow.appendChild(badge);
    } else if (badge) {
      badge.classList.remove("badge--pop");
      void badge.offsetWidth;
      badge.classList.add("badge--pop");
    }
    if (badge) {
      badge.textContent = unreadDisplay;
      badge.title = `${unreadCount} unread customer message${unreadCount > 1 ? 's' : ''}`;
    }
  } else {
    if (badge) badge.remove();
  }

  // 4. Update in-memory models
  const inMem = conversations?.find(c => c.session_id === sessionId);
  if (inMem) {
    inMem.last_message = content;
    inMem.updated_at = updatedAt || new Date().toISOString();
    inMem.unread_count = unreadCount;
  }
  const inWindow = window.__wrennonConversations?.find(c => c.session_id === sessionId);
  if (inWindow) {
    inWindow.last_message = content;
    inWindow.updated_at = updatedAt || new Date().toISOString();
    inWindow.unread_count = unreadCount;
  }

  // 5. Smoothly float item to top if not already at the top
  if (conversationList.firstElementChild !== item) {
    conversationList.prepend(item);
  }

  return true;
}

// --- Section Tabs ---
sectionTabs.forEach((tab) => {
  tab.addEventListener("click", () => {
    sectionTabs.forEach((t) => t.classList.remove("tab--active"));
    tab.classList.add("tab--active");
    activeSection = tab.dataset.section;
    loadConversations();
  });
});

// --- Loading conversation lists ---
function formatPreview(conv) {
  let msg = conv.last_message;
  if (!msg) return "No messages yet";

  let isInternalNote = conv.last_message_is_internal || msg.startsWith("*Internal Note:*");
  if (isInternalNote) {
    msg = msg.replace(/^\*Internal Note:\*\s*/, '');
  }

  // Feature: WhatsApp / Messenger / Telegram style reply preview in conversation list
  let replyPrefix = "";
  const replyMatch = msg.match(/^>\s*\*{0,2}Replying to:\*{0,2}\s*\n((?:>.*\n?)*)\n*([\s\S]*)$/i);
  if (replyMatch) {
    const quoted = replyMatch[1].split('\n').map(l => l.replace(/^>\s*/, '')).join(' ').trim();
    const actual = replyMatch[2].trim();
    msg = actual || quoted;

    const tooltipAttr = quoted ? ` title="Replying to: ${escapeHtml(quoted.replace(/"/g, '&quot;'))}"` : '';
    replyPrefix = `<span class="conv-item-reply-indicator"${tooltipAttr} style="color:var(--accent); font-weight:600; font-size:11.5px; margin-right:4px;">Replied:</span>`;
  }

  // Remove transcript
  let text = msg.replace(/\n\n\(Transcript:.*?\)/g, '');

  let notePrefix = "";
  if (isInternalNote) {
    notePrefix = `<span style="color: var(--warning); font-weight: 600; font-size: 11px; text-transform: uppercase; margin-right: 4px;">Note:</span>`;
  }

  // Check for Audio/Video
  if (/\[(?:Audio|Video)\]\((https?:\/\/[^\)]+)\)/.test(text)) {
    return notePrefix + replyPrefix + `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="vertical-align: text-bottom; margin-right: 4px;"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path><line x1="12" y1="19" x2="12" y2="23"></line><line x1="8" y1="23" x2="16" y2="23"></line></svg>Voice message`;
  }

  // Check for Image
  if (/!\[.*?\]\((https?:\/\/[^\)]+)\)/.test(text)) {
    return notePrefix + replyPrefix + `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="vertical-align: text-bottom; margin-right: 4px;"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"></rect><circle cx="8.5" cy="8.5" r="1.5"></circle><polyline points="21 15 16 10 5 21"></polyline></svg>Photo`;
  }

  // Strip bold
  text = text.replace(/\*\*(.+?)\*\*/g, "$1");
  // Strip links
  text = text.replace(/\[([^\]]+)\]\((https?:\/\/[^\)]+)\)/g, '$1');
  // Strip extra newlines for smooth one-line preview
  text = text.replace(/[\r\n]+/g, ' ').trim();

  return notePrefix + replyPrefix + escapeHtml(text);
}

async function loadConversations() {
    if (!isAgentLoggedIn()) return;
    if (window.currentView && window.currentView !== 'conversations') return;
    const endpoints = {
    "my_cases": "/agent/conversations/my-cases",
    "attention": "/agent/conversations/needs-attention",
    "active": "/agent/conversations/active",
    "all": "/agent/conversations"
  };
  
  let endpoint = endpoints[activeSection] || endpoints["my_cases"];
  if (!conversationList.querySelector('.conv-item')) {
    conversationList.innerHTML = Array.from({ length: 6 }, () => '<div class="conv-skel"><span class="skeleton sk-avatar"></span><span class="sk-lines"><span class="skeleton sk-line"></span><span class="skeleton sk-line sk-short"></span></span></div>').join('');
  }
  
  const pri = document.getElementById("filter-priority")?.value;
  const ass = document.getElementById("filter-assignee")?.value;
  const tag = document.getElementById("filter-tag")?.value;
  
  const qs = new URLSearchParams();
  if (pri) qs.append("priority", pri);
  if (ass) qs.append("assigned_agent", ass);
  if (tag) qs.append("tag", tag);
  const qStr = qs.toString();
  if (qStr) endpoint += "?" + qStr;

  const fetchUrl = (base) => base + (qStr ? "?" + qStr : "");
  
  // Use Promise.all to fetch concurrently and save time
  const [conversations, myCasesList, attnList, actList] = await Promise.all([
    authedFetch(endpoint),
    activeSection === "my_cases" ? null : authedFetch(fetchUrl(endpoints["my_cases"])),
    activeSection === "attention" ? null : authedFetch(fetchUrl(endpoints["attention"])),
    activeSection === "active" ? null : authedFetch(fetchUrl(endpoints["active"]))
  ]);

  if (!conversations) {
    if (conversationList.querySelector('.conv-skel')) conversationList.innerHTML = '<div class="list-empty">Could not load conversations.</div>';
    return;
  }

  // Update badges
  const myCasesCountEl = document.getElementById("my-cases-count");
  if (myCasesCountEl) {
      myCasesCountEl.textContent = activeSection === "my_cases" ? conversations.length : (myCasesList ? myCasesList.length : 0);
  }
  attentionCount.textContent = activeSection === "attention" ? conversations.length : (attnList ? attnList.length : 0);
  activeCount.textContent = activeSection === "active" ? conversations.length : (actList ? actList.length : 0);

  renderConversationList(conversations);
}

// --- Merged SLA & Customer Wait Time Formatter and Badge Helpers ---
function formatWaitTime(mins) {
  if (mins < 1) return "< 1m";
  if (mins < 60) return `${mins}m`;
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return m > 0 ? `${h}h ${m}m` : `${h}h`;
}

function getMergedSlaWaitState(waitingSince, initialMins = null, slaStatus = null) {
  const mins = (initialMins !== null && initialMins !== undefined)
    ? Math.max(0, initialMins)
    : (waitingSince ? Math.max(0, Math.floor((Date.now() - new Date(waitingSince).getTime()) / 60000)) : 0);

  const isBreached = slaStatus === "breached" || mins >= 15;
  const isWarning = !isBreached && (slaStatus === "warning" || mins >= 5);

  let levelClass, slaClass, labelText, titleText;
  const timeStr = formatWaitTime(mins);

  if (isBreached) {
    levelClass = "wait-badge--urgent";
    slaClass = "badge--sla-breached";
    labelText = `${timeStr} · SLA`;
    titleText = `Customer waiting ${mins} min${mins === 1 ? '' : 's'} (SLA Breached)`;
  } else if (isWarning) {
    levelClass = "wait-badge--warning";
    slaClass = "badge--sla-warning";
    labelText = `${timeStr} · SLA`;
    titleText = `Customer waiting ${mins} min${mins === 1 ? '' : 's'} (SLA At Risk)`;
  } else {
    levelClass = "wait-badge--normal";
    slaClass = "badge--sla-ok";
    labelText = `${timeStr} · SLA`;
    titleText = `Customer waiting ${mins} min${mins === 1 ? '' : 's'} (SLA On Track)`;
  }

  return { mins, isBreached, isWarning, levelClass, slaClass, labelText, titleText };
}

function createMergedSlaWaitBadge(waitingSince, initialMins = null, slaStatus = null) {
  if (!waitingSince) return "";
  const state = getMergedSlaWaitState(waitingSince, initialMins, slaStatus);
  const rawSlaStatus = escapeHtml(slaStatus || (state.isBreached ? 'breached' : (state.isWarning ? 'warning' : 'ok')));

  return `<span class="badge ${state.slaClass} wait-badge ${state.levelClass}" data-waiting-since="${escapeHtml(waitingSince)}" data-sla-status="${rawSlaStatus}" title="${escapeHtml(state.titleText)}"><svg class="wait-icon" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg><span class="wait-text">${state.labelText}</span></span>`;
}

function updateConversationHeaderWaitBadge(waitingSince, isWaiting, slaStatus = null) {
  const badgeEl = document.getElementById("conv-header-wait-badge");
  if (!badgeEl) return;
  if (!isWaiting || !waitingSince) {
    badgeEl.classList.add("hidden");
    badgeEl.removeAttribute("data-waiting-since");
    badgeEl.removeAttribute("data-sla-status");
    badgeEl.innerHTML = "";
    return;
  }
  const state = getMergedSlaWaitState(waitingSince, null, slaStatus);
  badgeEl.className = `badge ${state.slaClass} wait-badge ${state.levelClass}`;
  badgeEl.dataset.waitingSince = waitingSince;
  badgeEl.dataset.slaStatus = slaStatus || (state.isBreached ? 'breached' : (state.isWarning ? 'warning' : 'ok'));
  badgeEl.title = state.titleText;
  badgeEl.innerHTML = `<svg class="wait-icon" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg><span class="wait-text">${state.labelText}</span>`;
  badgeEl.classList.remove("hidden");
}

function updateWaitBadgeInList(sessionId, waitingSince, isWaiting, slaStatus = null) {
  const item = document.querySelector(`.conv-checkbox[data-session-id="${sessionId}"]`)?.closest(".conv-item");
  if (!item) return;
  const holder = item.querySelector(".conv-wait-badge-holder");
  if (!isWaiting || !waitingSince) {
    if (holder) holder.innerHTML = "";
    else {
      const existingWaitBadge = item.querySelector(".wait-badge");
      if (existingWaitBadge) existingWaitBadge.remove();
    }
    return;
  }
  const badgeHtml = createMergedSlaWaitBadge(waitingSince, null, slaStatus);
  if (holder) {
    holder.innerHTML = badgeHtml;
  } else {
    const nameEl = item.querySelector(".conv-item-name-text");
    if (nameEl) {
      nameEl.insertAdjacentHTML("afterend", `<span class="conv-wait-badge-holder" style="flex: 0 1 auto; min-width: 0; overflow: hidden; display: inline-flex; align-items: center;">${badgeHtml}</span>`);
    }
  }
}

function renderConversationList(conversations) {
  window.__wrennonConversations = conversations;   // read by the command palette
  conversationList.innerHTML = "";
  selectedConversations.clear();
  updateBulkActionBar();

  for (const conv of conversations) {
    const item = document.createElement("div");
    item.className = "conv-item";
    item.dataset.email = conv.customer_email || "";
    item.dataset.sessionId = conv.session_id;
    item.dataset.updatedAt = conv.updated_at || '';
    item.setAttribute("role", "group");
    item.tabIndex = 0;
    item.setAttribute("aria-label", `Conversation with ${conv.customer_name || conv.customer_email || "unknown customer"}`);
    if (conv.sla_status === "breached" && !conv.resolved) item.classList.add("conv-item--urgent");
    if (conv.session_id === activeSessionId) {
      item.classList.add("conv-item--selected");
      item.setAttribute("aria-current", "true");
    }

    let badgeClass = "badge--ai";
    let stageText = "AI";

    if (conv.resolved) {
      badgeClass = "badge--resolved";
      stageText = conv.handled_by ? conv.handled_by : "AI";
    } else if (conv.handoff_active) {
      if (conv.handled_by) {
        badgeClass = "badge--agent";
        stageText = conv.handled_by;
      } else {
        badgeClass = "badge--human";
        stageText = "Needs Attention";
      }
    }

    const mentionedBadge = conv.is_mentioned 
      ? `<span class="badge badge--human">Mentioned</span>`
      : "";

    const reopenBadge = conv.reopen_count > 0
      ? `<span class="conv-item__reopen-badge">↩ Reopened${conv.reopen_count > 1 ? ` ×${conv.reopen_count}` : ""}</span>`
      : "";

    let sentimentBadge = '';
    if (conv.sentiment) {
      const s = conv.sentiment.trim().toLowerCase();
      let cls = '';
      if (s.includes('angry') || s.includes('upset') || s.includes('mad')) cls = 'badge--sent-neg';
      else if (s.includes('frustrated') || s.includes('annoyed') || s.includes('sad')) cls = 'badge--sent-warn';
      else if (s.includes('happy') || s.includes('delighted') || s.includes('satisfied') || s.includes('glad')) cls = 'badge--sent-pos';
      sentimentBadge = `<span class="badge ${cls}">${escapeHtml(conv.sentiment)}</span>`;
    }

    // Merged SLA & Customer Wait Badge
    let slaBadge = "";
    let slaLabel = "SLA on track";
    let slaRank = 0;
    if (conv.customer_waiting && conv.waiting_since && !conv.resolved) {
      const waitState = getMergedSlaWaitState(conv.waiting_since, conv.wait_time_minutes, conv.sla_status);
      slaBadge = createMergedSlaWaitBadge(conv.waiting_since, conv.wait_time_minutes, conv.sla_status);
      slaLabel = waitState.labelText;
      slaRank = waitState.isBreached ? 100 : (waitState.isWarning ? 90 : 85);
    } else if (conv.sla_status === "breached") {
      slaBadge = `<span class="badge badge--sla-breached wait-badge wait-badge--urgent" title="SLA Breached">SLA</span>`;
      slaLabel = "SLA breached";
      slaRank = 100;
    } else if (conv.sla_status === "warning") {
      slaBadge = `<span class="badge badge--sla-warning wait-badge wait-badge--warning" title="SLA At Risk">SLA</span>`;
      slaLabel = "SLA at risk";
      slaRank = 90;
    }

    let languageBadge = '';
    if (conv.language && conv.language.toUpperCase() !== 'ENGLISH') {
      languageBadge = `<span class="badge badge--agent">${escapeHtml(conv.language)}</span>`;
    }

    function formatCustomerName(name, email) {
      if (name && typeof name === "string" && name.trim()) return name.trim();
      if (email && typeof email === "string" && email.trim()) {
        const user = email.split('@')[0];
        const cleaned = user.replace(/[\d_.-]+/g, ' ').trim();
        if (cleaned) {
          return cleaned.split(/\s+/).map(w => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase()).join(' ');
        }
        return email;
      }
      return "Customer";
    }

    const customerDisplayName = formatCustomerName(conv.customer_name, conv.customer_email);
    const avatarHtml = initialsAvatar(customerDisplayName, conv.customer_email || conv.customer_id || conv.session_id, 22);

    // One badge at a time, the most urgent first; the rest are summarised as "+N" with a tooltip.
    const stageBadge = `<span class="badge ${badgeClass}">${escapeHtml(stageText)}</span>`;
    const channelName = ({web: "Web", email: "Email", whatsapp: "WhatsApp", instagram: "Instagram", facebook: "Facebook"})[conv.channel] || "Web";
    const channelBadge = conv.channel && conv.channel !== "web"
      ? `<span class="badge badge--agent" title="Conversation channel">${escapeHtml(channelName)}</span>` : "";
    const needsHuman = !conv.resolved && conv.handoff_active && !conv.handled_by;
    const sentRank = /badge--sent-neg|badge--sent-warn/.test(sentimentBadge) ? 60 : (/badge--sent-pos/.test(sentimentBadge) ? 20 : 30);
    const ranked = [
      [needsHuman ? 80 : 40, stageBadge, stageText],
      conv.is_mentioned && [75, mentionedBadge, 'Mentioned'],
      channelBadge && [35, channelBadge, channelName],
      sentimentBadge && [sentRank, sentimentBadge, conv.sentiment],
      conv.reopen_count > 0 && [50, reopenBadge, 'Reopened'],
      languageBadge && [30, languageBadge, conv.language],
    ].filter(Boolean).sort((x, y) => y[0] - x[0]);
    const visibleBadges = ranked.slice(0, 2);
    const restBadges = ranked.slice(2);
    const badgeRowHtml = visibleBadges.map(b => b[1]).join(' ') + (restBadges.length
      ? `<span class="badge badge-more" title="${escapeHtml(restBadges.map(r => r[2]).join(' · '))}">+${restBadges.length}</span>` : '');

    // Unread customer message count:
    // Only show for unread customer messages when the conversation is not open/active.
    let unreadCount = 0;
    if (conv.session_id === activeSessionId || conv.resolved) {
      unreadCount = 0;
      conversationUnreadCounts[conv.session_id] = 0;
      readSessionIds.add(conv.session_id);
    } else if (readSessionIds.has(conv.session_id)) {
      unreadCount = conversationUnreadCounts[conv.session_id] || 0;
    } else if (conversationUnreadCounts[conv.session_id] !== undefined) {
      unreadCount = conversationUnreadCounts[conv.session_id];
    } else {
      unreadCount = typeof conv.unread_count === "number" ? conv.unread_count : 0;
      conversationUnreadCounts[conv.session_id] = unreadCount;
    }

    const unreadDisplay = unreadCount > 99 ? "99+" : unreadCount;
    const unreadBadgeHtml = unreadCount > 0
      ? `<span class="whatsapp-unread-badge" title="${unreadCount} unread customer message${unreadCount > 1 ? 's' : ''}">${unreadDisplay}</span>`
      : "";

    item.innerHTML = `
      <div class="conv-item-avatar-wrap">
        ${avatarHtml}
      </div>
      <div class="conv-item-body">
        <div class="conv-item-header" style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 2px; gap: 6px; min-width: 0;">
          <div style="display: flex; gap: 6px; align-items: center; overflow: hidden; min-width: 0; flex: 1 1 auto;">
              <input type="checkbox" class="conv-checkbox" data-session-id="${conv.session_id}" onclick="event.stopPropagation(); toggleBulkSelection(this, '${conv.session_id}')" style="cursor: pointer; flex-shrink: 0;">
              <span class="conv-item-email" style="display: flex; align-items: center; gap: 6px; overflow: hidden; min-width: 0; flex: 1 1 auto;">
                  <span class="desktop-only-avatar" style="flex-shrink: 0;">${avatarHtml}</span>
                  <span class="conv-item-name-text" style="flex-shrink: 0; white-space: nowrap; font-weight: 600;">${escapeHtml(customerDisplayName)}</span>
                  <span class="conv-wait-badge-holder" style="flex: 0 1 auto; min-width: 0; overflow: hidden; display: inline-flex; align-items: center;">${slaBadge || ""}</span>
              </span>
          </div>
          <span class="conv-item-time" style="flex-shrink: 0; margin-left: auto;">${formatSidebarTime(conv.updated_at)}</span>
        </div>
        <div class="conv-item-preview" style="display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 2px;">
          <span class="conv-item-snippet" style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1 1 auto; min-width: 0;">${formatPreview(conv)}</span>
          ${unreadBadgeHtml}
        </div>
        <div class="badge-row">${badgeRowHtml}        </div>
      </div>
    `;

    const resolvedTimestamp = conv.resolved_at || conv.updated_at;
    item.addEventListener("click", () => openConversation(conv.session_id, customerDisplayName, conv.short_id, conv.resolved, resolvedTimestamp));
    item.addEventListener("keydown", (e) => {
      if ((e.key === "Enter" || e.key === " ") && e.target === item) {
        e.preventDefault();
        openConversation(conv.session_id, customerDisplayName, conv.short_id, conv.resolved, resolvedTimestamp);
      }
    });
    conversationList.appendChild(item);
  }
  if (!conversations.length) {
    conversationList.innerHTML = '<div class="list-empty">No conversations here yet.</div>';
  }
}

// --- Opening and viewing a conversation ---
async function fetchAndRenderMessages(sessionId) {
  console.log("[DEBUG] fetchAndRenderMessages called for:", sessionId);
  const responseData = await authedFetch(`/agent/conversations/${sessionId}/messages`);
  console.log("[DEBUG] responseData:", responseData);
  if (sessionId !== activeSessionId) { console.log("[DEBUG] session changed, aborting"); return null; }

  agentMessages.innerHTML = "";
  lastMsgSender = null;
  lastMsgTime = 0;
  lastMsgAuthor = null;

  if (responseData) {
    const messages = responseData.messages || [];
    console.log("[DEBUG] messages count:", messages.length);
    const pinnedMessages = messages.filter(m => m.is_pinned);

    let lastDateStr = null;
    for (const msg of messages) {
      console.log("[DEBUG] rendering msg:", msg.sender, msg.content?.substring(0, 30));
      const dateObj = new Date(msg.created_at);
      const dateStr = dateObj.toLocaleDateString();
      if (dateStr !== lastDateStr) {
        const dateDiv = document.createElement("div");
        dateDiv.className = "date-separator";

        const todayStr = new Date().toLocaleDateString();
        const yesterdayDate = new Date();
        yesterdayDate.setDate(yesterdayDate.getDate() - 1);
        const yesterdayStr = yesterdayDate.toLocaleDateString();

        if (dateStr === todayStr) dateDiv.textContent = "Today";
        else if (dateStr === yesterdayStr) dateDiv.textContent = "Yesterday";
        else dateDiv.textContent = dateObj.toLocaleDateString(undefined, { weekday: 'long', year: 'numeric', month: 'short', day: 'numeric' });

        agentMessages.appendChild(dateDiv);
        lastDateStr = dateStr;
      }
      appendMessage(msg.sender, msg.content, msg.created_at, msg.sender === "agent_internal", msg.id, msg.author_username, msg.author_role, msg.is_pinned);
    }

    updatePinnedMessageUI(pinnedMessages);

    // Render Seen by indicator if present
    if (responseData && responseData.seen_by) {
      renderSeenIndicator(responseData.seen_by, responseData.seen_at);
    } else {
      document.getElementById("chat-seen-indicator")?.remove();
    }

    // Update message window wait badge
    let custWaiting = false;
    let waitingSince = null;
    const isConvResolved = document.getElementById("resolve-btn")?.classList.contains("is-resolved");
    if (!isConvResolved) {
      const visibleMsgs = messages.filter(m => !m.content?.startsWith("[SYSTEM_EVENT:"));
      const firstHuman = visibleMsgs.find(m => m.sender === "human" || m.sender === "user");
      if (firstHuman) {
        custWaiting = true;
        waitingSince = firstHuman.created_at;
      }
    }
    const activeSla = currentTicketProperties?.sla_status || (window.__wrennonConversations?.find(c => c.session_id === activeSessionId)?.sla_status) || null;
    updateConversationHeaderWaitBadge(waitingSince, custWaiting, activeSla);
    scrollToBottom(true);
  } else {
    console.log("[DEBUG] responseData is null/falsy - auth failed or network error");
  }
  return responseData;
}

async function openConversation(sessionId, customerEmail, shortId, isResolved, updatedAt) {
  conversationUnreadCounts[sessionId] = 0;
  readSessionIds.add(sessionId);

  // Immediately remove unread badge from the list item in DOM if present
  if (conversationList) {
    const clickedItem = conversationList.querySelector(`.conv-item[data-session-id="${sessionId}"]`);
    if (clickedItem) {
      const badge = clickedItem.querySelector(".whatsapp-unread-badge");
      if (badge) badge.remove();
    }
  }

  if (activeSessionId && activeSessionId !== sessionId) {
    stopAgentTypingImmediately(activeSessionId);
    drafts[activeSessionId] = agentInput.value;
  }
  hideCustomerTypingIndicator(); // clear any stale indicator from the previously-open conversation
  activeSessionId = sessionId;
  emptyState.classList.add("hidden");
  activeConversationEl.classList.remove("hidden");

  // Sync responsive state so shrinking an open desktop thread to <=768px keeps it visible
  if (typeof window.syncResponsiveWorkspaceState === "function") {
    window.syncResponsiveWorkspaceState();
  }
  if (window.innerWidth <= 768) {
    const initialsEl = document.getElementById("conv-header-initials");
    if (initialsEl) {
      let nameStr = customerEmail || "Customer";
      if (nameStr.includes("@")) nameStr = nameStr.split("@")[0];
      nameStr = nameStr.replace(/[^a-zA-Z0-9]/g, "");
      initialsEl.textContent = (nameStr.substring(0, 2) || "CU").toUpperCase();
    }

    if (!window._isPoppingHistory) {
      try {
        history.pushState({ mobileChatOpen: true, sessionId: sessionId }, "");
      } catch (e) {}
    }
  }

  // Immediately update visual selection in conversation list
  document.querySelectorAll(".conv-item").forEach((ci) => {
    ci.classList.remove("conv-item--selected");
    ci.removeAttribute("aria-current");
  });
  const currentItem = document.querySelector(`.conv-checkbox[data-session-id="${sessionId}"]`)?.closest(".conv-item");
  if (currentItem) {
    currentItem.classList.add("conv-item--selected");
    currentItem.setAttribute("aria-current", "true");
  }

  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ type: "view_conversation", session_id: sessionId }));
  }
  document.getElementById("collision-badge")?.classList.add("hidden");
  
  agentInput.value = drafts[sessionId] || "";
  agentInput.dispatchEvent(new Event("input"));

  let cleanDisplayName = customerEmail || "Unknown Customer";
  if (cleanDisplayName.includes("@")) {
    const user = cleanDisplayName.split('@')[0];
    const cleaned = user.replace(/[\d_.-]+/g, ' ').trim();
    if (cleaned) {
      cleanDisplayName = cleaned.split(/\s+/).map(w => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase()).join(' ');
    }
  }
  conversationEmail.textContent = cleanDisplayName;
  const headerAvatarEl = document.getElementById("conv-header-avatar");
  if (headerAvatarEl) {
    const dpId = customerEmail || sessionId || "Customer";
    headerAvatarEl.innerHTML = initialsAvatar(cleanDisplayName, dpId, 36);
  }
  const ticketIdBadge = document.getElementById("ticket-id-badge");
  if (ticketIdBadge) {
    const idStr = shortId || sessionId;
    ticketIdBadge.textContent = `#${idStr.substring(0, 8).toUpperCase()}`;
  }
    updateViaMediaPosition();
  
  updateResolveUI(isResolved, updatedAt);

  // Draw the customer panel right now from what is on screen; it fills in as data arrives
  if (window.CustomerPanel) window.CustomerPanel.open(sessionId, customerEmail);
  hideOrderPopup();
  resetTicketPropertiesBar();
  document.getElementById("slash-command-popup")?.classList.remove("active");
  
  // Reset input type to public (reply)
  const noteTypeSelect = document.getElementById("note-type-select");
  if (noteTypeSelect && noteTypeSelect.value !== "public") {
    noteTypeSelect.value = "public";
    noteTypeSelect.dispatchEvent(new Event('change'));
  }
  
  agentMessages.innerHTML = "<div class='loading-spinner'></div>";
  hasUnreadIndicator = false;
  // Keyboard navigation (J/K) keeps focus out of the composer so the next keypress still navigates
  if (!(window.__kbdNavUntil > Date.now())) agentInput.focus();

  // These don't depend on the messages, so start them together instead of one after another
  fetchOrderContext(sessionId);
  loadTicketProperties(sessionId);
  await fetchAndRenderMessages(sessionId);
  loadConversations();
}

let lastMsgSender = null;
let lastMsgTime = 0;
let lastMsgAuthor = null;

let hasUnreadIndicator = false;

function injectUnreadIndicator() {
  if (hasUnreadIndicator) return;
  const div = document.createElement("div");
  div.className = "date-separator unread-indicator";
  div.style.color = "var(--accent-alert)";
  div.style.borderColor = "var(--line)";
  div.textContent = "New Messages";
  agentMessages.appendChild(div);
  hasUnreadIndicator = true;
}

function clearUnreadIndicator() {
  const indicators = agentMessages.querySelectorAll(".unread-indicator");
  indicators.forEach(el => el.remove());
  hasUnreadIndicator = false;
}

// --- Customer typing indicator (customer -> agent) ---
// Mirrors widget.js's showTypingIndicator/hideTypingIndicator, just shown
// as the customer's own bubble style instead of the agent/AI one.
function showCustomerTypingIndicator() {
  if (document.getElementById("customer-typing-wrapper")) return;
  const wrapper = document.createElement("div");
  wrapper.id = "customer-typing-wrapper";
  wrapper.className = "msg-content msg-content--human";
  wrapper.innerHTML = `
    <div class="msg msg--human typing-indicator">
      <span class="dot"></span><span class="dot"></span><span class="dot"></span>
    </div>
  `;
  agentMessages.appendChild(wrapper);
  scrollToBottom();
}

function hideCustomerTypingIndicator() {
  const wrapper = document.getElementById("customer-typing-wrapper");
  if (wrapper) {
    wrapper.remove();
  }
}


function scrollToBottom(force = false) {
  if (!force && localStorage.getItem("wrennon_autoscroll") === "false") return;
  setTimeout(() => {
    agentMessages.scrollTop = agentMessages.scrollHeight;
  }, 50);
}

function insertCopilotDraft(inputEl, rawReply) {
  if (!inputEl) return;
  const draft = sanitizeSuggestion(rawReply);
  const mode = localStorage.getItem("wrennon_copilot_mode") === "append" ? "append" : "replace";
  if (mode === "append" && inputEl.value.trim()) {
    const separator = inputEl.value.endsWith("\n") ? "\n" : "\n\n";
    inputEl.value = inputEl.value.trimEnd() + separator + draft;
  } else {
    inputEl.value = draft;
  }
  inputEl.dispatchEvent(new Event("input"));
}

let currentPinnedMessages = [];

function updatePinnedMessageUI(pinnedMessages) {
  if (pinnedMessages) currentPinnedMessages = pinnedMessages;
  let pinnedContainer = document.getElementById("pinned-messages-wrapper");
  
  if (!currentPinnedMessages || currentPinnedMessages.length === 0) {
    if (pinnedContainer) pinnedContainer.remove();
    return;
  }
  
  if (!pinnedContainer) {
    pinnedContainer = document.createElement("div");
    pinnedContainer.id = "pinned-messages-wrapper";
    pinnedContainer.className = "pinned-messages-wrapper";
    
    // Insert before messages container (below order popup)
    const messagesContainer = document.getElementById("agent-messages");
    if (messagesContainer) {
      messagesContainer.parentNode.insertBefore(pinnedContainer, messagesContainer);
    }
  }
  
  let html = '';
  currentPinnedMessages.forEach((msg) => {
    let displayContent = msg.content || "";
    displayContent = displayContent.replace(/\[INTERNAL_IMAGE_DESC\][\s\S]*?\[\/INTERNAL_IMAGE_DESC\]/g, '');
    const isInternal = msg.sender === 'agent_internal' || displayContent.includes("INTERNAL NOTE");
    if (isInternal) displayContent = displayContent.replace(/^\*Internal Note:\* /, "");
    let firstImgSrc = null;
    const imgMatch = (msg.content || "").match(/!\[.*?\]\(([^\)]+)\)/);
    if (imgMatch) {
      firstImgSrc = imgMatch[1];
    }
    const isImageOnly = /^\s*!\[.*?\]\([^\)]+\)\s*$/.test((msg.content || "").trim());

    displayContent = displayContent.replace(/!\[.*?\]\(.*?\)/g, firstImgSrc ? '' : '[Image] '); // strip images
    displayContent = displayContent.replace(/\[(.*?)\]\(.*?\)/g, '$1'); // strip links
    displayContent = displayContent.replace(/[*_~`#>]/g, ''); // strip basic markdown
    displayContent = displayContent.replace(/<[^>]*>?/gm, '').trim().replace(/\s+/g, ' ');
    
    let senderName = msg.author_username;
    if (!senderName) {
      if (msg.sender === "customer" || msg.sender === "human") {
        let rawHeaderName = (document.getElementById("conversation-email")?.textContent || "").trim();
        // If header text contains an email address, extract clean customer name
        if (rawHeaderName.includes('@')) {
          const parts = rawHeaderName.split('@')[0].replace(/[._-]+/g, ' ').trim();
          senderName = parts ? parts.replace(/\b\w/g, c => c.toUpperCase()) : "Customer";
        } else {
          senderName = rawHeaderName || "Customer";
        }
      } else {
        senderName = "You";
      }
    }

    const thumbHtml = firstImgSrc 
      ? `<img src="${escapeAttr(firstImgSrc)}" class="pinned-message-thumb" alt="Pinned thumbnail" loading="lazy" />`
      : '';
    const textHtml = displayContent 
      ? `<span class="pinned-message-text" style="display:inline; color: inherit; white-space:nowrap;">${escapeHtml(displayContent)}</span>`
      : '';
    
    html += `
      <div class="pinned-message ${isInternal ? 'pinned-message--internal' : ''}" data-id="${msg.id}" onclick="if (event.target.closest('.unpin-btn')) return; const el = document.querySelector('.msg-content[data-msg-id=\\'${msg.id}\\']'); if(el) el.scrollIntoView({behavior: 'smooth', block: 'center'});">
        <div class="pinned-message-content" style="display:flex; flex-direction:row; align-items:center; gap:8px; overflow:hidden;">
          <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="pinned-message-pin-icon" style="flex-shrink:0;"><path d="M16 3l1 1-4 4 3 3-1 1-4-4-5 5-2-2 5-5-4-4 1-1 3 3 4-4z"/><line x1="4" y1="20" x2="9" y2="15"/></svg>
          <div style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; display:flex; align-items:center; gap:6px;">
            <strong class="pinned-message-author" style="margin-right: 2px; font-weight:600; font-size:12.5px; white-space:nowrap;">${escapeHtml(senderName)}:</strong>
            ${thumbHtml}
            ${textHtml}
          </div>
        </div>
        <button class="unpin-btn" data-id="${msg.id}" title="Unpin" style="flex-shrink:0;">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
        </button>
      </div>
    `;
  });
  
  pinnedContainer.innerHTML = html;
}

// Dedicated fetch for pin/unpin — unlike authedFetch, this reads the
// response body even on a non-2xx status, so the 5-pin cap's 409 message
// actually reaches the agent instead of silently failing (authedFetch
// discards the body on any !response.ok).
async function togglePinMessage(messageId, newState) {
  if (!activeSessionId) return null;
  try {
    const response = await fetch(`${API_BASE}/agent/conversations/${activeSessionId}/pin`, {
      method: "POST",
      credentials: "include",
      headers: getAuthHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ message_id: messageId, is_pinned: newState }),
    });
    if (response.status === 401) { logout(); return null; }
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      alert((data && data.detail) || "Couldn't update pin.");
      return null;
    }
    return data;
  } catch (err) {
    console.error(err);
    return null;
  }
}

// Applies a pin/unpin result everywhere it's reflected: the pinned-messages
// banner AND the specific message bubble (indicator + dropdown label) if
// it's currently rendered. This is what was missing before — the old code
// only refreshed the conversation *list* after pinning, so the banner and
// bubble silently went stale until the agent reopened the conversation.
function syncPinnedUIAfterToggle(messageId, isPinnedNow, pinnedMessages) {
  updatePinnedMessageUI(pinnedMessages);

  const wrapper = document.querySelector(`[data-msg-id="${messageId}"]`);
  if (!wrapper) return;
  wrapper.dataset.pinned = isPinnedNow ? "1" : "0";

  const bubble = wrapper.querySelector(".msg");
  if (bubble) {
    bubble.classList.toggle("msg--pinned", isPinnedNow);
    const existingIndicator = bubble.querySelector(".msg-pin-indicator");
    if (isPinnedNow && !existingIndicator) {
      bubble.insertAdjacentHTML("afterbegin", `
        <span class="msg-pin-indicator" title="Pinned">
          <svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3l1 1-4 4 3 3-1 1-4-4-5 5-2-2 5-5-4-4 1-1 3 3 4-4z"/><line x1="4" y1="20" x2="9" y2="15"/></svg>
        </span>
      `);
    } else if (!isPinnedNow && existingIndicator) {
      existingIndicator.remove();
    }
  }

  const pinItem = wrapper.querySelector(".msg-action-pin");
  if (pinItem) {
    pinItem.dataset.pinned = isPinnedNow ? "1" : "0";
    const label = pinItem.querySelector(".msg-action-pin__label");
    if (label) label.textContent = isPinnedNow ? "Unpin" : "Pin";
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && !activeConversationEl.classList.contains("hidden")) {
    clearUnreadIndicator();
  }
});

function appendMessage(sender, content, isoString = new Date().toISOString(), isInternal = false, msgId = null, author_username = null, author_role = null, isPinned = false) {
  if (!isInternal) {
    extractAndShowCustomerDetails(content);
    document.getElementById("chat-seen-indicator")?.remove();
  }
  
  if (document.hidden) {
    injectUnreadIndicator();
  }

  const timestamp = new Date(isoString).getTime();
  const actualSender = isInternal ? "agent" : sender;
  const currentAuthor = (actualSender === "agent") ? (author_username || localStorage.getItem("agent_username") || "Agent").toLowerCase() : null;
  
  // Canonical sender role
  const getSenderRole = (s, internal) => {
    if (internal) return "internal";
    if (s === "human" || s === "user") return "user";
    if (s === "ai" || s === "bot") return "bot";
    if (s === "agent") return "agent";
    return s || "unknown";
  };
  const currentRole = getSenderRole(sender, isInternal);

  // Look for immediately preceding msg-content in agentMessages
  let prevWrapper = agentMessages.lastElementChild;
  let hasDateSeparatorBetween = false;
  while (prevWrapper && !prevWrapper.classList.contains("msg-content")) {
    if (prevWrapper.classList && prevWrapper.classList.contains("date-separator") && !prevWrapper.classList.contains("unread-indicator")) {
      hasDateSeparatorBetween = true;
    }
    prevWrapper = prevWrapper.previousElementSibling;
  }

  const prevRole = prevWrapper ? (prevWrapper.dataset.senderRole || (prevWrapper.classList.contains("msg-content--user") || prevWrapper.classList.contains("msg-content--human") ? "user" : (prevWrapper.classList.contains("msg-content--agent") ? "agent" : (prevWrapper.classList.contains("msg-content--ai") || prevWrapper.classList.contains("msg-content--bot") ? "bot" : null)))) : null;
  const prevAuthor = prevWrapper ? (prevWrapper.dataset.author || null) : null;
  const prevTimestamp = prevWrapper ? Number(prevWrapper.dataset.timestamp || (prevWrapper.dataset.isoTimestamp ? new Date(prevWrapper.dataset.isoTimestamp).getTime() : 0)) : (lastMsgTime || 0);

  const isSameSender = Boolean(
    !hasDateSeparatorBetween &&
    prevWrapper &&
    prevRole === currentRole &&
    currentRole !== "internal" &&
    currentRole !== "system" &&
    (currentRole !== "agent" || currentAuthor === prevAuthor || !prevAuthor || !currentAuthor)
  );

  const isGrouped = Boolean(isSameSender);

  if (isGrouped && prevWrapper) {
    // Hide previous bubble's timestamp so only the latest in the burst shows the time
    const prevMeta = prevWrapper.querySelector(".msg-meta");
    if (prevMeta) {
      prevMeta.remove();
    }
    prevWrapper.classList.add("msg-content--grouped-prev");
    const prevMsg = prevWrapper.querySelector(".msg");
    if (prevMsg) {
      prevMsg.classList.add("msg--grouped-prev");
    }
  } else {
    lastMsgSender = sender;
    lastMsgAuthor = currentAuthor;
  }
  lastMsgTime = timestamp;

  const contentWrapper = document.createElement("div");
  contentWrapper.className = `msg-content msg-content--${actualSender}${isGrouped ? ' msg-content--grouped msg-content--grouped-next' : ''}${isInternal ? ' msg-content--internal' : ''}`;
  contentWrapper.style.display = "flex";
  contentWrapper.style.flexDirection = "column";
  contentWrapper.dataset.senderRole = currentRole;
  contentWrapper.dataset.author = currentAuthor || "";
  contentWrapper.dataset.timestamp = String(timestamp);
  contentWrapper.dataset.isoTimestamp = isoString || '';
  if (msgId) contentWrapper.dataset.msgId = msgId;
  contentWrapper.dataset.pinned = isPinned ? "1" : "0";

  const div = document.createElement("div");
  div.className = `msg msg--${actualSender}${isInternal ? ' msg--internal' : ''}${isGrouped ? ' msg--grouped-next' : ''}`;
  div.setAttribute("role", "listitem");
  
  let nameHtml = "";
  if (actualSender === "agent" && !isGrouped) {
    const storedName = author_username || "Agent";
    const displayName = storedName.toUpperCase();
    
    const storedRole = author_role || "agent";
    let cleanRole = storedRole.toUpperCase();
    if (cleanRole.includes("LEAD")) cleanRole = "LEAD";
    else if (cleanRole.includes("SPECIALIST")) cleanRole = "SPECIALIST";
    else if (cleanRole.includes("SUPPORT")) cleanRole = "SUPPORT";
    else if (cleanRole.length > 9) cleanRole = cleanRole.substring(0, 9);
    
    if (isInternal) {
      nameHtml = `<div class="msg-sender-bar msg-sender-bar--internal"><span class="msg-note-tag">Note:</span><span class="msg-author-name">${escapeHtml(displayName)}</span><span class="msg-role-chip msg-role-chip--internal">${cleanRole}</span></div>`;
    } else {
      nameHtml = `<div class="msg-sender-bar"><span class="msg-author-name">${escapeHtml(displayName)}</span><span class="msg-role-chip">${cleanRole}</span></div>`;
    }
  } else if ((actualSender === "human" || actualSender === "user") && !isGrouped) {
    const rawHeaderName = (document.getElementById("conversation-email")?.textContent || "").trim();
    let custDisplay = "Customer";
    if (rawHeaderName && rawHeaderName !== "Unknown Customer") {
      if (rawHeaderName.includes('@')) {
        const parts = rawHeaderName.split('@')[0].replace(/[._-]+/g, ' ').trim();
        custDisplay = parts ? parts.replace(/\b\w/g, c => c.toUpperCase()) : "Customer";
      } else {
        custDisplay = rawHeaderName;
      }
    }
    nameHtml = `<div class="msg-sender-bar msg-sender-bar--human"><span class="msg-author-name">${escapeHtml(custDisplay)}</span></div>`;
  }
  
  // Format message content
  let displayContent = content || "";

  // Never render raw internal system events (e.g. [SYSTEM_EVENT: page_stall]) in the chat thread
  if (displayContent && displayContent.includes("[SYSTEM_EVENT:")) {
    return;
  }
    
  // Feature: Hide internal image descriptions from agent UI
  displayContent = displayContent.replace(/\[INTERNAL_IMAGE_DESC\][\s\S]*?\[\/INTERNAL_IMAGE_DESC\]/g, '');

  // Feature: Handoff suggestions handling (normalize legacy Macro Suggestion -> Suggestion)
  if (actualSender === "system" || /macro\s*suggestion/i.test(displayContent)) {
    displayContent = displayContent.replace(/\*\*(?:Macro\s+Suggestion|Macro\s+suggestion)\*\*/gi, "**Suggestion**");
    displayContent = displayContent.replace(/(^|\n|\s)(?:[•\*\-]\s*)?(?:Macro\s+Suggestion|Macro\s+suggestion)\s*:/gi, "$1• **Suggestion**:");
  }
  
  // Feature: WhatsApp style replies
  let replyHtml = '';
  const replyMatch = displayContent.match(/^> \*\*Replying to:\*\*\n((?:> .*\n?)+)\n\n([\s\S]*)$/);
  if (replyMatch) {
    const quotedLines = replyMatch[1].split('\n').map(line => line.replace(/^> /, '')).join('\n').trim();
    displayContent = replyMatch[2];
    
    replyHtml = `
      <div class="msg-reply-bubble">
        <div class="msg-reply-author">Replied to</div>
        <div class="msg-reply-text">${escapeHtml(quotedLines)}</div>
      </div>
    `;
  }

  // Feature: Extract audio transcriptions to display as collapsible blocks
  let transcriptHtml = '';
  displayContent = displayContent.replace(/\(Transcript:\s*([\s\S]*?)\)/g, (match, p1) => {
    transcriptHtml += `<details style="margin-top: 8px; font-size: 0.85em; opacity: 0.8; background: rgba(0,0,0,0.05); padding: 6px; border-radius: 6px; cursor: pointer;"><summary style="font-weight: 500; opacity: 0.8; padding: 2px;">View Transcript</summary><div style="margin-top: 6px; font-family: ui-monospace, monospace; white-space: pre-wrap; padding: 4px; border-top: 1px solid rgba(0,0,0,0.1);">${escapeHtml(p1.trim())}</div></details>`;
    return '';
  });

  const isImageOnly = /^\s*!\[.*?\]\([^\)]+\)\s*$/.test(displayContent.trim());
  if (isImageOnly) {
    div.classList.add("msg--image-only");
  }

  const isAudioOnly = /^\s*\[Audio\]\([^\)]+\)\s*$/i.test(displayContent.trim()) ||
                      (/\[Audio\]\([^\)]+\)/i.test(displayContent) && displayContent.replace(/\[Audio\]\([^\)]+\)/gi, '').trim() === '');
  if (isAudioOnly) {
    div.classList.add("msg--voice-only");
  }

  if (actualSender === "system" && (displayContent.includes("📋") || /^summary\s*:/i.test(displayContent.trim()))) {
    const rawSummary = displayContent.replace(/^[📋\s]+/, '').replace(/^summary\s*:\s*/i, '').trim();
    contentWrapper.className = "msg-content msg-content--ai-summary";
    div.className = "msg msg--ai-summary";
    div.innerHTML = `
      <div class="modern-ai-summary-content">
        <div class="modern-ai-summary-header">
          <span class="modern-ai-summary-icon" title="Summary" aria-label="Summary">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
              <polyline points="14 2 14 8 20 8"></polyline>
              <line x1="16" y1="13" x2="8" y2="13"></line>
              <line x1="16" y1="17" x2="8" y2="17"></line>
              <polyline points="10 9 9 9 8 9"></polyline>
            </svg>
          </span>
        </div>
        <div class="modern-ai-summary-body">
          ${renderMarkdown(rawSummary)}
        </div>
      </div>
    ` + transcriptHtml;
  } else if (isInternal) {
    displayContent = displayContent.replace(/^\*Internal Note:\* /, "");
    div.innerHTML = nameHtml + replyHtml + renderMarkdown(displayContent) + transcriptHtml;
  } else {
    div.innerHTML = nameHtml + replyHtml + renderMarkdown(displayContent) + transcriptHtml;
  }

  if (div.querySelector('.voice-player')) {
    const clone = div.cloneNode(true);
    clone.querySelectorAll('.voice-player, .msg-name, .msg-sender-bar, details, .msg-dropdown-container, .msg-pin-indicator').forEach(el => el.remove());
    if (!clone.textContent.trim()) {
      div.classList.add("msg--voice-only");
    }
  }

  if (div.querySelector('.chat-lightbox-image')) {
    const clone = div.cloneNode(true);
    clone.querySelectorAll('.chat-lightbox-image, .msg-name, .msg-sender-bar, details, .msg-dropdown-container, .msg-pin-indicator').forEach(el => el.remove());
    if (!clone.textContent.trim()) {
      div.classList.add("msg--image-only");
    }
  }

  if (isPinned) {
    div.classList.add("msg--pinned");
    div.insertAdjacentHTML("afterbegin", `
      <span class="msg-pin-indicator" title="Pinned">
        <svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3l1 1-4 4 3 3-1 1-4-4-5 5-2-2 5-5-4-4 1-1 3 3 4-4z"/><line x1="4" y1="20" x2="9" y2="15"/></svg>
      </span>
    `);
  }

  if (msgId) {
    let actionsHtml = `<div class="msg-dropdown-container">
      <button class="msg-dropdown-btn" title="Message options">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
      </button>
      <div class="msg-dropdown-menu">
        <div class="msg-dropdown-item msg-action-reply" data-content="${escapeHtml(displayContent)}">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 17 4 12 9 7"></polyline><path d="M20 18v-2a4 4 0 0 0-4-4H4"></path></svg> Reply
        </div>
        <div class="msg-dropdown-item msg-action-copy" data-content="${escapeHtml(displayContent)}">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg> Copy
        </div>
        <div class="msg-dropdown-item msg-action-pin" data-id="${msgId}" data-pinned="${isPinned ? "1" : "0"}">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3l1 1-4 4 3 3-1 1-4-4-5 5-2-2 5-5-4-4 1-1 3 3 4-4z"/><line x1="4" y1="20" x2="9" y2="15"/></svg> <span class="msg-action-pin__label">${isPinned ? "Unpin" : "Pin"}</span>
        </div>
        <div class="msg-dropdown-item msg-action-copilot" data-content="${escapeHtml(displayContent)}">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="lucide lucide-sparkles"><path d="M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z"/><path d="M20 3v4"/><path d="M22 5h-4"/><path d="M4 17v2"/><path d="M5 18H3"/></svg> Ask Copilot
          </div>`;
    if (isInternal) {
      actionsHtml += `<div class="msg-dropdown-item msg-action-delete" data-id="${msgId}">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg> Delete note
        </div>`;
    }
    actionsHtml += `</div></div>`;
    div.innerHTML += actionsHtml;
  }
  contentWrapper.dataset.isoTimestamp = isoString || '';
  contentWrapper.appendChild(div);

  if (sender !== "system") {
    const timeStr = formatTime(isoString);
    const ticks = (sender === "ai" || sender === "agent" || isInternal) ? `<span class="msg-ticks"><svg viewBox="0 0 512 512" width="16" height="16" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="44"><path d="M464 128L240 384l-96-96M144 384l-96-96M368 128L232 284"/></svg></span>` : "";
    const metaDiv = document.createElement("div");
    metaDiv.className = `msg-meta msg-meta--${actualSender}`;
    metaDiv.innerHTML = `<span class="msg-time">${timeStr}</span>${ticks}`;
    contentWrapper.appendChild(metaDiv);
  }

  agentMessages.appendChild(contentWrapper);
  scrollToBottom(sender === 'agent');
}

document.addEventListener("click", async (e) => {
  // Dropdown toggle logic
  if (!e.target.closest('.msg-dropdown-container')) {
    document.querySelectorAll('.msg-dropdown-menu.show').forEach(el => {
      el.classList.remove('show');
      const msg = el.closest('.msg');
      if (msg) msg.style.zIndex = "";
      const content = el.closest('.msg-content');
      if (content) content.style.zIndex = "";
    });
  }
  const dropdownBtn = e.target.closest('.msg-dropdown-btn');
  if (dropdownBtn) {
    const menu = dropdownBtn.nextElementSibling;
    const isShowing = menu.classList.contains('show');
    document.querySelectorAll('.msg-dropdown-menu.show').forEach(el => {
      el.classList.remove('show');
      const msg = el.closest('.msg');
      if (msg) msg.style.zIndex = "";
      const content = el.closest('.msg-content');
      if (content) content.style.zIndex = "";
    });
    if (!isShowing) {
      menu.classList.add('show');
      
      const msg = menu.closest('.msg');
      if (msg) msg.style.zIndex = "999999";
      
      const content = menu.closest('.msg-content');
      if (content) content.style.zIndex = "999999";
      
      menu.style.left = '';
      menu.style.right = '';
      const rect = menu.getBoundingClientRect();
      
      const sidebarEl = document.getElementById('customer-sidebar');
      const isSidebarOpen = sidebarEl && !sidebarEl.classList.contains('hidden');
      const messagesContainer = document.getElementById('agent-messages');
      const containerRect = messagesContainer ? messagesContainer.getBoundingClientRect() : null;
      
      let maxRight = window.innerWidth;
      if (isSidebarOpen && sidebarEl) {
        const sbRect = sidebarEl.getBoundingClientRect();
        if (sbRect.left > 120) {
          maxRight = Math.min(maxRight, sbRect.left);
        }
      }
      if (containerRect && containerRect.right > 120) {
        maxRight = Math.min(maxRight, containerRect.right);
      }
      
      // Prevent going off right edge or getting hidden under customer sidebar
      if (rect.right > maxRight - 12) {
        menu.style.right = '0';
        menu.style.left = 'auto';
      } else if (rect.left < 10) {
        menu.style.left = '0';
        menu.style.right = 'auto';
      }
      
      // Prevent going off bottom edge
      if (rect.bottom > window.innerHeight - 80) {
        menu.style.top = 'auto';
        menu.style.bottom = '100%';
      } else {
        menu.style.top = '100%';
        menu.style.bottom = 'auto';
      }
    }
    return;
  }

  // Handle Dropdown Actions
  const copyBtn = e.target.closest(".msg-action-copy");
  if (copyBtn) {
    const content = copyBtn.dataset.content;
    navigator.clipboard.writeText(content);
    
    // Toast notification style update
    const originalHtml = copyBtn.innerHTML;
    copyBtn.innerHTML = `<svg viewBox="0 0 512 512" width="16" height="16" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="44"><path d="M464 128L240 384l-96-96M144 384l-96-96M368 128L232 284"/></svg> Copied!`;
    setTimeout(() => {
      copyBtn.innerHTML = originalHtml;
      document.querySelectorAll('.msg-dropdown-menu.show').forEach(el => el.classList.remove('show'));
    }, 1500);
    return;
  }

  const replyBtn = e.target.closest(".msg-action-reply");
  if (replyBtn) {
    const content = replyBtn.dataset.content;
    
    // Show preview container
    const previewContainer = document.getElementById("reply-preview-container");
    const previewText = document.getElementById("reply-preview-text");
    if (previewContainer && previewText) {
       previewText.textContent = content;
       previewContainer.classList.remove("hidden");
       // Store the replied content so it can be used during send
       previewContainer.dataset.replyContent = content;
    }
    
    const input = document.getElementById("agent-message-input");
    if (input) {
      input.focus();
    }
    document.querySelectorAll('.msg-dropdown-menu.show').forEach(el => el.classList.remove('show'));
    return;
  }

  const closeReplyBtn = e.target.closest("#close-reply-preview");
  if (closeReplyBtn) {
     const previewContainer = document.getElementById("reply-preview-container");
     if (previewContainer) {
         previewContainer.classList.add("hidden");
         previewContainer.removeAttribute("data-reply-content");
     }
     return;
  }

  const copilotBtn = e.target.closest(".msg-action-copilot");
  if (copilotBtn) {
    const content = copilotBtn.dataset.content;
    const input = document.getElementById("agent-message-input");
    
    const originalText = copilotBtn.innerHTML;
    copilotBtn.innerHTML = "Drafting...";
    
    if (input && activeSessionId) {
       input.disabled = true;
       // We cannot use await directly if the surrounding function isn't async.
       // The click listener is async? Let's check: document.addEventListener("click", async (e) => { ... })
       // Wait, the global click listener is async?
       authedFetch(`/copilot/suggest`, "POST", { ticket_id: activeSessionId, context_message: content })
         .then(res => {
           if (res && res.suggested_reply) {
              insertCopilotDraft(input, sanitizeSuggestion(res.suggested_reply));
              input.focus();
           }
         })
         .catch(err => console.error("Copilot fail", err))
         .finally(() => {
           input.disabled = false;
           copilotBtn.innerHTML = originalText;
           document.querySelectorAll('.msg-dropdown-menu.show').forEach(el => el.classList.remove('show'));
         });
    }
    return;
  }

  const deleteBtn = e.target.closest(".msg-action-delete");
  if (deleteBtn) {
    const msgId = deleteBtn.dataset.id;
    if (!msgId) return;
    if (!confirm("Are you sure you want to delete this internal note?")) return;
    
    const result = await authedFetch(`/agent/messages/${msgId}`, "DELETE");
    if (result) {
      const wrapper = document.querySelector(`[data-msg-id="${msgId}"]`);
      if (wrapper) wrapper.remove();
    } else {
      alert("Failed to delete note. You can only delete your own notes.");
    }
    document.querySelectorAll('.msg-dropdown-menu.show').forEach(el => el.classList.remove('show'));
    return;
  }
  
  const pinBtn = e.target.closest(".msg-action-pin");
  if (pinBtn) {
    const msgId = pinBtn.dataset.id;
    if (!msgId || !activeSessionId) return;
    const currentlyPinned = pinBtn.dataset.pinned === "1";

    const result = await togglePinMessage(msgId, !currentlyPinned);
    if (result) {
      syncPinnedUIAfterToggle(msgId, result.is_pinned, result.pinned_messages);
    }
    document.querySelectorAll('.msg-dropdown-menu.show').forEach(el => el.classList.remove('show'));
    return;
  }

  const unpinBtn = e.target.closest(".unpin-btn");
  if (unpinBtn) {
    const msgId = unpinBtn.dataset.id;
    if (!msgId || !activeSessionId) return;

    const result = await togglePinMessage(msgId, false);
    if (result) {
      syncPinnedUIAfterToggle(msgId, result.is_pinned, result.pinned_messages);
    }
  }
});

// --- Sending a reply ---
// ── Feature 3: Slash Commands & Feature 7: Mentions Autocomplete ──
let MACROS = [];
async function loadMacros() {
  try {
    const data = await authedFetch("/agent/canned-responses");
    if (data && Array.isArray(data)) {
      MACROS = data.map(c => ({ cmd: c.shortcut, desc: c.title, text: c.body }));
    }
  } catch(e) {
    console.error("Failed to load macros", e);
  }
}

const AGENTS = [];
const AGENT_DIRECTORY = []; // [{username, full_name, role}] — same fetch, reused by the assignee dropdown

async function loadAgents() {
  const data = await authedFetch("/agent/list");
  if (data && Array.isArray(data)) {
    AGENTS.length = 0;
    AGENT_DIRECTORY.length = 0;
    for (const agent of data) {
      if (agent.role === "agent" || agent.role === "manager" || agent.role === "admin") {
        let title = agent.role.charAt(0).toUpperCase() + agent.role.slice(1);
        let display = agent.full_name || agent.username;
        AGENTS.push({ cmd: "@" + agent.username, desc: display + " (" + title + ")" });
        AGENT_DIRECTORY.push({ username: agent.username, full_name: agent.full_name, role: agent.role });
      }
    }
    renderAssigneeDropdown(); // refresh in case the dropdown was already open/rendered
  }
}
loadAgents();

let slashSelectedIndex = 0;
let currentPopupMode = null; // "macro" or "mention"

function renderSlashPopup(matches, mode) {
  const popup = document.getElementById("slash-command-popup");
  if (!popup) return;
  popup.innerHTML = "";
  currentPopupMode = mode;
  matches.forEach((m, idx) => {
    const div = document.createElement("div");
    div.className = `slash-item ${idx === slashSelectedIndex ? "selected" : ""}`;
    div.innerHTML = `
      <span class="slash-item__command">${m.cmd}</span>
      <span class="slash-item__desc">${m.desc}</span>
    `;
    div.addEventListener("click", () => {
      if (currentPopupMode === "mention") {
        const val = agentInput.value;
        const lastSpace = val.lastIndexOf(" ");
        if (lastSpace === -1) {
          agentInput.value = m.cmd + " ";
          agentInput.dispatchEvent(new Event("input"));
        } else {
          agentInput.value = val.substring(0, lastSpace + 1) + m.cmd + " ";
          agentInput.dispatchEvent(new Event("input"));
        }
      } else {
        agentInput.value = m.text;
        agentInput.dispatchEvent(new Event("input"));
      }
      popup.classList.remove("active");
      agentInput.focus();
    });
    popup.appendChild(div);
  });
}

function updateSlashSelection(items) {
  items.forEach((item, idx) => {
    if (idx === slashSelectedIndex) item.classList.add("selected");
    else item.classList.remove("selected");
  });
}

agentInput.addEventListener("input", (e) => {
  const val = agentInput.value;
  const popup = document.getElementById("slash-command-popup");
  if (!popup) return;
  if (localStorage.getItem("wrennon_macro_autocomplete") === "false") {
    popup.classList.remove("active");
    return;
  }
  
  // Look at the last word being typed
  const lastSpace = val.lastIndexOf(" ");
  const lastWord = lastSpace === -1 ? val : val.substring(lastSpace + 1);
  
  let matches = [];
  let mode = null;

  if (lastWord.startsWith("/")) {
    const query = lastWord.toLowerCase();
    matches = MACROS.filter(m => m.cmd.toLowerCase().startsWith(query));
    mode = "macro";
  } else if (lastWord.startsWith("@")) {
    const noteTypeSelect = document.getElementById("note-type-select");
    const isInternal = noteTypeSelect && noteTypeSelect.value === "internal";
    if (isInternal) {
      const query = lastWord.toLowerCase();
      matches = AGENTS.filter(m => m.cmd.toLowerCase().startsWith(query));
      mode = "mention";
    }
  }

  if (matches.length > 0) {
    slashSelectedIndex = 0;
    renderSlashPopup(matches, mode);
    popup.classList.add("active");
  } else {
    popup.classList.remove("active");
  }
});

agentSendBtn.addEventListener("click", sendAgentReply);
agentInput.addEventListener("keydown", (e) => {
  const popup = document.getElementById("slash-command-popup");
  if (popup && popup.classList.contains("active")) {
    const items = popup.querySelectorAll('.slash-item');
    if (e.key === "ArrowDown") {
      e.preventDefault();
      slashSelectedIndex = (slashSelectedIndex + 1) % items.length;
      updateSlashSelection(items);
      return;
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      slashSelectedIndex = (slashSelectedIndex - 1 + items.length) % items.length;
      updateSlashSelection(items);
      return;
    } else if (e.key === "Enter" || e.key === "Tab") {
      e.preventDefault();
      if (items[slashSelectedIndex]) {
        items[slashSelectedIndex].click();
      }
      return;
    } else if (e.key === "Escape") {
      popup.classList.remove("active");
      return;
    }
  }

  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendAgentReply();
  }
});

// Catch-all: close the mention/macro popup on any click outside it or the
// input. The input-event handler above only closes it while typing; clicks
// elsewhere (send button, sidebar, another panel) previously left it stuck
// open indefinitely.
document.addEventListener("click", (e) => {
  const popup = document.getElementById("slash-command-popup");
  if (!popup || !popup.classList.contains("active")) return;
  if (e.target === agentInput || popup.contains(e.target)) return;
  popup.classList.remove("active");
});

async function handleAgentFileUpload(file, inputElement, uploadInputElement, autoSend = false, sendFunction = null) {
  if (!file) return;
  
  const originalPlaceholder = inputElement.placeholder;
  inputElement.placeholder = "Uploading...";
  inputElement.disabled = true;
  
  const formData = new FormData();
  formData.append("file", file);
  
  try {
    const response = await fetch(`${API_BASE}/chat/upload/${activeSessionId}`, {
      method: "POST",
      credentials: "include",
      headers: { "X-Wrennon-Client": "agent-dashboard" },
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

const agentUploadBtn = document.getElementById("agent-upload-btn");
const agentFileUpload = document.getElementById("agent-file-upload");
if (agentUploadBtn && agentFileUpload) {
  agentUploadBtn.addEventListener("click", () => agentFileUpload.click());
  agentFileUpload.addEventListener("change", (e) => handleAgentFileUpload(e.target.files[0], agentInput, agentFileUpload, false, null));
}

const agentPhotoBtn = document.getElementById("agent-photo-btn");
const agentPhotoUpload = document.getElementById("agent-photo-upload");
if (agentPhotoBtn && agentPhotoUpload) {
  agentPhotoBtn.addEventListener("click", () => agentPhotoUpload.click());
  agentPhotoUpload.addEventListener("change", (e) => handleAgentFileUpload(e.target.files[0], agentInput, agentPhotoUpload, true, sendAgentReply));
}

const agentVoiceBtn = document.getElementById("agent-voice-btn");
const agentVoiceUpload = document.getElementById("agent-voice-upload");
// --- Agent Voice Recording Logic ---
let agentMediaRecorder;
let agentAudioChunks = [];
let agentIsRecording = false;

if (agentVoiceBtn) {
  agentVoiceBtn.addEventListener("click", async () => {
    if (!agentIsRecording) {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        agentMediaRecorder = new MediaRecorder(stream);
        agentAudioChunks = [];
        
        agentMediaRecorder.addEventListener("dataavailable", event => {
          agentAudioChunks.push(event.data);
        });
        
        agentMediaRecorder.addEventListener("stop", () => {
          const audioBlob = new Blob(agentAudioChunks, { type: 'audio/webm' });
          const file = new File([audioBlob], "voice_message.webm", { type: 'audio/webm' });
          handleAgentFileUpload(file, agentInput, null, true, sendAgentReply);
          
          // Stop all tracks
          stream.getTracks().forEach(track => track.stop());
        });
        
        agentMediaRecorder.start();
        agentIsRecording = true;
        agentVoiceBtn.style.color = "var(--danger)";
        agentVoiceBtn.style.animation = "pulse-glow 1s infinite";
      } catch (err) {
        console.error("Error accessing microphone:", err);
        alert("Could not access microphone.");
      }
    } else {
      agentMediaRecorder.stop();
      agentIsRecording = false;
      agentVoiceBtn.style.color = "";
      agentVoiceBtn.style.animation = "none";
    }
  });
}

const noteTypeSelect = document.getElementById("note-type-select");
const chatInputWrapper = document.getElementById("chat-input-wrapper");
const sendToggleBtn = document.getElementById("agent-send-toggle");
const sendTypeMenu = document.getElementById("send-type-menu");
const sendTypeOptions = document.querySelectorAll(".send-type-option");

if (sendToggleBtn && sendTypeMenu) {
  sendToggleBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const isHidden = sendTypeMenu.classList.toggle("hidden");
    sendToggleBtn.setAttribute("aria-expanded", String(!isHidden));
  });

  document.addEventListener("click", (e) => {
    if (!sendTypeMenu.contains(e.target) && !sendToggleBtn.contains(e.target)) {
      sendTypeMenu.classList.add("hidden");
      sendToggleBtn.setAttribute("aria-expanded", "false");
    }
  });

  sendTypeOptions.forEach(option => {
    option.addEventListener("click", () => {
      const type = option.getAttribute("data-type");
      noteTypeSelect.value = type;
      noteTypeSelect.dispatchEvent(new Event("change"));
      sendTypeMenu.classList.add("hidden");
      sendToggleBtn.setAttribute("aria-expanded", "false");
      
      // Update active highlight card
      sendTypeOptions.forEach(opt => opt.classList.remove("is-active"));
      option.classList.add("is-active");
    });
  });
}

// ── Dynamic Rotating Typing Placeholders for Agent Composer ──
const COMPOSER_PLACEHOLDERS = {
  public: [
    "Type a message...",
    "Type / for actions & macros...",
    "Press Shift + Enter for a new line...",
    "Type @ to mention team members...",
    "Paste or drag & drop images to attach..."
  ],
  internal: [
    "Add an internal note...",
    "Type @ to mention teammates...",
    "Type / for internal note macros...",
    "Internal notes are visible to agents only..."
  ]
};

let placeholderTimer = null;
let currentPlaceholderMode = "public";
let placeholderMsgIndex = 0;
let placeholderCharIndex = 0;
let isPlaceholderDeleting = false;

function tickRotatingPlaceholder() {
  if (!agentInput) return;

  // Don't animate if user is typing, input has value, element is disabled, or tab is hidden
  if (agentInput.value.length > 0 || agentInput.disabled || document.hidden) {
    placeholderTimer = null;
    return;
  }

  const list = COMPOSER_PLACEHOLDERS[currentPlaceholderMode] || COMPOSER_PLACEHOLDERS.public;
  const currentText = list[placeholderMsgIndex % list.length];

  if (isPlaceholderDeleting) {
    placeholderCharIndex--;
    agentInput.placeholder = currentText.substring(0, placeholderCharIndex);

    if (placeholderCharIndex <= 0) {
      isPlaceholderDeleting = false;
      placeholderMsgIndex = (placeholderMsgIndex + 1) % list.length;
      placeholderTimer = setTimeout(tickRotatingPlaceholder, 300);
      return;
    }

    placeholderTimer = setTimeout(tickRotatingPlaceholder, 20);
  } else {
    placeholderCharIndex++;
    agentInput.placeholder = currentText.substring(0, placeholderCharIndex);

    if (placeholderCharIndex >= currentText.length) {
      isPlaceholderDeleting = true;
      placeholderTimer = setTimeout(tickRotatingPlaceholder, 2800);
      return;
    }

    placeholderTimer = setTimeout(tickRotatingPlaceholder, 38);
  }
}

function startRotatingPlaceholder(mode = "public") {
  if (placeholderTimer) {
    clearTimeout(placeholderTimer);
    placeholderTimer = null;
  }
  currentPlaceholderMode = mode;
  isPlaceholderDeleting = false;
  
  if (!agentInput) return;
  if (agentInput.value.length > 0) return;

  const list = COMPOSER_PLACEHOLDERS[currentPlaceholderMode] || COMPOSER_PLACEHOLDERS.public;
  const currentText = list[placeholderMsgIndex % list.length];
  agentInput.placeholder = currentText;
  placeholderCharIndex = currentText.length;
  isPlaceholderDeleting = true;
  placeholderTimer = setTimeout(tickRotatingPlaceholder, 2800);
}

function stopRotatingPlaceholder() {
  if (placeholderTimer) {
    clearTimeout(placeholderTimer);
    placeholderTimer = null;
  }
}

function resumeRotatingPlaceholderIfNeeded() {
  if (!agentInput) return;
  if (agentInput.value.length === 0 && !placeholderTimer && !agentInput.disabled) {
    const list = COMPOSER_PLACEHOLDERS[currentPlaceholderMode] || COMPOSER_PLACEHOLDERS.public;
    const currentText = list[placeholderMsgIndex % list.length];
    agentInput.placeholder = currentText;
    placeholderCharIndex = currentText.length;
    isPlaceholderDeleting = true;
    placeholderTimer = setTimeout(tickRotatingPlaceholder, 2800);
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopRotatingPlaceholder();
  } else {
    resumeRotatingPlaceholderIfNeeded();
  }
});

if (noteTypeSelect && chatInputWrapper) {
  const chatFooterWrapper = document.getElementById("chat-footer-wrapper");
  const internalNoteBanner = document.getElementById("internal-note-banner");
  const switchToReplyBtn = document.getElementById("switch-to-reply-btn");

  if (switchToReplyBtn) {
    switchToReplyBtn.addEventListener("click", () => {
      noteTypeSelect.value = "public";
      noteTypeSelect.dispatchEvent(new Event("change"));
    });
  }

  function updatePlaceholder() {
    const sendBtn = document.getElementById("agent-send-btn");
    const modeBadge = document.getElementById("send-mode-badge");

    if (noteTypeSelect.value === "internal") {
      chatInputWrapper.classList.add("internal-mode");
      chatFooterWrapper?.classList.add("internal-mode");
      internalNoteBanner?.classList.remove("hidden");
      if (modeBadge) modeBadge.textContent = "Note";
      if (sendBtn) sendBtn.title = "Add internal note (Enter)";
      startRotatingPlaceholder("internal");
    } else {
      chatInputWrapper.classList.remove("internal-mode");
      chatFooterWrapper?.classList.remove("internal-mode");
      internalNoteBanner?.classList.add("hidden");
      if (modeBadge) modeBadge.textContent = "Reply";
      if (sendBtn) sendBtn.title = "Send public reply (Enter)";
      startRotatingPlaceholder("public");
    }
  }

  // Observe the input element's width to dynamically update placeholder
  // This handles both window resizing and sidebar toggling
  const resizeObserver = new ResizeObserver(() => {
    if (noteTypeSelect.value === "internal") {
      updatePlaceholder();
    }
  });
  resizeObserver.observe(agentInput);

  noteTypeSelect.addEventListener("change", () => {
    updatePlaceholder();
    agentInput.focus();
  });

  // Start rotating placeholder on load
  updatePlaceholder();
} else if (agentInput) {
  startRotatingPlaceholder("public");
}

document.addEventListener("keydown", (e) => {
  if (e.ctrlKey && e.key.toLowerCase() === "l") {
    e.preventDefault();
    if (noteTypeSelect) {
      noteTypeSelect.value = noteTypeSelect.value === "internal" ? "public" : "internal";
      noteTypeSelect.dispatchEvent(new Event("change"));
      
      // Update active highlight visually for shortcut
      if (sendTypeOptions) {
        sendTypeOptions.forEach(opt => {
          if (opt.getAttribute("data-type") === noteTypeSelect.value) {
            opt.classList.add("is-active");
          } else {
            opt.classList.remove("is-active");
          }
        });
      }
    }
  }
});

const agentCopilotBtn = document.getElementById("agent-copilot-btn");
if (agentCopilotBtn) {
  agentCopilotBtn.addEventListener("click", async () => {
    if (!activeSessionId) return;
    
    const originalText = agentCopilotBtn.innerHTML;
    agentCopilotBtn.innerHTML = "Generating...";
    agentCopilotBtn.disabled = true;
    agentInput.disabled = true;

    try {
      const req = {
          ticket_id: activeSessionId
      };
      const res = await fetch(`${API_BASE}/copilot/suggest`, {
          method: 'POST',
          credentials: "include",
          headers: getAuthHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify(req)
      });
      if (res.ok) {
        const data = await res.json();
        // Insert suggested draft into the input field
        insertCopilotDraft(agentInput, sanitizeSuggestion(data.suggested_reply));
        
        // Render action buttons if any
        if (data.actions && data.actions.length > 0) {
            renderCopilotActions(data.actions);
        }
      }
    } catch (err) {
      console.error("Copilot failed", err);
    } finally {
      agentCopilotBtn.innerHTML = originalText;
      agentCopilotBtn.disabled = false;
      agentInput.disabled = false;
      agentInput.focus();
    }
  });
}

function renderCopilotActions(actions) {
    let actionContainer = document.getElementById('copilot-action-container');
    if (!actionContainer) {
        actionContainer = document.createElement('div');
        actionContainer.id = 'copilot-action-container';
        actionContainer.className = 'copilot-actions';
        actionContainer.style.display = 'flex';
        actionContainer.style.gap = '8px';
        actionContainer.style.marginTop = '8px';
        const inputRow = document.querySelector('.chat-input-row');
        inputRow.parentNode.insertBefore(actionContainer, inputRow.nextSibling);
    }
    
    actionContainer.innerHTML = '';
    actions.forEach(action => {
        const btn = document.createElement('button');
        btn.className = 'btn btn-secondary btn-sm';
        btn.innerHTML = `⚡ ${escapeHtml(action.label)}`;
        btn.onclick = async () => {
            btn.innerHTML = 'Executing...';
            btn.disabled = true;
            try {
                // Mock execution
                await new Promise(r => setTimeout(r, 1000));
                
                // Append action result to chat as an internal note
                const note = `[Copilot Action Executed] ${action.label}`;
                socket.send(JSON.stringify({ 
                    type: "new_message", 
                    session_id: activeSessionId,
                    message: `*Internal Note:* ${note}`,
                    is_internal: true
                }));
                
                actionContainer.innerHTML = '';
            } catch (err) {
                console.error("Action failed", err);
            }
        };
        actionContainer.appendChild(btn);
    });
}

function sendAgentReply() {
  stopAgentTypingImmediately(activeSessionId);
  let text = agentInput.value.trim();
  const previewContainer = document.getElementById("reply-preview-container");
  const isReplying = previewContainer && !previewContainer.classList.contains("hidden") && previewContainer.dataset.replyContent;
  
  if (!text && !isReplying) return;
  if (!activeSessionId || !socket || socket.readyState !== WebSocket.OPEN) return;

  const isInternal = noteTypeSelect && noteTypeSelect.value === "internal";
  
  if (isReplying) {
    const quotedText = previewContainer.dataset.replyContent.split('\n').map(line => `> ${line}`).join('\n');
    text = `> **Replying to:**\n${quotedText}\n\n` + text;
    previewContainer.classList.add("hidden");
    previewContainer.removeAttribute("data-reply-content");
  }
  
  socket.send(JSON.stringify({ type: "new_message", session_id: activeSessionId, message: text.trim(), is_internal: isInternal }));
  
  if (!isInternal) {
    conversationUnreadCounts[activeSessionId] = 0;
    readSessionIds.add(activeSessionId);
    document.getElementById("chat-seen-indicator")?.remove();
  }

  agentInput.value = "";
  drafts[activeSessionId] = ""; 
  agentInput.style.setProperty('height', '26px', 'important');
  agentInput.style.setProperty('overflow-y', 'hidden', 'important');
  document.getElementById("slash-command-popup")?.classList.remove("active");
  resumeRotatingPlaceholderIfNeeded();
}

// --- Order Context Popup ---
async function fetchOrderContext(sessionId) {
  const result = await authedFetch(`/agent/conversations/${sessionId}/order-context`);
  if (result) {
    if (result.order) {
      showOrderPopup(result.order, result.customer);
    } else {
      hideOrderPopup();
    }
    
    if (result.customer) {
      window.WRENNON_DEMO = result.demo === true;
      showCustomerSidebar(result.customer, result.demo === true, result.order);
      if (sessionId === activeSessionId && result.customer.name) {
        conversationEmail.textContent = result.customer.name;
        // Re-render pinned banner with the resolved customer name
        if (currentPinnedMessages && currentPinnedMessages.length > 0) {
          updatePinnedMessageUI();
        }
      }
    } else {
      showCustomerSidebar(null, false);
    }
  } else {
    hideOrderPopup();
  }
}

function showOrderPopup(order, customer) {
  const popup = document.getElementById('order-popup');
  const body = document.getElementById('order-popup-body');
  if (!popup || !body) return;
  
  const statusClass = `order-status-badge--${(order.status || '').toLowerCase()}`;
  
  const formatTimelineTime = (isoStr) => {
    if (!isoStr) return '';
    try {
      const d = new Date(isoStr);
      if (isNaN(d.getTime())) return isoStr;
      const is12h = getTimeFormatSetting() === "12h";
      const timePart = d.toLocaleTimeString('en-US', {
        hour: is12h ? 'numeric' : '2-digit',
        minute: '2-digit',
        hour12: is12h,
        timeZone: "Asia/Dhaka"
      });
      return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: "Asia/Dhaka" }) + ', ' + timePart;
    } catch (e) {
      return isoStr;
    }
  };

  const statuses = ['placed', 'processing', 'shipped', 'delivered'];
  let currentStatus = (order.status || 'placed').toLowerCase();
  
  const baseTimelineEvents = [
    { status: 'placed', label: 'Order Placed', time: '', icon: '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"></path>' },
    { status: 'processing', label: 'Processing', time: '', icon: '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"></polyline>' },
    { status: 'shipped', label: 'Shipped', time: '', icon: '<circle cx="9" cy="21" r="1"></circle><circle cx="20" cy="21" r="1"></circle><path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6"></path>' },
    { status: 'delivered', label: 'Delivered', time: '', icon: '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path><polyline points="22 4 12 14.01 9 11.01"></polyline>' },
  ];
  
  if (currentStatus === 'cancelled') {
      baseTimelineEvents[3] = { status: 'cancelled', label: 'Cancelled', time: '', icon: '<circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line>' };
  }

  const timelineEvents = baseTimelineEvents.map(baseEvt => {
      let time = '';
      if (order.timeline && Array.isArray(order.timeline)) {
          const matched = order.timeline.find(t => t.status === baseEvt.status);
          if (matched && matched.time) {
              time = formatTimelineTime(matched.time);
          }
      }
      return { ...baseEvt, time };
  });

  const currentStatusIndex = statuses.indexOf(currentStatus);

  let timelineHtml = timelineEvents.map((evt, i) => {
    const isCompleted = (order.timeline && Array.isArray(order.timeline)) 
        ? !!order.timeline.find(t => t.status === evt.status) 
        : (i <= currentStatusIndex);
    return { ...evt, isCompleted };
  }).reverse().map((evt, index, arr) => {
    const isLast = index === arr.length - 1;
    return `
      <div class="order-timeline-item ${!evt.isCompleted ? 'order-timeline-item--incomplete' : ''}">
        <div class="order-timeline-icon ${evt.isCompleted ? `order-timeline-icon--${evt.status}` : 'order-timeline-icon--incomplete'}">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${evt.icon}</svg>
        </div>
        ${!isLast ? '<div class="order-timeline-line"></div>' : ''}
        <div class="order-timeline-content">
          <div class="order-timeline-label">${evt.label}</div>
          ${evt.isCompleted ? `<div class="order-timeline-time">${evt.time}</div>` : ''}
        </div>
      </div>
    `;
  }).join('');

  const availableFields = [];
  
  availableFields.push({ label: 'Order ID', value: `#${escapeHtml(order.order_id)}` });
  availableFields.push({ label: 'Status', value: `<span class="order-status-badge ${statusClass}">${escapeHtml(order.status)}</span>` });
  
  if (order.items_count) {
      availableFields.push({ label: 'Items', value: `${escapeHtml(order.items_count)} items` });
  } else if (order.items && order.items.length) {
      availableFields.push({ label: 'Items', value: `${order.items.length} items` });
  }
  
  if (order.order_date) availableFields.push({ label: 'Date', value: escapeHtml(order.order_date) });
  if (order.total_amount) availableFields.push({ label: 'Total', value: escapeHtml(order.total_amount) });
  
  if ((order.status || '').toLowerCase() === 'shipped' || (order.status || '').toLowerCase() === 'delivered') {
      if (order.tracking_url || order.carrier) {
          let labelHtml = `<span style="display:flex; align-items:center; gap: 4px;">Tracking ${order.carrier ? `<span style="padding: 1px 4px; background: color-mix(in srgb, var(--ink) 8%, transparent); border-radius: 4px; font-family: var(--font-sans); font-size: 10px; font-weight: 600; color: var(--ink); text-transform: none; letter-spacing: normal;">${escapeHtml(order.carrier)}</span>` : ''}</span>`;
          let valueHtml = '';
          if (order.tracking_url) {
              const trackingTitle = order.carrier ? `Track on ${order.carrier}` : 'Track Shipment';
              valueHtml = `<div style="display: flex; align-items: center; gap: 4px; line-height: 1.2; min-width: 0;"><a href="${escapeAttr(safeHttpUrl(order.tracking_url))}" target="_blank" rel="noopener noreferrer" style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 140px; display: inline-block;" title="${escapeAttr(safeHttpUrl(order.tracking_url))}">${escapeHtml(trackingTitle)}</a><button class="icon-action-btn" style="padding: 2px; height: 18px; width: 18px; margin: 0; min-height: 0; min-width: 0; flex-shrink: 0;" data-copy="${escapeAttr(safeHttpUrl(order.tracking_url))}" onclick="navigator.clipboard.writeText(this.dataset.copy)" title="Copy tracking URL"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg></button></div>`;
          } else {
              valueHtml = `<span style="color: var(--text-muted);">No tracking link</span>`;
          }
          availableFields.push({ 
              label: labelHtml, 
              value: valueHtml
          });
      }
  }
  
  if (order.eta && (order.status || '').toLowerCase() !== 'delivered' && (order.status || '').toLowerCase() !== 'cancelled') {
      availableFields.push({ label: 'ETA', value: escapeHtml(order.eta) });
  }
  
  const invoiceUrl = order.invoice_url || (order.order_id ? `https://wrennon.com/invoice/${order.order_id}` : null);
  if (order.payment_method || invoiceUrl) {
      let paymentBadge = order.payment_method ? `<span style="padding: 1px 4px; background: color-mix(in srgb, var(--ink) 8%, transparent); border-radius: 4px; font-family: var(--font-sans); font-size: 10px; font-weight: 600; color: var(--ink); text-transform: none; letter-spacing: normal;">${escapeHtml(order.payment_method)}</span>` : '';
      let labelHtml = `<span style="display:flex; align-items:center; gap: 4px;">${order.payment_method ? 'Payment ' : 'Invoice'}${paymentBadge}</span>`;
      let valueHtml = '';
      if (invoiceUrl) {
          valueHtml = `<div style="display: flex; align-items: center; gap: 4px; line-height: 1.2; min-width: 0;"><a href="${escapeAttr(safeHttpUrl(invoiceUrl))}" target="_blank" rel="noopener noreferrer" style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 140px; display: inline-block; color: var(--accent); font-weight: 600; text-decoration: underline;" title="${escapeAttr(safeHttpUrl(invoiceUrl))}">View Invoice</a><button class="icon-action-btn" style="padding: 2px; height: 18px; width: 18px; margin: 0; min-height: 0; min-width: 0; flex-shrink: 0;" data-copy="${escapeAttr(safeHttpUrl(invoiceUrl))}" onclick="navigator.clipboard.writeText(this.dataset.copy); if (window.showToast) window.showToast('Invoice link copied', 'info');" title="Copy invoice URL"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg></button></div>`;
      } else {
          valueHtml = `<span style="color: var(--text-muted);">No invoice link</span>`;
      }
      availableFields.push({ 
              label: labelHtml, 
              value: valueHtml
      });
  }
  if (order.shipping_method) availableFields.push({ label: 'Shipping', value: escapeHtml(order.shipping_method) });

  const fieldsHtml = availableFields.map(f => {
      return `<div class="order-popup__field"${f.span ? ` style="grid-column: span ${f.span};"` : ''}><span class="order-popup__label">${f.label}</span><span class="order-popup__value">${f.value}</span></div>`;
  }).join('');

  body.innerHTML = `
    <div class="order-popup__details-col">
      ${fieldsHtml}
    </div>
    <div class="order-popup__timeline-col">
      ${timelineHtml}
    </div>
  `;
  popup.classList.remove('hidden');
  body.classList.remove('hidden');
  const toggleBtn = document.getElementById('order-popup-toggle');
  if (toggleBtn) toggleBtn.style.transform = '';
}

function hideOrderPopup() {
  const popup = document.getElementById('order-popup');
  if (popup) popup.classList.add('hidden');
}

// Toggle button for order popup
document.addEventListener('click', (e) => {
  const toggleBtn = e.target.closest('#order-popup-toggle');
  if (toggleBtn) {
    const body = document.getElementById('order-popup-body');
    if (body) {
      body.classList.toggle('hidden');
      toggleBtn.style.transform = body.classList.contains('hidden') ? 'rotate(180deg)' : '';
    }
  }
});

// --- Resolving a conversation ---
resolveBtn.addEventListener("click", async () => {
  if (!activeSessionId) return;
  if (!resolveBtn.classList.contains("is-resolved") && localStorage.getItem("wrennon_confirm_resolve") === "true") {
    if (!confirm("Mark this conversation as resolved?")) return;
  }
  const result = await authedFetch(`/agent/conversations/${activeSessionId}/resolve`, "POST");
  if (result) {
    const resolvedTime = result.resolved_at || new Date().toISOString();
    updateResolveUI(true, resolvedTime);
    loadConversations();
  }
});

// --- Helpers ---
async function authedFetch(path, method = "GET", body = null) {
  try {
    const headers = getAuthHeaders(body ? { "Content-Type": "application/json" } : {});
    const options = {
      method,
      credentials: "include",
      headers,
    };
    if (body) {
      options.body = JSON.stringify(body);
    }
    const response = await fetch(`${API_BASE}${path}`, options);
    if (response.status === 401) {
      logout();
      return null;
    }
    if (!response.ok) return null;
    const text = await response.text();
    if (!text) return {};
    try {
      return JSON.parse(text);
    } catch (e) {
      return text;
    }
  } catch (err) {
    console.error(err);
    return null;
  }
}

// Only http(s) URLs may reach href/src/clipboard (blocks javascript: / data: URLs
// coming from commerce-platform data).
function safeHttpUrl(url) {
  try {
    const u = new URL(String(url || ""), location.href);
    return (u.protocol === "https:" || u.protocol === "http:") ? u.href : "";
  } catch (e) { return ""; }
}

// Copilot output is untrusted model text that an agent may send on as-is: strip
// images / raw HTML / non-http links before it lands in the reply box.
function sanitizeSuggestion(text) {
  return String(text || "")
    .replace(/!\[[^\]]*\]\([^)]*\)/g, "")
    .replace(/<[^>]{1,200}>/g, "")
    .replace(/\[([^\]]+)\]\((?!https?:\/\/)[^)]*\)/gi, "$1");
}

function renderMarkdown(text) {
  if (!text) return "";
  const lines = text.split("\n");
  let html = "";
  let inList = false;
  let listTag = "ul";
  let prevWasEmpty = false;

  const closeList = () => {
    if (inList) {
      html += `</${listTag}>`;
      inList = false;
    }
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      closeList();
      prevWasEmpty = true;
      continue;
    }

    const numbered = line.match(/^(\d+)[.)]\s+(.*)/);
    const bulleted = line.match(/^[-*•+⁃◦]\s+(.*)/);
    const blockquoted = line.match(/^>\s*(.*)/);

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
      const pClass = prevWasEmpty ? ' class="msg-p--para-break"' : '';
      html += `<p${pClass}>${inlineMarkdown(line)}</p>`;
    }
    prevWasEmpty = false;
  }
  closeList();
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
    }
    const maskedTitle = formatLinkTitle(fullUrl, '') + linkHostSuffix(fullUrl);
    return `<a href="${escapeAttr(fullUrl)}" target="_blank" rel="noopener noreferrer nofollow" title="${escapeAttr(fullUrl)}" style="color: var(--accent); text-decoration: underline;">${escapeHtml(maskedTitle)}</a>${trailing}`;
  });
}

function inlineMarkdown(text) {
  let escaped = escapeHtml(text);
  escaped = escaped.replace(/\[Audio\]\(([^)]+)\)/g, (match, url) => {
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
      `<audio preload="metadata" src="${safeUrl}" onloadedmetadata="const d = this.duration; if(d && d !== Infinity) { this.parentElement.querySelector('.voice-player__time').textContent = Math.floor(d/60) + ':' + Math.floor(d%60).toString().padStart(2, '0'); }"></audio>` +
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
  escaped = escaped.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  escaped = escaped.replace(/@\[([^\]]+)\]/g, '<span class="agent-mention" style="color: var(--accent); font-weight: 600; background: var(--accent-glow); padding: 0 4px; border-radius: 4px;">@$1</span>');
  escaped = escaped.replace(/@([a-zA-Z0-9_]+)/g, '<span class="agent-mention" style="color: var(--accent); font-weight: 600; background: var(--accent-glow); padding: 0 4px; border-radius: 4px;">@$1</span>');
  return escaped;
}

function escapeAttr(text) {
  // escapeHtml() (below) already neutralized & < > in the whole message
  // before these URL groups were captured out of it, but it does NOT
  // escape quote characters. These captured URLs get interpolated
  // straight into double-quoted HTML attributes (href/src/data-src), so
  // a URL containing a literal " could otherwise break out of the
  // attribute and inject arbitrary attributes/event handlers — this was
  // the actual exploit path (a crafted customer message could steal an
  // agent's JWT out of localStorage the moment the agent opened the
  // conversation). Closes that gap.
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

  // Pause all other players first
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

function getTimeFormatSetting() {
  return localStorage.getItem("wrennon_time_format") || "12h";
}

function parseIsoDate(isoString) {
  if (!isoString) return null;
  const str = String(isoString).trim();
  const normalized = str.includes(' ') && !str.includes('T') ? str.replace(' ', 'T') : str;
  const date = new Date(normalized);
  return isNaN(date.getTime()) ? null : date;
}

function formatTime(isoString) {
  if (!isoString) return '';
  const date = parseIsoDate(isoString);
  if (!date) return isoString;
  const is12h = getTimeFormatSetting() === "12h";
  return date.toLocaleTimeString('en-US', {
    hour: is12h ? 'numeric' : '2-digit',
    minute: '2-digit',
    hour12: is12h,
    timeZone: "Asia/Dhaka"
  });
}

function formatSidebarTime(isoString) {
  if (!isoString) return '';
  const date = parseIsoDate(isoString);
  if (!date) return '';
  const now = new Date();
  
  const dateKey = date.toLocaleDateString('en-CA', { timeZone: 'Asia/Dhaka' });
  const todayKey = now.toLocaleDateString('en-CA', { timeZone: 'Asia/Dhaka' });
  
  const yDate = new Date(now);
  yDate.setDate(yDate.getDate() - 1);
  const yesterdayKey = yDate.toLocaleDateString('en-CA', { timeZone: 'Asia/Dhaka' });

  const isToday = dateKey === todayKey;
  const isYesterday = dateKey === yesterdayKey;
  const isSameYear = date.getFullYear() === now.getFullYear();

  const dateFormatted = date.toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    ...(isSameYear ? {} : { year: 'numeric' }),
    timeZone: "Asia/Dhaka"
  });

  if (isToday) {
    return formatTime(isoString);
  } else if (isYesterday) {
    return 'Yesterday';
  } else {
    return dateFormatted;
  }
}

function formatResolvedTime(isoString) {
  if (!isoString) return '';
  const date = parseIsoDate(isoString);
  if (!date) return isoString;
  const now = new Date();
  const timeFormatted = formatTime(isoString);
  
  const dateKey = date.toLocaleDateString('en-CA', { timeZone: 'Asia/Dhaka' });
  const todayKey = now.toLocaleDateString('en-CA', { timeZone: 'Asia/Dhaka' });
  
  const yDate = new Date(now);
  yDate.setDate(yDate.getDate() - 1);
  const yesterdayKey = yDate.toLocaleDateString('en-CA', { timeZone: 'Asia/Dhaka' });

  const isToday = dateKey === todayKey;
  const isYesterday = dateKey === yesterdayKey;
  const isSameYear = date.getFullYear() === now.getFullYear();

  const dateFormatted = date.toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    ...(isSameYear ? {} : { year: 'numeric' }),
    timeZone: "Asia/Dhaka"
  });

  if (isToday) {
    return `Today, ${timeFormatted}`;
  } else if (isYesterday) {
    return `Yesterday (${dateFormatted}), ${timeFormatted}`;
  } else {
    return `${dateFormatted}, ${timeFormatted}`;
  }
}

function updateTimeFormatUI(fmt) {
  const pill = document.getElementById("current-time-format-pill");
  if (pill) pill.textContent = fmt === "24h" ? "24-hour" : "12-hour";

  document.querySelectorAll(".time-format-option, .time-format-card").forEach(opt => {
    opt.classList.toggle("active", opt.dataset.timeFormat === fmt);
  });
}

function applyTimeFormat(fmt) {
  localStorage.setItem("wrennon_time_format", fmt);
  updateTimeFormatUI(fmt);

  // 1. Update message timestamps in active conversation
  document.querySelectorAll('.msg-content[data-iso-timestamp]').forEach(el => {
    const iso = el.dataset.isoTimestamp;
    const timeSpan = el.querySelector('.msg-time');
    if (iso && timeSpan) {
      timeSpan.textContent = formatTime(iso);
    }
  });

  // 2. Update resolve timestamp badge if visible
  const resolveTimeEl = document.getElementById("resolve-time");
  if (resolveTimeEl && resolveTimeEl.dataset.timestamp) {
    const span = resolveTimeEl.querySelector('span');
    if (span) {
      span.textContent = formatResolvedTime(resolveTimeEl.dataset.timestamp);
    } else {
      resolveTimeEl.innerHTML = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="margin-right:3px; opacity:0.8;"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg><span>${formatResolvedTime(resolveTimeEl.dataset.timestamp)}</span>`;
    }
  }

  // 3. Update sidebar conversation items
  document.querySelectorAll('.conv-item[data-updated-at]').forEach(item => {
    const iso = item.dataset.updatedAt;
    const timeEl = item.querySelector('.conv-item-time');
    if (iso && timeEl) {
      timeEl.textContent = formatSidebarTime(iso);
    }
  });
}

function updateResolveUI(isResolved, updatedAt) {
  const resolveBtn = document.getElementById("resolve-btn");
  const resolveTimeEl = document.getElementById("resolve-time");
  if (!resolveBtn) return;

  if (isResolved) {
    updateConversationHeaderWaitBadge(null, false);
    if (activeSessionId) updateWaitBadgeInList(activeSessionId, null, false);
    document.getElementById("chat-seen-indicator")?.remove();
    resolveBtn.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" style="margin-right:4px;"><polyline points="20 6 9 17 4 12"></polyline></svg><span>Resolved</span>`;
    resolveBtn.disabled = true;
    resolveBtn.classList.remove("btn-primary");
    resolveBtn.classList.add("is-resolved");
    if (resolveTimeEl) {
      if (updatedAt) {
        resolveTimeEl.dataset.timestamp = updatedAt;
        resolveTimeEl.innerHTML = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="margin-right:3px; opacity:0.8;"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg><span>${formatResolvedTime(updatedAt)}</span>`;
        resolveTimeEl.classList.remove("hidden");
      } else {
        resolveTimeEl.classList.add("hidden");
        delete resolveTimeEl.dataset.timestamp;
      }
    }
  } else {
    resolveBtn.innerHTML = `<span>Mark resolved</span>`;
    resolveBtn.disabled = false;
    resolveBtn.classList.add("btn-primary");
    resolveBtn.classList.remove("is-resolved");
    if (resolveTimeEl) {
      resolveTimeEl.classList.add("hidden");
      delete resolveTimeEl.dataset.timestamp;
    }
  }
}

function logout() {
  const hadClientSession = Boolean(
    _agentToken ||
    localStorage.getItem("agent_token") ||
    localStorage.getItem("agent_username") ||
    socket ||
    reconnectTimeout ||
    (dashboard && !dashboard.classList.contains("hidden"))
  );
  if (_isLoggedOut && !hadClientSession) {
    return;
  }
  _isLoggedOut = true;
  _intentionalSocketClose = true;

  if (reconnectTimeout) {
    clearTimeout(reconnectTimeout);
    reconnectTimeout = null;
  }
  if (_wsOpenSyncTimeout) {
    clearTimeout(_wsOpenSyncTimeout);
    _wsOpenSyncTimeout = null;
  }
  reconnectAttempts = 0;

  if (socket) {
    const activeSocket = socket;
    socket = null;
    activeSocket.onopen = null;
    activeSocket.onclose = null;
    activeSocket.onerror = null;
    activeSocket.onmessage = null;
    try { activeSocket.close(); } catch (_) {}
  }

  // Send a single best-effort logout so the server revokes any still-valid
  // token and clears the httpOnly access_token cookie cleanly.
  fetch(`${API_BASE}/agent/logout`, {
    method: "POST",
    credentials: "include",
    headers: getAuthHeaders(),
  }).catch(() => {});

  _agentToken = null;
  localStorage.removeItem("agent_token");
  localStorage.removeItem("agent_username");
  localStorage.removeItem("agent_role");
  localStorage.removeItem("agent_dp_url");
  localStorage.removeItem("agent_full_name");
  localStorage.removeItem("agent_employee_id");
  localStorage.removeItem("agent_totp_enabled");
  localStorage.removeItem("agent_can_manage_api_keys");
  
  const antiFlash = document.getElementById('anti-flash-style');
  if(antiFlash) antiFlash.remove();
  
  dashboard.classList.add("hidden");
  dashboard.style.setProperty("display", "none", "important");
  loginScreen.style.removeProperty("display");
  loginScreen.classList.remove("hidden");
}

// --- Auto Login ---
document.addEventListener("DOMContentLoaded", async () => {
  const savedUsername = localStorage.getItem("agent_username");
  const savedRole = localStorage.getItem("agent_role");
  const savedDp = localStorage.getItem("agent_dp_url");
  
  if (savedUsername) {
    // We make a test request to see if we're authenticated, since the token is an HTTP-only cookie.
    const checkAuth = await authedFetch("/agent/conversations/needs-attention");
    
    if (checkAuth) {
      loginScreen.classList.add("hidden");
      loginScreen.style.setProperty("display", "none", "important");
      dashboard.classList.remove("hidden");
      dashboard.style.removeProperty("display");
      
      if (savedDp) {
        const dpEl = document.getElementById("agent-profile-dp");
        if (dpEl) dpEl.src = savedDp;
      }
      
      if (savedRole === "manager" || savedRole === "admin") {
        const adminBtn = document.getElementById("admin-dashboard-btn");
        if (adminBtn) {
          adminBtn.classList.remove("hidden");
          adminBtn.addEventListener("click", () => {
            window.location.href = "admin_dashboard.html?v=" + new Date().getTime();
          });
        }
      }

      // Sync agent preferences and metadata from backend
      let prefData = null;
      try {
        prefData = await authedFetch("/agent/preferences");
        if (prefData) {
          syncAgentMetadata(prefData);
          if (typeof prefData.suggestions_enabled === "boolean") {
            agentSuggestionsEnabled = prefData.suggestions_enabled;
          } else {
            const localPref = localStorage.getItem("agent_suggestions_enabled_" + savedUsername);
            agentSuggestionsEnabled = localPref !== "false";
          }
        } else {
          const localPref = localStorage.getItem("agent_suggestions_enabled_" + savedUsername);
          agentSuggestionsEnabled = localPref !== "false";
        }
      } catch (e) {
        const localPref = localStorage.getItem("agent_suggestions_enabled_" + savedUsername);
        agentSuggestionsEnabled = localPref !== "false";
      }
      localStorage.setItem("agent_suggestions_enabled_" + savedUsername, agentSuggestionsEnabled ? "true" : "false");
      updateSuggestionsUI();
      window.updateAdminShortcutVisibility?.();
      window.syncSettingsAccountInfo?.();

      // Deep-link hash routing for Settings tabs (e.g., #settings-account, #settings-shortcuts)
      if (window.location.hash && window.location.hash.startsWith("#settings")) {
        const requestedTab = window.location.hash === "#settings" ? "appearance" : window.location.hash.replace(/^#settings-/, "");
        if (typeof window.openSettingsModal === "function") {
          setTimeout(() => window.openSettingsModal(requestedTab || "appearance"), 60);
        }
      }
      
      _isLoggedOut = false;
      connectSocket();
      loadConversations();
      loadAgents(); // same fix as the fresh-login path above — this is the
                     // "already logged in, cookie still valid" restore path.
    } else {
      logout();
    }
  }
});

// --- Resizable Sidebar Logic ---
const resizer = document.getElementById("resizer");
const sidebar = document.getElementById("sidebar");
let isResizing = false;

if (resizer && sidebar) {
  resizer.addEventListener("mousedown", (e) => {
    isResizing = true;
    document.body.style.cursor = "col-resize";
    e.preventDefault(); // Prevent text selection
  });

  document.addEventListener("mousemove", (e) => {
    if (!isResizing) return;
    const newWidth = e.clientX - sidebar.getBoundingClientRect().left;
    if (newWidth >= 200 && newWidth <= window.innerWidth * 0.7) {
      sidebar.style.width = `${newWidth}px`;
    }
  });

  document.addEventListener("mouseup", () => {
    if (isResizing) {
      isResizing = false;
      document.body.style.cursor = "default";
    }
  });
}

// --- Tab switching logic for theme dropdown ---
document.querySelectorAll('.theme-tab').forEach(tab => {
  tab.addEventListener('click', (e) => {
    e.stopPropagation(); // prevent dropdown from closing
    const targetId = tab.getAttribute('data-target');
    const dropdown = tab.closest('.theme-dropdown-menu');
    
    // Remove active class from all tabs
    dropdown.querySelectorAll('.theme-tab').forEach(t => t.classList.remove('active'));
    tab.classList.add('active');
    
    // Hide all contents
    dropdown.querySelectorAll('.theme-tab-content').forEach(c => c.classList.add('hidden'));
    
    // Show target content
    const targetContent = dropdown.querySelector('#' + targetId);
    if(targetContent) targetContent.classList.remove('hidden');
  });
});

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

// ── Customer Details Logic ──

function extractAndShowCustomerDetails(text) {
  // Handled entirely by the backend now; UI auto-updates on fetchOrderContext.
}

// The panel itself lives in customer-panel.js; these keep the older call sites working.
function showCustomerSidebar(customer, isDemo = false, order = null) { if (window.CustomerPanel) window.CustomerPanel.setOrderContext(customer, isDemo, order); }
function hideCustomerSidebar() { if (window.CustomerPanel) window.CustomerPanel.hide(); }
function clearCustomerSidebar() { if (window.CustomerPanel) window.CustomerPanel.reset(); }

// ── Ticket Properties Bar: priority / assignee / tags ──
// State for whichever conversation is currently open. Kept separate from
// the customer-sidebar state above (currentlyShowingCustomerId) since a
// conversation can have properties even when no customer record was
// matched yet (order-context lookup can fail independently).
let currentTicketProperties = { priority: "normal", tags: [], assigned_agent: null };

const PRIORITY_LABELS = { low: "Low", normal: "Normal", high: "High", urgent: "Urgent" };

function initials(name) {
  if (!name) return "?";
  const parts = name.trim().split(/\s+/);
  return parts.length > 1
    ? (parts[0][0] + parts[parts.length - 1][0]).toUpperCase()
    : name.slice(0, 2).toUpperCase();
}

function renderPriorityBadge(priority) {
  const badge = document.getElementById("priority-badge");
  const label = document.getElementById("priority-label");
  if (!badge || !label) return;
  const p = PRIORITY_LABELS[priority] ? priority : "normal";
  badge.className = `priority-badge priority-badge--${p}`;
  badge.querySelector(".priority-dot").className = `priority-dot priority-dot--${p}`;
  label.textContent = PRIORITY_LABELS[p];

  document.querySelectorAll("#priority-dropdown .tp-dropdown__item").forEach(item => {
    item.classList.toggle("tp-dropdown__item--active", item.dataset.priority === p);
  });
}

function renderAssigneeBadge(username) {
  const avatar = document.getElementById("assignee-avatar");
  const label = document.getElementById("assignee-label");
  if (!avatar || !label) return;
  if (!username) {
    avatar.textContent = "?";
    avatar.className = "assignee-avatar assignee-avatar--unassigned";
    label.textContent = "Unassigned";
    return;
  }
  const entry = AGENT_DIRECTORY.find(a => a.username === username);
  const display = entry ? (entry.full_name || entry.username) : username;
  avatar.textContent = initials(display);
  avatar.className = "assignee-avatar";
  label.textContent = display;
}

function renderAssigneeDropdown() {
  const dropdown = document.getElementById("assignee-dropdown");
  if (!dropdown) return;
  const current = currentTicketProperties.assigned_agent;
  const unassignedActive = !current ? "tp-dropdown__item--active" : "";
  let html = `<button class="tp-dropdown__item ${unassignedActive}" data-assignee=""><span class="assignee-avatar assignee-avatar--unassigned" style="width:18px;height:18px;font-size:9px;">?</span>Unassigned</button>`;
  for (const a of AGENT_DIRECTORY) {
    const active = a.username === current ? "tp-dropdown__item--active" : "";
    const display = a.full_name || a.username;
    html += `<button class="tp-dropdown__item ${active}" data-assignee="${escapeHtml(a.username)}"><span class="assignee-avatar" style="width:18px;height:18px;font-size:9px;">${escapeHtml(initials(display))}</span>${escapeHtml(display)}</button>`;
  }
  dropdown.innerHTML = html;
}

function renderTagChips(tags) {
  const container = document.getElementById("tag-chips");
  if (!container) return;
  container.innerHTML = (tags || []).map(tag => `
    <span class="tp-tag-chip tp-tag-chip--chat" title="Tag: ${escapeHtml(tag)}">
      ${escapeHtml(tag)}
      <button class="tp-tag-chip__remove" data-tag="${escapeHtml(tag)}" aria-label="Remove tag ${escapeHtml(tag)}">
        <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
      </button>
    </span>
  `).join("");
  updateViaMediaPosition();
}

function resetTicketPropertiesBar() {
  currentTicketProperties = { priority: "normal", tags: [], assigned_agent: null };
  renderPriorityBadge("normal");
  renderAssigneeBadge(null);
  renderAssigneeDropdown();
  renderTagChips([]);
  document.getElementById("priority-dropdown")?.classList.add("hidden");
  document.getElementById("assignee-dropdown")?.classList.add("hidden");
  renderCsatBadge(null, null);
  updateConversationHeaderWaitBadge(null, false);
}

async function loadTicketProperties(sessionId) {
  const result = await authedFetch(`/agent/conversations/${sessionId}`);
  if (!result || activeSessionId !== sessionId) return; // conversation switched again before this resolved
  currentTicketProperties = {
    priority: result.priority || "normal",
    tags: result.tags || [],
    assigned_agent: result.assigned_agent || null,
    sla_status: result.sla_status || null,
  };
  renderPriorityBadge(currentTicketProperties.priority);
  renderAssigneeDropdown();
  renderAssigneeBadge(currentTicketProperties.assigned_agent);
  renderTagChips(currentTicketProperties.tags);
  renderCsatBadge(result.csat_rating, result.csat_comment);
  if (result.customer_waiting !== undefined) {
    updateConversationHeaderWaitBadge(result.waiting_since, result.customer_waiting && !result.resolved, result.sla_status);
  }
  updateViaMediaPosition();
  if (result.resolved !== undefined) {
    updateResolveUI(!!result.resolved, result.resolved_at || result.updated_at);
  }
  
  const mergeContainer = document.getElementById('merge-banner-container');
  if (mergeContainer) {
      if (result.merged_into_session_id) {
          mergeContainer.style.display = 'block';
          mergeContainer.innerHTML = `
              <div style="display:flex; align-items:center; gap:8px;">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 18l-6-6 6-6"/></svg>
                  <span>This ticket has been merged into <a href="#" onclick="window.loadConversation('${result.merged_into_session_id}'); return false;" style="color:var(--accent-main); font-weight:500;">Ticket ${result.merged_into_short_id || result.merged_into_session_id.substring(0,8)}</a></span>
              </div>
          `;
      } else if (result.merged_from && result.merged_from.length > 0) {
          mergeContainer.style.display = 'block';
          const links = result.merged_from.map(m => `<a href="#" onclick="window.loadConversation('${m.session_id}'); return false;" style="color:var(--accent-main); font-weight:500;">Ticket ${m.short_id || m.session_id.substring(0,8)}</a>`).join(', ');
          mergeContainer.innerHTML = `
              <div style="display:flex; align-items:center; gap:8px;">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 18l-6-6 6-6"/></svg>
                  <span>${result.merged_from.length} ticket(s) merged into this one: ${links}</span>
              </div>
          `;
      } else {
          mergeContainer.style.display = 'none';
          mergeContainer.innerHTML = '';
      }
  }
}

function renderCsatBadge(rating, comment) {
  const badge = document.getElementById("csat-badge");
  if (!badge) return;
  if (!rating) {
    badge.classList.add("hidden");
    badge.textContent = "";
    badge.removeAttribute("title");
    return;
  }
  badge.classList.remove("hidden");
  badge.textContent = "★".repeat(rating) + "☆".repeat(5 - rating);
  badge.title = comment ? `CSAT: ${rating}/5 — "${comment}"` : `CSAT: ${rating}/5`;
}

async function saveTicketProperty(fields) {
  if (!activeSessionId) return;
  const result = await authedFetch(`/agent/conversations/${activeSessionId}/properties`, "PATCH", fields);
  if (!result) return;
  currentTicketProperties = {
    priority: result.priority || "normal",
    tags: result.tags || [],
    assigned_agent: result.assigned_agent || null,
  };
  renderPriorityBadge(currentTicketProperties.priority);
  renderAssigneeDropdown();
  renderAssigneeBadge(currentTicketProperties.assigned_agent);
  renderTagChips(currentTicketProperties.tags);
  loadConversations(); // list rows show priority/tags too, keep them in sync
}
window.saveTicketProperty = saveTicketProperty;
window.getCurrentTicketProperties = () => currentTicketProperties;

function updateViaMediaPosition() {
  const session = document.getElementById("conversation-session");
  const titleRow = document.querySelector(".conv-header-title-row");
  const metaRow = document.querySelector(".conv-header-meta-row");
  const propsBar = document.getElementById("ticket-properties-bar");
  const header = document.getElementById("conversation-header");
  if (!session || !titleRow || !metaRow || !propsBar || !header) return;

  if (window.innerWidth <= 768) {
    if (session.parentElement !== metaRow) {
      metaRow.insertBefore(session, metaRow.firstChild);
    }
    return;
  }

  const infoEl = document.querySelector(".conv-header-info");
  const availableWidth = infoEl ? infoEl.clientWidth : metaRow.clientWidth;
  if (!availableWidth) return;

  const isAtBottom = (session.parentElement === metaRow);
  const sessionWidth = Math.max(session.scrollWidth, session.offsetWidth) || 115;

  let truePropsWidth = 0;
  Array.from(propsBar.children).forEach(child => {
    if (child.offsetWidth) {
      truePropsWidth += child.offsetWidth;
      const cs = window.getComputedStyle(child);
      truePropsWidth += (parseFloat(cs.marginLeft) || 0) + (parseFloat(cs.marginRight) || 0);
    }
  });
  if (propsBar.children.length > 1) {
    truePropsWidth += (propsBar.children.length - 1) * 6;
  }
  const propsWidth = Math.max(truePropsWidth, propsBar.scrollWidth, propsBar.offsetWidth) || 250;

  if (isAtBottom) {
    // Session is currently on the bottom line in its original position.
    // ONLY move up if the items on the bottom line actually overflow the available container space:
    const totalNeeded = sessionWidth + propsWidth + 8;
    const isOverflowing = (availableWidth < totalNeeded) || (metaRow.scrollWidth > availableWidth + 2);

    if (isOverflowing) {
      titleRow.appendChild(session);
    }
  } else {
    // Session is currently at the top beside the customer name.
    // Check if bottom line has enough space to take session back down to its original position:
    const neededAtBottom = propsWidth + sessionWidth + 24;

    if (availableWidth >= neededAtBottom) {
      metaRow.insertBefore(session, propsBar);
    }
  }

  // Manage divider between assignee and tags if tags wrap onto line 3
  const tagsItem = document.querySelector(".tp-item--tags");
  const assigneeItem = document.querySelector(".tp-item--assignee");
  const divider2 = document.querySelectorAll("#ticket-properties-bar .tp-divider")[1];
  if (tagsItem && assigneeItem && divider2) {
    const isWrapped = tagsItem.offsetTop > (assigneeItem.offsetTop + 4);
    divider2.style.display = isWrapped ? "none" : "inline-block";
  }
}
window.updateViaMediaPosition = updateViaMediaPosition;
window.renderTagChips = renderTagChips;

(function setupTicketPropertiesBar() {
  const priorityBadge = document.getElementById("priority-badge");
  const priorityDropdown = document.getElementById("priority-dropdown");
  const assigneeBadge = document.getElementById("assignee-badge");
  const assigneeDropdown = document.getElementById("assignee-dropdown");
  const addTagBtn = document.getElementById("add-tag-btn");
  const tagInput = document.getElementById("tag-input");
  const tagChips = document.getElementById("tag-chips");
  if (!priorityBadge || !assigneeBadge) return; // markup not present on this page

  const convHeaderEl = document.getElementById("conversation-header");
  const convInfoEl = document.querySelector(".conv-header-info");
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(() => {
      requestAnimationFrame(updateViaMediaPosition);
    });
    if (convHeaderEl) ro.observe(convHeaderEl);
    if (convInfoEl) ro.observe(convInfoEl);
  }
  window.addEventListener("resize", () => {
    requestAnimationFrame(updateViaMediaPosition);
  });

  function closeAllDropdowns(except) {
    if (priorityDropdown && priorityDropdown !== except) priorityDropdown.classList.add("hidden");
    if (assigneeDropdown && assigneeDropdown !== except) assigneeDropdown.classList.add("hidden");
  }

  function clampPopoverToViewport(popover) {
    if (!popover) return;
    const adjust = () => {
      popover.style.setProperty("left", "0px", "important");
      popover.style.setProperty("right", "auto", "important");
      const rect = popover.getBoundingClientRect();
      if (!rect.width) return;
      const margin = 12;
      const maxLeft = Math.max(margin, window.innerWidth - rect.width - margin);
      const targetLeft = Math.max(margin, Math.min(rect.left, maxLeft));
      const delta = Math.round(targetLeft - rect.left);
      if (delta !== 0) {
        popover.style.setProperty("left", `${delta}px`, "important");
      }
    };
    adjust();
    window.requestAnimationFrame(adjust);
  }

  priorityBadge.addEventListener("click", (e) => {
    e.stopPropagation();
    const willOpen = priorityDropdown.classList.contains("hidden");
    closeAllDropdowns();
    priorityDropdown.classList.toggle("hidden", !willOpen);
    if (willOpen) clampPopoverToViewport(priorityDropdown);
  });

  priorityDropdown.addEventListener("click", (e) => {
    const item = e.target.closest("[data-priority]");
    if (!item) return;
    priorityDropdown.classList.add("hidden");
    if (item.dataset.priority === currentTicketProperties.priority) return;
    saveTicketProperty({ priority: item.dataset.priority });
  });

  assigneeBadge.addEventListener("click", (e) => {
    e.stopPropagation();
    const willOpen = assigneeDropdown.classList.contains("hidden");
    closeAllDropdowns();
    assigneeDropdown.classList.toggle("hidden", !willOpen);
    if (willOpen) clampPopoverToViewport(assigneeDropdown);
  });

  assigneeDropdown.addEventListener("click", (e) => {
    const item = e.target.closest("[data-assignee]");
    if (!item) return;
    assigneeDropdown.classList.add("hidden");
    const chosen = item.dataset.assignee || null;
    if (chosen === currentTicketProperties.assigned_agent) return;
    saveTicketProperty({ assigned_agent: chosen === null ? "" : chosen });
  });

  document.addEventListener("click", () => closeAllDropdowns());

  const chatTagPopover = document.getElementById("chat-tag-popover");
  const tagSubmitBtn = document.getElementById("tag-submit-btn");

  if (addTagBtn && chatTagPopover) {
    addTagBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const isHidden = chatTagPopover.classList.toggle("hidden");
      addTagBtn.setAttribute("aria-expanded", String(!isHidden));
      if (!isHidden) {
        clampPopoverToViewport(chatTagPopover);
        if (tagInput) {
          tagInput.value = "";
          tagInput.focus();
        }
      }
    });

    document.addEventListener("click", (e) => {
      if (!chatTagPopover.contains(e.target) && !addTagBtn.contains(e.target)) {
        chatTagPopover.classList.add("hidden");
        addTagBtn.setAttribute("aria-expanded", "false");
      }
    });

    chatTagPopover.addEventListener("click", (e) => {
      const chip = e.target.closest(".chat-tag-sug-chip");
      if (chip) {
        const val = chip.getAttribute("data-tag");
        if (val && !currentTicketProperties.tags.includes(val)) {
          saveTicketProperty({ tags: [...currentTicketProperties.tags, val] });
        }
        chatTagPopover.classList.add("hidden");
        addTagBtn.setAttribute("aria-expanded", "false");
      }
    });

    function commitChatTag() {
      if (!tagInput) return;
      const val = tagInput.value.trim();
      tagInput.value = "";
      if (!val) return;
      if (!currentTicketProperties.tags.includes(val)) {
        saveTicketProperty({ tags: [...currentTicketProperties.tags, val] });
      }
      chatTagPopover.classList.add("hidden");
      addTagBtn.setAttribute("aria-expanded", "false");
    }

    if (tagSubmitBtn) {
      tagSubmitBtn.addEventListener("click", (e) => {
        e.preventDefault();
        commitChatTag();
      });
    }

    if (tagInput) {
      tagInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          commitChatTag();
        } else if (e.key === "Escape") {
          chatTagPopover.classList.add("hidden");
          addTagBtn.setAttribute("aria-expanded", "false");
        }
      });
    }
  } else if (addTagBtn && tagInput) {
    addTagBtn.addEventListener("click", () => {
      addTagBtn.classList.add("hidden");
      tagInput.classList.remove("hidden");
      tagInput.value = "";
      tagInput.focus();
    });

    function commitTagInput() {
      const value = tagInput.value.trim();
      tagInput.classList.add("hidden");
      addTagBtn.classList.remove("hidden");
      if (!value) return;
      if (currentTicketProperties.tags.includes(value)) return;
      saveTicketProperty({ tags: [...currentTicketProperties.tags, value] });
    }

    tagInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); commitTagInput(); }
      if (e.key === "Escape") { tagInput.classList.add("hidden"); addTagBtn.classList.remove("hidden"); }
    });
    tagInput.addEventListener("blur", commitTagInput);
  }

  if (tagChips) {
    tagChips.addEventListener("click", (e) => {
      const removeBtn = e.target.closest(".tp-tag-chip__remove");
      if (!removeBtn) return;
      const tagToRemove = removeBtn.dataset.tag;
      saveTicketProperty({ tags: currentTicketProperties.tags.filter(t => t !== tagToRemove) });
    });
  }
})();

// Periodic SLA Check
setInterval(() => {
  if (isAgentLoggedIn()) {
    loadConversations();
  }
}, 30000);

// Keep the operations overview current while it is open without polling in the background.
setInterval(() => {
  if (document.visibilityState === "visible" && window.currentView === "dashboard" && typeof window.loadDashboard === "function") {
    window.loadDashboard();
  }
}, 60000);

// Live Customer Wait Time & SLA Recalculation
setInterval(() => {
  document.querySelectorAll(".wait-badge[data-waiting-since]").forEach(badge => {
    const since = badge.getAttribute("data-waiting-since");
    if (!since) return;
    const slaStatus = badge.getAttribute("data-sla-status") || null;
    const state = getMergedSlaWaitState(since, null, slaStatus);
    badge.classList.remove("wait-badge--normal", "wait-badge--warning", "wait-badge--urgent", "badge--sla-breached", "badge--sla-warning", "badge--sla-ok");
    badge.classList.add(state.levelClass, state.slaClass);
    badge.title = state.titleText;
    const textEl = badge.querySelector(".wait-text");
    if (textEl) {
      textEl.textContent = state.labelText;
    }
  });
}, 15000);

// Mobile / Desktop Sidebar Toggle
document.addEventListener("DOMContentLoaded", () => {
  const mobileToggle = document.getElementById("mobile-sidebar-toggle");
  const sidebar = document.getElementById("sidebar");
  if (mobileToggle && sidebar) {
    function updateSidebarToggleIcon() {
      const isClosed = sidebar.classList.contains("sidebar-hidden");
      
      if (!isClosed) {
        mobileToggle.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="20" height="20"><rect x="3" y="3" width="18" height="18" rx="4"></rect><path d="M9 3v18"></path><rect x="3" y="3" width="6" height="18" rx="4" fill="currentColor" fill-opacity="0.22" stroke="none"></rect><path d="m15.5 15-3-3 3-3"></path></svg>';
        mobileToggle.setAttribute("title", "Close Sidebar");
        mobileToggle.setAttribute("aria-label", "Close Sidebar");
        mobileToggle.setAttribute("aria-expanded", "true");
        mobileToggle.classList.add("sidebar-is-open");
      } else {
        mobileToggle.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="20" height="20"><rect x="3" y="3" width="18" height="18" rx="4"></rect><path d="M9 3v18"></path><path d="m13 9 3 3-3 3"></path></svg>';
        mobileToggle.setAttribute("title", "Open Sidebar");
        mobileToggle.setAttribute("aria-label", "Open Sidebar");
        mobileToggle.setAttribute("aria-expanded", "false");
        mobileToggle.classList.remove("sidebar-is-open");
      }
    }

    mobileToggle.addEventListener("click", () => {
      sidebar.classList.toggle("sidebar-hidden");
      sidebar.classList.remove("sidebar-open");
      updateSidebarToggleIcon();
    });
    
    // Auto-close sidebar on very compact tablets (769px..860px) when selecting a conversation
    const originalOpenConv = openConversation;
    window.openConversation = async function(...args) {
      if (window.innerWidth <= 860 && window.innerWidth > 768) {
        sidebar.classList.add("sidebar-hidden");
        sidebar.classList.remove("sidebar-open");
        updateSidebarToggleIcon();
      }
      return originalOpenConv.apply(this, args);
    };

    updateSidebarToggleIcon();
    window.addEventListener("resize", () => {
      updateSidebarToggleIcon();
      syncResponsiveWorkspaceState();
    });
  } else {
    window.addEventListener("resize", syncResponsiveWorkspaceState);
  }

  document.getElementById("mobile-top-search-btn")?.addEventListener("click", (e) => {
    e.preventDefault();
    if (typeof window.openCommandPalette === "function") {
      window.openCommandPalette();
    }
  });
});

function syncResponsiveWorkspaceState() {
  const viewConv = document.getElementById("view-conversations");
  const activeConv = document.getElementById("active-conversation");
  const isNarrow = window.innerWidth <= 768;
  const inConversationsView = Boolean(viewConv && !viewConv.classList.contains("hidden"));
  const hasActiveConversation = Boolean(
    activeConv && !activeConv.classList.contains("hidden") && (typeof activeSessionId === "undefined" || activeSessionId)
  );

  if (isNarrow) {
    const showMobileChat = inConversationsView && hasActiveConversation;
    if (viewConv) {
      viewConv.classList.toggle("mobile-in-chat", showMobileChat);
      viewConv.scrollLeft = 0;
    }
    document.body.classList.toggle("mobile-in-chat", showMobileChat);
  } else {
    if (viewConv) viewConv.classList.remove("mobile-in-chat");
    document.body.classList.remove("mobile-in-chat");
  }
}
window.syncResponsiveWorkspaceState = syncResponsiveWorkspaceState;

// Mobile Chat Navigation with Smooth Transition
function closeMobileChat() {
  if (window.CustomerPanel && typeof window.CustomerPanel.hide === "function") {
    window.CustomerPanel.hide();
  }
  const viewConv = document.getElementById("view-conversations");
  if (viewConv) {
    viewConv.classList.remove("mobile-in-chat");
    viewConv.scrollLeft = 0;
  }
  document.body.classList.remove("mobile-in-chat");
  // Allow slide-out transition before clearing active panel on mobile back action
  if (window.innerWidth <= 768) {
    setTimeout(() => {
      if (window.innerWidth <= 768 && !document.body.classList.contains("mobile-in-chat")) {
        const activeConv = document.getElementById("active-conversation");
        if (activeConv) activeConv.classList.add("hidden");
        const emptyState = document.getElementById("empty-state");
        if (emptyState) emptyState.classList.remove("hidden");
      }
    }, 320);
  }
}
window.closeMobileChat = closeMobileChat;

document.addEventListener("DOMContentLoaded", () => {
  const mobileBackBtn = document.getElementById("mobile-back-to-list-btn");
  if (mobileBackBtn) {
    mobileBackBtn.addEventListener("click", () => {
      if (history.state && history.state.mobileChatOpen) {
        history.back();
      } else {
        closeMobileChat();
      }
    });
  }

  window.addEventListener("popstate", (e) => {
    if (window.innerWidth <= 768) {
      window._isPoppingHistory = true;
      closeMobileChat();
      window._isPoppingHistory = false;
    }
  });
});


document.addEventListener("contextmenu", (e) => {
  const msgWrapper = e.target.closest(".msg-wrapper");
  if (msgWrapper) {
    const dropdownBtn = msgWrapper.querySelector(".msg-dropdown-btn");
    if (dropdownBtn) {
      e.preventDefault();
      dropdownBtn.click();
    }
  }
});





// --- Filters and Saved Views ---
const savedViews = [];

async function loadSavedViews() {
    try {
        const res = await fetch(`${API_BASE}/agent/saved-views`, {
            headers: getAuthHeaders(),
            credentials: 'include'
        });
        if (res.ok) {
            const data = await res.json();
            savedViews.length = 0;
            savedViews.push(...data);
            renderSavedViews();
        }
    } catch (e) {
        console.error("Failed to load saved views", e);
    }
}

function renderSavedViews() {
  const container = document.getElementById("saved-views-container");
  if (!container) return;
  container.innerHTML = "";
  if (savedViews.length > 0) {
     container.style.display = "flex";
     savedViews.forEach((view, idx) => {
        const btn = document.createElement("button");
        btn.className = "badge";
        btn.style.cursor = "pointer";
        btn.style.background = "var(--bg-hover)";
        btn.style.border = "1px solid var(--border-light)";
        btn.style.color = "var(--ink)";
        btn.textContent = view.name;
        
        let filterObj = {};
        try { filterObj = JSON.parse(view.filter_json); } catch(e){}

        btn.onclick = () => {
           document.getElementById("filter-priority").value = filterObj.priority || "";
           document.getElementById("filter-assignee").value = filterObj.assignee || "";
           document.getElementById("filter-tag").value = filterObj.tag || "";
           loadConversations();
           document.getElementById("clear-filters-btn").style.display = "inline-block";
           const badge = document.getElementById("filter-active-badge");
           if (badge) badge.style.display = "block";
        };
        const delBtn = document.createElement("span");
        delBtn.innerHTML = "&times;";
        delBtn.style.marginLeft = "4px";
        delBtn.style.fontWeight = "bold";
        delBtn.onclick = async (e) => {
           e.stopPropagation();
           try {
               await fetch(`${API_BASE}/agent/saved-views/${view.id}`, {
                   method: 'DELETE',
                   headers: getAuthHeaders(),
                   credentials: 'include'
               });
               loadSavedViews();
           } catch(err) { console.error(err); }
        };
        btn.appendChild(delBtn);
        container.appendChild(btn);
     });
  } else {
     container.style.display = "none";
  }
}

document.getElementById("save-view-btn")?.addEventListener("click", async () => {
  const pri = document.getElementById("filter-priority").value;
  const ass = document.getElementById("filter-assignee").value;
  const tag = document.getElementById("filter-tag").value;
  if (!pri && !ass && !tag) return alert("Nothing to save");
  const name = prompt("Name for this view?");
  if (name) {
    const filterJson = JSON.stringify({ priority: pri, assignee: ass, tag: tag });
    try {
        await fetch(`${API_BASE}/agent/saved-views`, {
            method: 'POST',
            headers: getAuthHeaders({ 'Content-Type': 'application/json' }),
            body: JSON.stringify({ name: name, filter_json: filterJson }),
            credentials: 'include'
        });
        loadSavedViews();
    } catch(err) { console.error(err); }
  }
});

const globalFilterBtn = document.getElementById("global-filter-btn");
const globalFilterDropdown = document.getElementById("global-filter-dropdown");
if (globalFilterBtn && globalFilterDropdown) {
  globalFilterBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const willOpen = globalFilterDropdown.classList.contains("hidden");
    globalFilterDropdown.classList.toggle("hidden", !willOpen);
    globalFilterBtn.setAttribute("aria-expanded", String(willOpen));
    if (willOpen) globalFilterDropdown.querySelector("select, input")?.focus();
  });
  document.addEventListener("click", (e) => {
    if (!globalFilterDropdown.contains(e.target) && !globalFilterBtn.contains(e.target)) {
      globalFilterDropdown.classList.add("hidden");
      globalFilterBtn.setAttribute("aria-expanded", "false");
    }
  });
  globalFilterDropdown.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      globalFilterDropdown.classList.add("hidden");
      globalFilterBtn.setAttribute("aria-expanded", "false");
      globalFilterBtn.focus();
    }
    if (e.key === "Enter" && e.target.matches("input, select")) {
      e.preventDefault();
      document.getElementById("apply-filters-btn")?.click();
    }
  });
}

document.getElementById("apply-filters-btn")?.addEventListener("click", () => {
  const pri = document.getElementById("filter-priority").value;
  const ass = document.getElementById("filter-assignee").value;
  const tag = document.getElementById("filter-tag").value;
  const hasFilters = pri || ass || tag;
  document.getElementById("clear-filters-btn").style.display = hasFilters ? "inline-block" : "none";
  const badge = document.getElementById("filter-active-badge");
  if (badge) badge.style.display = hasFilters ? "block" : "none";
  loadConversations();
  globalFilterDropdown?.classList.add("hidden");
  globalFilterBtn?.setAttribute("aria-expanded", "false");
});
document.getElementById("clear-filters-btn")?.addEventListener("click", () => {
  document.getElementById("filter-priority").value = "";
  document.getElementById("filter-assignee").value = "";
  document.getElementById("filter-tag").value = "";
  document.getElementById("clear-filters-btn").style.display = "none";
  const badge = document.getElementById("filter-active-badge");
  if (badge) badge.style.display = "none";
  loadConversations();
  globalFilterDropdown?.classList.add("hidden");
  globalFilterBtn?.setAttribute("aria-expanded", "false");
});
loadSavedViews();

// --- Bulk Actions ---
const selectedConversations = new Set();
function toggleBulkSelection(cb, sessionId) {
    if (cb.checked) {
        selectedConversations.add(sessionId);
        document.getElementById("sidebar").classList.add("bulk-mode-active");
    } else {
        selectedConversations.delete(sessionId);
        if (selectedConversations.size === 0) {
            document.getElementById("sidebar").classList.remove("bulk-mode-active");
        }
    }
    updateBulkActionBar();
}

function updateBulkActionBar() {
    const selectAllCheckbox = document.getElementById("bulk-select-all-checkbox");
    const countSpan = document.getElementById("bulk-selected-count");
    if (countSpan) countSpan.textContent = selectedConversations.size;
    
    if (selectAllCheckbox) {
        const visibleCheckboxes = document.querySelectorAll(".conv-checkbox");
        const allChecked = visibleCheckboxes.length > 0 && Array.from(visibleCheckboxes).every(cb => cb.checked);
        selectAllCheckbox.checked = allChecked;
    }

    if (selectedConversations.size === 0) {
        document.getElementById("bulk-action-value-container").style.display = "none";
        document.getElementById("bulk-action-select").value = "";
    }
}

document.getElementById("bulk-cancel-btn")?.addEventListener("click", () => {
    selectedConversations.clear();
    document.querySelectorAll(".conv-checkbox").forEach(cb => cb.checked = false);
    document.getElementById("sidebar").classList.remove("bulk-mode-active");
    updateBulkActionBar();
});

document.getElementById("bulk-select-header-cancel")?.addEventListener("click", () => {
    selectedConversations.clear();
    document.querySelectorAll(".conv-checkbox").forEach(cb => cb.checked = false);
    document.getElementById("sidebar").classList.remove("bulk-mode-active");
    updateBulkActionBar();
});

document.getElementById("bulk-select-all-checkbox")?.addEventListener("change", (e) => {
    const isChecked = e.target.checked;
    document.querySelectorAll(".conv-checkbox").forEach(cb => {
        cb.checked = isChecked;
        const sessionId = cb.getAttribute("data-session-id");
        if (isChecked) {
            selectedConversations.add(sessionId);
        } else {
            selectedConversations.delete(sessionId);
        }
    });
    if (selectedConversations.size === 0 && !isChecked) {
        document.getElementById("sidebar").classList.remove("bulk-mode-active");
    } else {
        document.getElementById("sidebar").classList.add("bulk-mode-active");
    }
    updateBulkActionBar();
});

document.getElementById("bulk-action-select")?.addEventListener("change", (e) => {
    const val = e.target.value;
    const valContainer = document.getElementById("bulk-action-value-container");
    const valSelect = document.getElementById("bulk-action-value-select");
    if (val === "assign") {
        valContainer.style.display = "block";
        valSelect.innerHTML = `<option value="">Unassigned</option>`;
        const agents = document.getElementById("filter-assignee").innerHTML;
        valSelect.innerHTML = agents;
    } else if (val === "priority") {
        valContainer.style.display = "block";
        valSelect.innerHTML = `
            <option value="urgent">Urgent</option>
            <option value="high">High</option>
            <option value="normal">Normal</option>
            <option value="low">Low</option>
        `;
    } else {
        valContainer.style.display = "none";
    }
});

document.getElementById("bulk-apply-btn")?.addEventListener("click", async () => {
    const action = document.getElementById("bulk-action-select").value;
    if (!action) return;
    const val = document.getElementById("bulk-action-value-select").value;
    
    const session_ids = Array.from(selectedConversations);
    try {
        const response = await fetch(`${API_BASE}/agent/conversations/bulk`, {
            method: "PATCH",
            credentials: "include",
            headers: { 
                "Content-Type": "application/json",
                "X-Wrennon-Client": "agent-dashboard"
            },
            body: JSON.stringify({ session_ids, action: action, value: val })
        });
        if (response.ok) {
            selectedConversations.clear();
            document.querySelectorAll(".conv-checkbox").forEach(cb => cb.checked = false);
            updateBulkActionBar();
            loadConversations();
            if (activeSessionId && session_ids.includes(activeSessionId)) {
                // refresh current open conversation if it was selected
                fetchAndRenderMessages(activeSessionId);
            }
        } else {
            const err = await response.json();
            alert("Bulk action failed: " + (err.detail || ""));
        }
    } catch (e) {
        console.error("Bulk apply fetch error:", e);
        alert("Network error: " + e.message);
    }
});

// populate filter-assignee when agents are loaded
const originalLoadAgents = loadAgents;
loadAgents = async function() {
    await originalLoadAgents();
    const filterAss = document.getElementById("filter-assignee");
    if (filterAss) {
        filterAss.innerHTML = `<option value="">Assignee: All</option><option value="unassigned">Unassigned</option>`;
        Object.keys(AGENT_DIRECTORY).forEach(uname => {
            const opt = document.createElement("option");
            opt.value = uname;
            opt.textContent = AGENT_DIRECTORY[uname].full_name;
            filterAss.appendChild(opt);
        });
    }
}

// --- View Switching Logic ---
document.addEventListener('DOMContentLoaded', () => {
  const views = {
    'dashboard': document.getElementById('view-dashboard'),
    'conversations': document.getElementById('view-conversations'),
    'customers': document.getElementById('view-customers'),
    'analytics': document.getElementById('view-analytics'),
    'crm': document.getElementById('view-crm')
  };
  const btns = {
    'dashboard': document.getElementById('nav-dashboard-btn'),
    'conversations': document.getElementById('nav-conversations-btn'),
    'customers': document.getElementById('nav-customers-btn'),
    'analytics': document.getElementById('nav-analytics-btn'),
    'crm': document.getElementById('nav-crm-btn')
  };

  function switchView(viewName) {
    window.currentView = viewName;
    if (viewName !== 'conversations') {
      document.getElementById('view-conversations')?.classList.remove('mobile-in-chat');
      document.body.classList.remove('mobile-in-chat');
    }
    // Hide all views and remove active class from all buttons
    Object.keys(views).forEach(key => {
      if(views[key]) {
        views[key].classList.add('hidden');
        views[key].classList.remove('active');
      }
      if(btns[key]) btns[key].classList.remove('active');
    });

    // Show selected view and set button to active
    if(views[viewName]) {
      views[viewName].classList.remove('hidden');
      views[viewName].classList.add('active');
    }
    if(btns[viewName]) {
      btns[viewName].classList.add('active');
    }
    if (typeof window.syncResponsiveWorkspaceState === 'function') {
      window.syncResponsiveWorkspaceState();
    }

    if (typeof window.initCharts === 'function') {
      window.initCharts();
    }
    
    if (viewName === 'dashboard') {
        if (typeof window.loadDashboard === 'function') window.loadDashboard();
    } else if (viewName === 'customers') {
        if (typeof window.loadCustomers === 'function') window.loadCustomers();
    } else if (viewName === 'analytics') {
        if (typeof window.loadAnalytics === 'function') window.loadAnalytics();
    } else if (viewName === 'crm') {
        if (typeof window.loadCrmStudio === 'function') window.loadCrmStudio();
    }
  }
  window.switchView = switchView;

  // Duration formatter helper
  const formatDuration = (secs) => {
    if (!secs && secs !== 0) return "—";
    const s = Math.round(secs);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const remSec = s % 60;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${remSec > 0 ? remSec + 's' : ''}`;
    return `${s}s`;
  };

  // Helper for dynamic theme colors extraction for charts & visuals
  function getThemeColors() {
    const isDark = document.documentElement.getAttribute('data-theme')?.startsWith('dark') ||
      (document.documentElement.getAttribute('data-theme') === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
    const cs = getComputedStyle(document.documentElement);
    const ink = cs.getPropertyValue('--ink').trim() || (isDark ? '#f1f5f9' : '#0f172a');
    const inkMuted = cs.getPropertyValue('--ink-muted').trim() || (isDark ? '#94a3b8' : '#64748b');
    const inkSoft = cs.getPropertyValue('--ink-soft').trim() || (isDark ? '#cbd5e1' : '#475569');
    const line = cs.getPropertyValue('--line').trim() || (isDark ? 'rgba(255,255,255,0.08)' : 'rgba(0,0,0,0.07)');
    const surface = cs.getPropertyValue('--bg-surface').trim() || (isDark ? '#111827' : '#ffffff');
    const elevated = cs.getPropertyValue('--bg-elevated').trim() || surface;
    const tok = (name, fallback) => cs.getPropertyValue(name).trim() || fallback;
    const accent = tok('--chart-1', tok('--accent', '#3b82f6'));
    const successColor = tok('--success', '#10b981');
    const warningColor = tok('--warning', '#f59e0b');
    const dangerColor = tok('--danger', '#ef4444');
    const infoColor = tok('--info', '#0284c7');
    const aiColor = tok('--ai', '#7c3aed');

    return { isDark, ink, inkMuted, inkSoft, line, surface, elevated, accent, successColor, warningColor, dangerColor, infoColor, aiColor };
  }
  // charts are initialised from a different DOMContentLoaded closure, so share this one
  window.getThemeColors = getThemeColors;

  // ── Honest-number helpers ──────────────────────────────────────────────
  // A figure is either measured or shown as an em dash. Nothing here invents a value.
  const NO_DATA = '—';
  const fmtInt = (n) => (n === null || n === undefined) ? NO_DATA : Number(n).toLocaleString();
  const fmtPct = (n) => (n === null || n === undefined) ? NO_DATA : `${Number(n).toFixed(1)}%`;
  const sumArr = (a) => (Array.isArray(a) ? a.reduce((x, y) => x + (Number(y) || 0), 0) : 0);
  const setText = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
  const ink = (s) => escapeHtml(String(s ?? ''));

  // Show a short message over a chart that has nothing to draw, instead of drawing sample data.
  window.setChartEmpty = function(canvasId, isEmpty, message) {
    const canvas = document.getElementById(canvasId);
    if (!canvas || !canvas.parentElement) return;
    const box = canvas.parentElement;
    let el = box.querySelector(':scope > .chart-empty-state');
    if (isEmpty) {
      if (!el) { el = document.createElement('div'); el.className = 'chart-empty-state'; box.appendChild(el); }
      el.textContent = message || 'No data yet';
      el.style.display = 'flex';
      canvas.style.visibility = 'hidden';
    } else {
      if (el) el.style.display = 'none';
      canvas.style.visibility = 'visible';
    }
  };

  // Period-over-period chip: only shown when the API could really compute a comparison.
  function setDelta(id, text, lowerIsBetter) {
    const el = document.getElementById(id);
    if (!el) return;
    if (!text) { el.style.display = 'none'; el.textContent = ''; return; }
    const down = text.trim().startsWith('-');
    const good = lowerIsBetter ? down : !down;
    el.className = 'metric-badge-enterprise ' + (good ? 'badge-up' : 'badge-down');
    el.textContent = text;
    el.title = 'Compared with the previous period of the same length';
    el.style.display = '';
  }

  const statusStyle = {
    Autonomous: { badge: 'badge-auto', chip: 'copilot-chip-autonomous', label: 'AI resolved' },
    Active:     { badge: 'badge-appr', chip: 'copilot-chip-approved',   label: 'AI active' },
    Escalated:  { badge: 'badge-escl', chip: 'copilot-chip-escalated',  label: 'Escalated' },
    Resolved:   { badge: 'badge-reso', chip: 'copilot-chip-resolved',   label: 'Resolved' },
  };
  const statusIcon = {
    Autonomous: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon>',
    Active: '<circle cx="12" cy="12" r="3"></circle><path d="M12 3v3M12 18v3M3 12h3M18 12h3"></path>',
    Escalated: '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><path d="M12 9v4M12 17h.01"></path>',
    Resolved: '<polyline points="20 6 9 17 4 12"></polyline>',
  };
  const emptyNote = (text) => `<div style="padding: 24px; color: var(--ink-muted); text-align: center; font-size: 12px;">${text}</div>`;

  // 1. Dashboard loading. Every number comes from /agent/dashboard-summary, which only reports
  //    what it measured; null means "nothing to measure yet" and is shown as an em dash.
  window.loadDashboard = async function() {
    const view = document.getElementById('view-dashboard');
    if (view) view.classList.add('is-loading');
    try {
      const res = await fetch(`${API_BASE}/agent/dashboard-summary`, { headers: getAuthHeaders(), credentials: 'include' });
      if (!res.ok) { setText('dash-updated', 'Could not load'); return; }
      const data = await res.json();
      const tele = data.operational_telemetry || {};
      const team = Array.isArray(data.live_team_status) ? data.live_team_status : [];
      const people = team.filter(m => !m.is_ai);
      const colors = getThemeColors();

      setText('dash-updated', 'Updated ' + new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }));

      // queue strip
      setText('tele-open', fmtInt(tele.open_now));
      setText('tele-ai', fmtInt(tele.ai_handling));
      setText('tele-wait', fmtInt(tele.awaiting_human));
      setText('tele-p95', formatDuration(tele.p95_first_response_seconds));
      setText('tele-agents', fmtInt(people.filter(m => m.active_chats > 0).length));

      // KPI cards
      setText('metric-open-tickets', fmtInt(data.open_tickets));
      setText('metric-unassigned-badge', `${fmtInt(data.unassigned)} unassigned`);
      setText('metric-sla-compliance', fmtPct(data.sla_compliance_rate));
      setText('metric-first-response', formatDuration(data.first_response_time_seconds));
      setText('metric-solved-today', fmtInt(data.solved_today));
      setText('metric-csat', data.csat_score == null ? NO_DATA : `${Number(data.csat_score).toFixed(1)} ★`);
      setText('metric-csat-count', data.csat_count ? `${data.csat_count} rating${data.csat_count === 1 ? '' : 's'}` : 'No ratings yet');
      setText('metric-ai-deflection', fmtPct(data.ai_deflection_rate_pct));

      // today's volume chart
      const hv = data.hourly_volume || [], hai = data.hourly_ai_resolved || [], hyd = data.hourly_volume_yesterday || [];
      const totalToday = sumArr(hv);
      const aiRow = team.find(m => m.is_ai);
      const aiToday = aiRow ? (aiRow.resolved_today || 0) : sumArr(hai);
      const humanToday = people.reduce((n, m) => n + (m.resolved_today || 0), 0);
      const mainChart = window.dashboardMainChartInstance || (typeof Chart !== 'undefined' ? Chart.getChart('dashboardMainChart') : null);
      if (mainChart && mainChart.data && Array.isArray(mainChart.data.datasets)) {
        mainChart.data.labels = hv.map((_, i) => `${String(i).padStart(2, '0')}:00`);
        if (mainChart.data.datasets[0]) mainChart.data.datasets[0].data = hv;
        if (mainChart.data.datasets[1]) mainChart.data.datasets[1].data = hai;
        if (mainChart.data.datasets[2]) mainChart.data.datasets[2].data = hyd;
        mainChart.update();
      }
      window.setChartEmpty('dashboardMainChart', totalToday === 0 && sumArr(hyd) === 0, 'No conversations yet today');
      setText('dash-stat-total', fmtInt(totalToday));
      setText('dash-stat-deflected', fmtInt(aiToday));
      setText('dash-stat-escalated', fmtInt(humanToday));
      const resolvedToday = aiToday + humanToday;
      const aiShare = resolvedToday ? Math.round((aiToday / resolvedToday) * 100) : 0;
      setText('dash-ratio-label', resolvedToday ? `${aiShare}% by AI` : 'No resolutions yet');
      const rAi = document.getElementById('dash-ratio-ai'); if (rAi) rAi.style.width = resolvedToday ? `${aiShare}%` : '0%';
      const rHu = document.getElementById('dash-ratio-human'); if (rHu) rHu.style.width = resolvedToday ? `${100 - aiShare}%` : '0%';

      // SLA health: conversations waiting on a human
      const risks = Array.isArray(data.sla_risks) ? data.sla_risks : [];
      const breached = risks.filter(r => r.sla_status === 'breached').length;
      const warning = risks.filter(r => r.sla_status === 'warning').length;
      const waiting = tele.handoff_open || 0;
      const slaChart = window.dashboardSlaChartInstance || (typeof Chart !== 'undefined' ? Chart.getChart('dashboardSlaChart') : null);
      if (slaChart && slaChart.data && slaChart.data.datasets && slaChart.data.datasets[0]) {
        slaChart.data.datasets[0].data = [Math.max(0, waiting - breached - warning), warning, breached];
        slaChart.data.datasets[0].backgroundColor = [colors.successColor, colors.warningColor, colors.dangerColor];
        slaChart.data.datasets[0].borderColor = colors.surface;
        slaChart.update();
      }
      window.setChartEmpty('dashboardSlaChart', waiting === 0, 'No conversations are waiting on a human');

      const slaList = document.getElementById('sla-risk-list');
      if (slaList) {
        slaList.innerHTML = '';
        if (risks.length === 0) {
          if (waiting > 0) slaList.innerHTML = emptyNote('No SLA risks. Everything waiting is on track.');
        }
        risks.forEach(risk => {
          const mins = Math.abs(risk.minutes_remaining || 0);
          const isBreach = risk.sla_status === 'breached';
          const badge = isBreach
            ? `<span class="metric-badge-enterprise badge-down">Breached ${mins}m ago</span>`
            : `<span class="metric-badge-enterprise" style="background: var(--warning-bg); color: var(--warning-ink);">${mins}m left</span>`;
          const pct = isBreach ? 100 : Math.min(95, Math.max(30, 100 - mins * 2));
          const ticketId = risk.short_id ? `#${String(risk.short_id).toUpperCase()}` : `#${String(risk.session_id || '').substring(0, 8).toUpperCase()}`;
          const who = risk.customer_email ? risk.customer_email.split('@')[0] : 'Customer';
          const div = document.createElement('div');
          div.className = 'activity-item';
          div.style.cursor = 'pointer';
          div.innerHTML = `
            <div style="flex: 1; min-width: 0;">
              <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 2px;">
                <div style="display: flex; align-items: center; gap: 6px; min-width: 0;">
                  <span style="font-family: var(--font-mono, monospace); font-size: 11px; font-weight: 700; color: var(--accent);">${ink(ticketId)}</span>
                  <strong style="font-size: 12px; color: var(--text-main); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${ink(who)}</strong>
                </div>
                ${badge}
              </div>
              <div class="sla-progress-track"><div class="sla-progress-fill ${isBreach ? 'breached' : 'warning'}" style="width: ${pct}%;"></div></div>
              <div style="display: flex; justify-content: space-between; font-size: 10.5px; color: var(--text-dim); margin-top: 3px;">
                <span>${ink(risk.priority || 'normal')} priority</span>
                <span>${risk.assigned_agent ? `Assigned: <strong style="color: var(--text-muted);">${ink(risk.assigned_agent)}</strong>` : 'Unassigned'}</span>
              </div>
            </div>`;
          div.onclick = () => { switchView('conversations'); openConversation(risk.session_id, risk.customer_email, risk.short_id, false, risk.created_at); };
          slaList.appendChild(div);
        });
      }

      // open conversations by handler
      const open = tele.open_now || 0, aiOpen = tele.ai_handling || 0, waitOpen = tele.awaiting_human || 0;
      const withAgent = Math.max(0, open - aiOpen - waitOpen);
      setText('omni-total-badge', `${fmtInt(open)} open`);
      setText('dash-channel-total', fmtInt(open));
      setText('handler-ai-count', fmtInt(aiOpen));
      setText('handler-wait-count', fmtInt(waitOpen));
      setText('handler-agent-count', fmtInt(withAgent));
      const chChart = window.dashboardChannelChartInstance || (typeof Chart !== 'undefined' ? Chart.getChart('dashboardChannelChart') : null);
      if (chChart && chChart.data && chChart.data.datasets && chChart.data.datasets[0]) {
        chChart.data.labels = ['AI handling', 'Waiting for human', 'With an agent'];
        chChart.data.datasets[0].data = [aiOpen, waitOpen, withAgent];
        chChart.data.datasets[0].backgroundColor = [colors.aiColor, colors.warningColor, colors.accent];
        chChart.data.datasets[0].borderColor = colors.surface;
        chChart.update();
      }
      window.setChartEmpty('dashboardChannelChart', open === 0, 'Nothing is open');
      const donutCenter = document.querySelector('.channel-donut-center'); if (donutCenter) donutCenter.style.display = open === 0 ? 'none' : '';

      // team roster: real accounts only, no invented capacity figure
      setText('team-online-badge', `${people.length} agent${people.length === 1 ? '' : 's'}`);
      const teamList = document.getElementById('team-status-list');
      if (teamList) {
        teamList.innerHTML = team.length ? team.map(m => {
          const rating = m.csat == null ? NO_DATA : `★ ${Number(m.csat).toFixed(2)}`;
          return `
            <div class="team-agent-row">
              <div class="team-agent-left">
                ${m.is_ai ? '<img src="images/wren-mark.svg" class="team-agent-avatar" alt="">' : (m.avatar && !/default-avatar/.test(m.avatar) ? `<img src="${ink(m.avatar)}" class="team-agent-avatar" alt="" onerror="this.src='images/default-avatar.png?v=2'">` : initialsAvatar(m.name, m.username || m.name, 32))}
                <div>
                  <div class="team-agent-name">${ink(m.name)}</div>
                  <div class="team-agent-role">${ink(m.role)}</div>
                </div>
              </div>
              <div style="text-align: right;">
                <div style="font-size: 12px; font-weight: 700; color: var(--text-main);">${fmtInt(m.active_chats)} open</div>
                <div style="font-size: 10px; color: var(--text-dim); display: flex; gap: 4px; justify-content: flex-end;">
                  <span>${fmtInt(m.resolved_today)} solved today</span><span>•</span><span>${rating}</span>
                </div>
              </div>
            </div>`;
        }).join('') : emptyNote('No team members yet.');
      }

      // recent activity: the latest real conversation events
      const stream = document.getElementById('copilot-stream-list');
      if (stream) {
        const items = Array.isArray(data.copilot_stream) ? data.copilot_stream : [];
        stream.innerHTML = items.length ? items.map((item, idx) => {
          const st = statusStyle[item.status] || statusStyle.Resolved;
          return `
            <div class="copilot-event-row" data-idx="${idx}" style="cursor: pointer;">
              <div class="copilot-icon-badge ${st.badge}">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3">${statusIcon[item.status] || statusIcon.Resolved}</svg>
              </div>
              <div class="copilot-event-body">
                <div class="copilot-event-meta-top">
                  <div style="display: flex; align-items: center; gap: 5px;">
                    <span class="copilot-ref-code">${ink(item.ref)}</span>
                    <span class="copilot-status-chip ${st.chip}">${st.label}</span>
                  </div>
                  <span class="copilot-event-time" style="font-size: 10px; color: var(--text-dim);">${ink(item.time)}</span>
                </div>
                <div class="copilot-action-line">${ink(item.title)}</div>
                ${item.metric ? `<div class="copilot-telemetry-row"><span>${ink(item.metric)}</span></div>` : ''}
              </div>
            </div>`;
        }).join('') : emptyNote('No conversations yet.');
        stream.querySelectorAll('.copilot-event-row').forEach(row => {
          const ev = items[Number(row.dataset.idx)];
          row.onclick = () => { switchView('conversations'); openConversation(ev.session_id, ev.customer_email, ev.short_id, ev.resolved, ev.created_at); };
        });
      }
    } catch (e) {
      console.error("Failed to load dashboard summary", e);
      setText('dash-updated', 'Could not load');
    } finally {
      if (view) view.classList.remove('is-loading');
    }
  };

  // 2. Analytics Loading Logic
  window.loadAnalytics = async function(overrideRange) {
    const aView = document.getElementById('view-analytics');
    if (aView) aView.classList.add('is-loading');
    try {
      const rangeSelect = document.getElementById('analytics-date-range');
      if (overrideRange && rangeSelect) rangeSelect.value = overrideRange;
      const rangeVal = rangeSelect ? rangeSelect.value : '7d';

      // Sync active segmented button
      const segBtns = document.querySelectorAll('#analytics-range-selector .segment-btn');
      segBtns.forEach(b => b.classList.toggle('active', b.getAttribute('data-range') === rangeVal));

      const res = await fetch(`${API_BASE}/analytics/dashboard-metrics?range=${rangeVal}`, { headers: getAuthHeaders(), credentials: 'include' });
      if (res.ok) {
        const data = await res.json();
        const colors = getThemeColors();

        const [usageResponse, jobsResponse] = await Promise.all([
          fetch(`${API_BASE}/analytics/llm-usage?days=30`, { headers: getAuthHeaders(), credentials: 'include' }),
          fetch(`${API_BASE}/analytics/background-jobs`, { headers: getAuthHeaders(), credentials: 'include' }),
        ]);
        if (usageResponse.ok) {
          const usage = await usageResponse.json();
          setText('analytics-llm-spend', usage.estimated_cost_usd == null ? 'Rate unavailable' : `$${Number(usage.estimated_cost_usd).toFixed(4)}`);
          setText('analytics-llm-calls', fmtInt(usage.calls));
          setText('analytics-llm-errors', fmtInt(usage.errors));
        }
        if (jobsResponse.ok) {
          const jobs = await jobsResponse.json();
          setText('analytics-jobs-queued', fmtInt(jobs.queued));
          setText('analytics-jobs-dead', fmtInt(jobs.dead));
        }

        // KPIs: a dash means the API had nothing to measure
        setText('kpi-total-volume', fmtInt(data.total_tickets_period));
        setText('kpi-sla-compliance', fmtPct(data.sla_compliance_rate_pct));
        setText('analytics-first-response', formatDuration(data.first_response_time_seconds));
        setText('analytics-avg-resolution-time', formatDuration(data.avg_resolution_time_seconds));
        setText('analytics-one-touch', fmtPct(data.one_touch_resolutions_pct));
        const periodCsat = data.csat_avg_period ?? data.rolling_weekly_csat;
        setText('analytics-rolling-csat', periodCsat == null ? NO_DATA : `${Number(periodCsat).toFixed(2)} ★`);
        setText('analytics-csat-count', data.csat_responses ? `${data.csat_responses} rating${data.csat_responses === 1 ? '' : 's'}` : 'No ratings yet');

        const d = data.kpi_deltas || {};
        const channelNames = { web: 'Web', email: 'Email', whatsapp: 'WhatsApp', instagram: 'Instagram', facebook: 'Facebook' };
        setText('analytics-channel-breakdown', (data.channel_breakdown || []).length
          ? data.channel_breakdown.map(item => `${channelNames[item.channel] || item.channel}: ${fmtInt(item.count)}`).join(' · ')
          : 'No conversations in this period');
        setDelta('kpi-volume-delta', d.volume_delta, false);
        setDelta('kpi-sla-delta', d.sla_delta, false);
        setDelta('kpi-frt-delta', d.frt_delta, true);
        setDelta('kpi-mttr-delta', d.mttr_delta, true);
        setDelta('kpi-fcr-delta', d.fcr_delta, false);
        setDelta('kpi-csat-delta', d.csat_delta, false);

        // AI resolution block
        setText('analytics-total-tickets', fmtInt(data.total_tickets_period));
        setText('analytics-deflection-rate', fmtPct(data.ai_deflection_rate_pct));
        const aiN = data.ai_resolved_tickets_period || 0;
        setText('analytics-ai-resolved', data.resolved_tickets_period ? `(${aiN} of ${data.resolved_tickets_period} resolved)` : '');

        // Volume chart: real buckets only
        const volChart = window.volumeChartInstance || (typeof Chart !== 'undefined' ? Chart.getChart('volumeChart') : null);
        const created = data.hourly_volume || [], resolvedSeries = data.resolved_volume || [];
        if (volChart && volChart.data && Array.isArray(volChart.data.datasets)) {
          volChart.data.labels = data.volume_labels || [];
          if (volChart.data.datasets[0]) volChart.data.datasets[0].data = created;
          if (volChart.data.datasets[1]) volChart.data.datasets[1].data = resolvedSeries;
          volChart.update();
        }
        window.setChartEmpty('volumeChart', sumArr(created) === 0 && sumArr(resolvedSeries) === 0, 'No conversations in this period');

        // CSAT donut
        const counts = data.csat_distribution || [0, 0, 0, 0, 0];     // index 0..4 = 1..5 stars
        const csatMapped = [counts[4] || 0, counts[3] || 0, counts[2] || 0, (counts[0] || 0) + (counts[1] || 0)];
        const csatCh = window.csatChartInstance || (typeof Chart !== 'undefined' ? Chart.getChart('csatChart') : null);
        if (csatCh && csatCh.data && csatCh.data.datasets && csatCh.data.datasets[0]) {
          csatCh.data.datasets[0].data = csatMapped;
          csatCh.update();
        }
        window.setChartEmpty('csatChart', sumArr(csatMapped) === 0, 'No customer ratings in this period');

        // Sentiment meter
        const sb = data.sentiment_breakdown;
        const seg = (id, pct) => { const el = document.getElementById(id); if (el) el.style.width = `${pct || 0}%`; };
        if (sb) {
          setText('sentiment-positive-pct', `${sb.positive}% Positive`);
          seg('sentiment-seg-pos', sb.positive); seg('sentiment-seg-neu', sb.neutral); seg('sentiment-seg-neg', sb.negative);
        } else {
          setText('sentiment-positive-pct', 'No sentiment recorded yet');
          seg('sentiment-seg-pos', 0); seg('sentiment-seg-neu', 0); seg('sentiment-seg-neg', 0);
        }

        // Contact drivers: intent categories when the AI classified any, otherwise tags
        const tagCh = window.tagsChartInstance || (typeof Chart !== 'undefined' ? Chart.getChart('tagsChart') : null);
        const drivers = (data.category_metrics && data.category_metrics.length)
          ? data.category_metrics.map(c => ({ label: c.category, count: c.count }))
          : (data.tag_frequency || []).map(t => ({ label: t.tag, count: t.count }));
        if (tagCh && tagCh.data && tagCh.data.datasets && tagCh.data.datasets[0]) {
          tagCh.data.labels = drivers.map(x => x.label);
          tagCh.data.datasets[0].data = drivers.map(x => x.count);
          tagCh.update();
        }
        window.setChartEmpty('tagsChart', drivers.length === 0, 'No categories or tags recorded yet');

        // Resolved by AI vs human (conversations carry no channel, so there is no channel chart)
        const chChart = window.channelChartInstance || (typeof Chart !== 'undefined' ? Chart.getChart('channelChart') : null);
        const resolvedN = data.resolved_tickets_period || 0;
        if (chChart && chChart.data && chChart.data.datasets && chChart.data.datasets[0]) {
          chChart.data.labels = ['Resolved by AI', 'Resolved by humans'];
          chChart.data.datasets[0].data = [aiN, Math.max(0, resolvedN - aiN)];
          chChart.data.datasets[0].backgroundColor = [colors.aiColor, colors.accent];
          chChart.data.datasets[0].borderColor = colors.surface;
          chChart.update();
        }
        window.setChartEmpty('channelChart', resolvedN === 0, 'Nothing resolved in this period');

        // Team table + Agent-wise AI telemetry enrichment
        let aiAgentRows = [];
        try {
          const teleRes = await fetch(`${API_BASE}/analytics/ai-telemetry?hours=720`, { headers: getAuthHeaders(), credentials: 'include' });
          if (teleRes.ok) {
            const teleData = await teleRes.json();
            aiAgentRows = Array.isArray(teleData.agent_breakdown) ? teleData.agent_breakdown : [];
          }
        } catch (_) {}

        const lbBody = document.getElementById('analytics-leaderboard-body');
        if (lbBody) {
          const rows = data.agent_leaderboard || [];
          lbBody.innerHTML = rows.length ? '' : `<tr><td colspan="9" style="text-align: center; padding: 24px; color: var(--ink-muted);">Nothing resolved in this period.</td></tr>`;
          rows.forEach(ag => {
            const isAi = ag.role === 'AI assistant';
            const matchAi = aiAgentRows.find(r =>
              isAi ? String(r.agent_username || '').startsWith('ai:') : (r.agent_username === ag.handled_by || r.agent_display_name === ag.handled_by)
            );
            const tokCell = matchAi
              ? `${Number(matchAi.total_tokens || 0).toLocaleString()} ($${Number(matchAi.cost_usd || 0) < 0.01 ? Number(matchAi.cost_usd || 0).toFixed(4) : Number(matchAi.cost_usd || 0).toFixed(2)})`
              : NO_DATA;
            const latCell = matchAi && matchAi.avg_latency_ms
              ? (matchAi.avg_latency_ms >= 1000 ? `${(matchAi.avg_latency_ms / 1000).toFixed(2)}s` : `${Math.round(matchAi.avg_latency_ms)}ms`)
              : NO_DATA;
            const tr = document.createElement('tr');
            tr.innerHTML = `
              <td>
                <div style="display: flex; align-items: center; gap: 10px;">
                  ${isAi ? '<img src="images/wren-mark.svg" style="width: 28px; height: 28px; border-radius: 50%; object-fit: cover;" alt="">' : initialsAvatar(ag.handled_by, ag.handled_by, 28)}
                  <strong style="color: var(--ink);">${ink(ag.handled_by)}</strong>
                </div>
              </td>
              <td style="color: var(--ink-soft); font-size: 12.5px;">${ink(ag.role)}</td>
              <td style="text-align: center; font-weight: 600; color: var(--ink);">${fmtInt(ag.resolved_count)}</td>
              <td style="text-align: center; color: var(--ink-soft);">${formatDuration(ag.avg_res_time_seconds)}</td>
              <td style="text-align: center; font-weight: 600; color: var(--success-ink);">${fmtPct(ag.fcr_pct)}</td>
              <td style="text-align: center; font-weight: 700; color: var(--ink);">${ag.csat == null ? NO_DATA : '★ ' + Number(ag.csat).toFixed(2)}</td>
              <td style="text-align: center; color: var(--ink-muted);">${ag.ai_assisted_pct == null ? NO_DATA : fmtPct(ag.ai_assisted_pct)}</td>
              <td style="text-align: center; font-family: var(--font-mono); font-size: 12px; color: var(--ink);">${ink(tokCell)}</td>
              <td style="text-align: center; font-family: var(--font-mono); font-size: 12px; color: var(--ink-soft);">${ink(latCell)}</td>`;
            lbBody.appendChild(tr);
          });
        }
      }
    } catch (e) {
      console.error("Failed to load analytics", e);
    } finally {
      if (aView) aView.classList.remove('is-loading');
    }

    // Fetch system revenue & scorecards
    window.fetchSystemAnalytics();
    window.fetchScorecards();
  };

  window.fetchSystemAnalytics = async function() {
    try {
      const res = await fetch(`${API_BASE}/analytics/stats`, {
        headers: getAuthHeaders(),
        credentials: 'include'
      });
      if (!res.ok) return;
      const data = await res.json();
      const rev = document.getElementById('analytics-revenue');
      if (rev && data.revenue_generated != null) {
        rev.innerText = `$${data.revenue_generated.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
      }
      const upsells = document.getElementById('analytics-upsells');
      if (upsells && data.upsell_count != null) {
        upsells.innerText = data.upsell_count;
      }
    } catch (err) {
      console.error("Failed to fetch system analytics:", err);
    }
  };

  window.fetchScorecards = async function() {
    try {
      const res = await fetch(`${API_BASE}/agent/my-scorecards`, {
        headers: getAuthHeaders(),
        credentials: 'include'
      });
      if (res.ok) {
        const data = await res.json();
        const tbody = document.getElementById('qa-scorecards-list');
        if (!tbody) return;
        if (!data || data.length === 0) {
          tbody.innerHTML = `<tr><td colspan="7" style="text-align: center; padding: 24px; color: var(--ink-muted);">No scorecards yet. Resolve a conversation to generate one.</td></tr>`;
          return;
        }
        tbody.innerHTML = '';
        data.forEach(card => {
          const date = new Date(card.created_at).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
          const shortId = card.short_id || (card.conversation_id ? card.conversation_id.substring(0, 8) : 'TK');
          tbody.innerHTML += `
            <tr>
              <td style="font-size: 12.5px; color: var(--text-dim);">${date}</td>
              <td><code style="font-family: var(--font-mono, monospace); font-size: 12px; font-weight: 600; color: var(--accent);">#${shortId.toUpperCase()}</code></td>
              <td style="text-align: center;"><span class="metric-chip chip-info">${card.empathy_score}/10</span></td>
              <td style="text-align: center;"><span class="metric-chip chip-info">${card.accuracy_score}/10</span></td>
              <td style="text-align: center;"><span class="metric-chip chip-info">${card.resolution_score}/10</span></td>
              <td style="text-align: center;"><span style="display:inline-flex; align-items:center; gap:2px; font-weight:700; color: var(--warning);"><svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon></svg> ${card.csat_prediction}/5</span></td>
              <td style="font-size: 12.5px; color: var(--text-muted); line-height: 1.4;">${escapeHtml(card.feedback_notes || 'Accurate resolution with standard policy compliance.')}</td>
            </tr>
          `;
        });
      }
    } catch (err) {
      console.error("Failed to fetch scorecards:", err);
    }
  };

  if(btns['dashboard']) btns['dashboard'].addEventListener('click', () => { window.location.hash = 'dashboard'; switchView('dashboard'); });
  if(btns['conversations']) btns['conversations'].addEventListener('click', () => { window.location.hash = 'conversations'; switchView('conversations'); });
  if(btns['customers']) btns['customers'].addEventListener('click', () => { window.location.hash = 'customers'; switchView('customers'); });
  if(btns['analytics']) btns['analytics'].addEventListener('click', () => { window.location.hash = 'analytics'; switchView('analytics'); });
  if(btns['crm']) btns['crm'].addEventListener('click', () => { window.location.hash = 'crm'; switchView('crm'); });

  // Check hash on load
  if (window.location.hash) {
      const hash = window.location.hash.substring(1);
      if (['dashboard', 'conversations', 'customers', 'analytics', 'crm'].includes(hash)) {
          switchView(hash);
      } else {
          switchView('conversations');
      }
  } else {
      switchView('conversations');
  }
});


// --- Production Features & Charts Logic ---
document.addEventListener('DOMContentLoaded', () => {
    function isChartInstance(obj) {
        return obj && typeof obj.destroy === 'function' && obj.data && Array.isArray(obj.data.datasets);
    }

    function initCharts() {
        if (typeof Chart === 'undefined') return;
        const colors = getThemeColors();

        Chart.defaults.color = colors.inkMuted;
        Chart.defaults.font.family = "'Inter', -apple-system, sans-serif";

        const dotInbound = document.getElementById('legend-dot-inbound');
        if (dotInbound) dotInbound.style.background = colors.accent;

        const commonScales = {
          x: {
            grid: {
              color: colors.isDark ? 'rgba(255, 255, 255, 0.05)' : 'rgba(0, 0, 0, 0.04)',
              borderDash: [3, 3],
              drawBorder: false
            },
            ticks: { color: colors.inkMuted, font: { size: 11, family: "-apple-system, BlinkMacSystemFont, 'Inter', sans-serif" } }
          },
          y: {
            grid: {
              color: colors.isDark ? 'rgba(255, 255, 255, 0.05)' : 'rgba(0, 0, 0, 0.04)',
              borderDash: [3, 3],
              drawBorder: false
            },
            ticks: { color: colors.inkMuted, font: { size: 11, family: "-apple-system, BlinkMacSystemFont, 'Inter', sans-serif" } },
            beginAtZero: true
          }
        };

        const commonTooltip = {
          backgroundColor: colors.elevated,
          titleColor: colors.ink,
          bodyColor: colors.inkSoft,
          borderColor: colors.line,
          borderWidth: 1,
          padding: 12,
          cornerRadius: 8,
          boxPadding: 4,
          usePointStyle: true,
          titleFont: { size: 12, weight: '600', family: "-apple-system, BlinkMacSystemFont, 'Inter', sans-serif" },
          bodyFont: { size: 11.5, family: "-apple-system, BlinkMacSystemFont, 'Inter', sans-serif" }
        };

        // 1. Dashboard Main Chart (24H Inbound vs AI Deflection Area Chart)
        const ctxMain = document.getElementById('dashboardMainChart');
        if(ctxMain && !isChartInstance(window.dashboardMainChartInstance)) {
            const existing = Chart.getChart(ctxMain);
            if (existing) existing.destroy();
            let gInbound = colors.accent + '33';
            let gAi = colors.aiColor + '33';
            if (ctxMain.getContext) {
                const ctx = ctxMain.getContext('2d');
                const g1 = ctx.createLinearGradient(0, 0, 0, 220);
                g1.addColorStop(0, colors.accent + '55');
                g1.addColorStop(1, colors.accent + '02');
                gInbound = g1;

                const g2 = ctx.createLinearGradient(0, 0, 0, 220);
                g2.addColorStop(0, colors.aiColor + '73');
                g2.addColorStop(1, colors.aiColor + '05');
                gAi = g2;
            }
            window.dashboardMainChartInstance = new Chart(ctxMain, {
                type: 'line',
                data: {
                    labels: [],
                    datasets: [
                        {
                            label: 'New conversations',
                            data: [],
                            borderColor: colors.accent,
                            backgroundColor: gInbound,
                            borderWidth: 2,
                            tension: 0,
                            fill: true,
                            pointRadius: 0,
                            pointHoverRadius: 4
                        },
                        {
                            label: 'Resolved by AI',
                            data: [],
                            borderColor: colors.aiColor,
                            backgroundColor: gAi,
                            borderWidth: 2,
                            tension: 0,
                            fill: true,
                            pointRadius: 0,
                            pointHoverRadius: 4
                        },
                        {
                            label: 'Yesterday',
                            data: [],
                            borderColor: colors.inkMuted + '70',
                            borderWidth: 1.5,
                            borderDash: [3, 3],
                            tension: 0,
                            fill: false,
                            pointRadius: 0,
                            pointHoverRadius: 3
                        }
                    ]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: { display: false },
                        tooltip: commonTooltip
                    },
                    scales: {
                        x: {
                            display: true,
                            grid: { display: false },
                            ticks: {
                                color: colors.inkMuted,
                                font: { size: 9.5, family: "'JetBrains Mono', monospace" },
                                maxTicksLimit: 7
                            }
                        },
                        y: {
                            display: true,
                            grid: {
                                color: colors.line,
                                borderDash: [3, 3],
                                drawBorder: false
                            },
                            ticks: {
                                color: colors.inkMuted,
                                font: { size: 9.5, family: "'JetBrains Mono', monospace" },
                                maxTicksLimit: 4
                            }
                        }
                    }
                }
            });
        }

        // 2. Dashboard SLA Donut Chart
        const ctxSla = document.getElementById('dashboardSlaChart');
        if(ctxSla && !isChartInstance(window.dashboardSlaChartInstance)) {
            const existing = Chart.getChart(ctxSla);
            if (existing) existing.destroy();
            window.dashboardSlaChartInstance = new Chart(ctxSla, {
                type: 'doughnut',
                data: {
                    labels: ['On Track', 'Warning', 'Breached'],
                    datasets: [{
                        data: [0, 0, 0],
                        backgroundColor: [colors.successColor, colors.warningColor, colors.dangerColor],
                        borderColor: colors.surface,
                        borderWidth: 2,
                        hoverOffset: 4
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    cutout: '72%',
                    plugins: {
                        legend: {
                            display: true,
                            position: 'bottom',
                            labels: {
                                boxWidth: 8,
                                usePointStyle: true,
                                font: { size: 10, family: "'Inter', sans-serif" },
                                color: colors.inkMuted,
                                padding: 8
                            }
                        },
                        tooltip: commonTooltip
                    }
                }
            });
        }

        // 3. Dashboard Channel Donut Chart
        const ctxDashChannel = document.getElementById('dashboardChannelChart');
        if(ctxDashChannel && !isChartInstance(window.dashboardChannelChartInstance)) {
            const existing = Chart.getChart(ctxDashChannel);
            if (existing) existing.destroy();
            window.dashboardChannelChartInstance = new Chart(ctxDashChannel, {
                type: 'doughnut',
                data: {
                    labels: ['AI handling', 'Waiting for human', 'With an agent'],
                    datasets: [{
                        data: [0, 0, 0],
                        backgroundColor: [colors.accent, colors.infoColor, colors.successColor],
                        borderColor: colors.surface,
                        borderWidth: 2,
                        hoverOffset: 4
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    cutout: '72%',
                    plugins: {
                        legend: { display: false },
                        tooltip: commonTooltip
                    }
                }
            });
        }

        // Volume Chart (Analytics)
        const ctxVol = document.getElementById('volumeChart');
        if(ctxVol && !isChartInstance(window.volumeChartInstance)) {
            const existing = Chart.getChart(ctxVol);
            if (existing) existing.destroy();
            let gradientInbound = colors.accent + '25';
            let gradientResolved = colors.successColor + '20';
            if (ctxVol.getContext) {
                const ctx = ctxVol.getContext('2d');
                const g1 = ctx.createLinearGradient(0, 0, 0, 280);
                g1.addColorStop(0, colors.accent + '50');
                g1.addColorStop(1, colors.accent + '02');
                gradientInbound = g1;

                const g2 = ctx.createLinearGradient(0, 0, 0, 280);
                g2.addColorStop(0, colors.successColor + '40');
                g2.addColorStop(1, colors.successColor + '02');
                gradientResolved = g2;
            }
            window.volumeChartInstance = new Chart(ctxVol, {
                type: 'line',
                data: {
                    labels: [],
                    datasets: [
                        {
                            label: 'Inbound Tickets',
                            data: [],
                            borderColor: colors.accent,
                            backgroundColor: gradientInbound,
                            borderWidth: 2.5,
                            fill: true,
                            tension: 0.35,
                            pointBackgroundColor: colors.surface,
                            pointBorderColor: colors.accent,
                            pointBorderWidth: 2,
                            pointRadius: 3,
                            pointHoverRadius: 5
                        },
                        {
                            label: 'Resolved Tickets',
                            data: [],
                            borderColor: colors.successColor,
                            backgroundColor: gradientResolved,
                            borderWidth: 2.5,
                            fill: true,
                            tension: 0.35,
                            pointBackgroundColor: colors.surface,
                            pointBorderColor: colors.successColor,
                            pointBorderWidth: 2,
                            pointRadius: 3,
                            pointHoverRadius: 5
                        }
                    ]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: { display: false },
                        tooltip: commonTooltip
                    },
                    scales: commonScales
                }
            });
            window.volumeChart = window.volumeChartInstance;
        }

        // CSAT Chart (Analytics)
        const ctxCsat = document.getElementById('csatChart');
        if(ctxCsat && !isChartInstance(window.csatChartInstance)) {
            const existing = Chart.getChart(ctxCsat);
            if (existing) existing.destroy();
            window.csatChartInstance = new Chart(ctxCsat, {
                type: 'doughnut',
                data: {
                    labels: ['5 Stars', '4 Stars', '3 Stars', '1-2 Stars'],
                    datasets: [{
                        data: [0, 0, 0, 0],
                        backgroundColor: [colors.successColor, colors.infoColor, colors.warningColor, colors.dangerColor],
                        borderColor: colors.surface,
                        borderWidth: 2
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    cutout: '76%',
                    plugins: {
                        legend: {
                            position: 'right',
                            labels: {
                                color: colors.inkSoft,
                                font: { size: 11.5, family: "-apple-system, BlinkMacSystemFont, 'Inter', sans-serif" },
                                padding: 10,
                                usePointStyle: true,
                                pointStyle: 'circle'
                            }
                        },
                        tooltip: commonTooltip
                    }
                },
                plugins: [{
                    id: 'csatCenterScore',
                    beforeDraw: function(chart) {
                        const width = chart.width, height = chart.height, ctx = chart.ctx;
                        ctx.restore();
                        const csatEl = document.getElementById('analytics-rolling-csat') || document.getElementById('metric-csat');
                        const scoreText = csatEl ? csatEl.textContent.trim().split(' ')[0] : '4.85';
                        
                        // Render centered score in doughnut
                        ctx.font = '700 22px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Inter", sans-serif';
                        ctx.textBaseline = 'middle';
                        ctx.fillStyle = colors.ink;
                        const mainText = scoreText + ' ★';
                        const textX = Math.round((width * 0.36) - (ctx.measureText(mainText).width / 2));
                        const textY = Math.round(height / 2) - 8;
                        ctx.fillText(mainText, textX, textY);

                        ctx.font = '600 10px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Inter", sans-serif';
                        ctx.fillStyle = colors.inkMuted;
                        const subText = 'CSAT INDEX';
                        const subX = Math.round((width * 0.36) - (ctx.measureText(subText).width / 2));
                        ctx.fillText(subText, subX, textY + 18);
                        ctx.save();
                    }
                }]
            });
            window.csatChart = window.csatChartInstance;
        }

        // Tags & Categories Chart (Analytics)
        const ctxTags = document.getElementById('tagsChart');
        if(ctxTags && !isChartInstance(window.tagsChartInstance)) {
            const existing = Chart.getChart(ctxTags);
            if (existing) existing.destroy();
            window.tagsChartInstance = new Chart(ctxTags, {
                type: 'bar',
                data: {
                    labels: [],
                    datasets: [{
                        label: 'Conversations',
                        data: [],
                        backgroundColor: colors.accent,
                        borderRadius: 6
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    indexAxis: 'y',
                    plugins: {
                        legend: { display: false },
                        tooltip: commonTooltip
                    },
                    scales: {
                        x: {
                            grid: { color: colors.line, drawBorder: false },
                            ticks: { color: colors.inkMuted, font: { size: 11 } }
                        },
                        y: {
                            grid: { display: false },
                            ticks: { color: colors.inkSoft, font: { size: 11.5, weight: '500' } }
                        }
                    }
                }
            });
            window.tagsChart = window.tagsChartInstance;
        }

        // Channels Donut Chart (Analytics)
        const ctxChannel = document.getElementById('channelChart');
        if (ctxChannel && !isChartInstance(window.channelChartInstance)) {
            const existing = Chart.getChart(ctxChannel);
            if (existing) existing.destroy();
            window.channelChartInstance = new Chart(ctxChannel, {
                type: 'doughnut',
                data: {
                    labels: ['Resolved by AI', 'Resolved by humans'],
                    datasets: [{
                        data: [0, 0],
                        backgroundColor: [colors.accent, colors.infoColor, colors.successColor, colors.aiColor],
                        borderColor: colors.surface,
                        borderWidth: 2
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    cutout: '68%',
                    plugins: {
                        legend: {
                            position: 'right',
                            labels: {
                                color: colors.inkSoft,
                                font: { size: 11.5 },
                                padding: 10,
                                usePointStyle: true,
                                pointStyle: 'circle'
                            }
                        },
                        tooltip: commonTooltip
                    }
                }
            });
            window.channelChart = window.channelChartInstance;
        }
    }
    window.initCharts = initCharts;

    window.refreshCharts = function() {
        if (isChartInstance(window.dashboardMainChartInstance)) { window.dashboardMainChartInstance.destroy(); window.dashboardMainChartInstance = null; }
        if (isChartInstance(window.dashboardSlaChartInstance)) { window.dashboardSlaChartInstance.destroy(); window.dashboardSlaChartInstance = null; }
        if (isChartInstance(window.dashboardChannelChartInstance)) { window.dashboardChannelChartInstance.destroy(); window.dashboardChannelChartInstance = null; }
        if (isChartInstance(window.volumeChartInstance)) { window.volumeChartInstance.destroy(); window.volumeChartInstance = null; }
        if (isChartInstance(window.csatChartInstance)) { window.csatChartInstance.destroy(); window.csatChartInstance = null; }
        if (isChartInstance(window.tagsChartInstance)) { window.tagsChartInstance.destroy(); window.tagsChartInstance = null; }
        if (isChartInstance(window.channelChartInstance)) { window.channelChartInstance.destroy(); window.channelChartInstance = null; }
        initCharts();
    };

    // Wire up Segmented Range Control for Analytics
    const rangeSelector = document.getElementById('analytics-range-selector');
    if (rangeSelector) {
        rangeSelector.addEventListener('click', (e) => {
            const btn = e.target.closest('.segment-btn');
            if (!btn) return;
            rangeSelector.querySelectorAll('.segment-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            const rangeVal = btn.getAttribute('data-range') || '7d';
            const selectEl = document.getElementById('analytics-date-range');
            if (selectEl) {
                selectEl.value = rangeVal;
            }
            if (typeof window.loadAnalytics === 'function') {
                window.loadAnalytics(rangeVal);
            }
        });
    }
    document.getElementById('refresh-analytics-btn')?.addEventListener('click', () => {
        if (typeof window.loadAnalytics === 'function') window.loadAnalytics();
    });

    // 4. Customer Directory, Drawer & Analytics Export
    window.customersData = [];
    let currentCustomerSort = { column: 'total_tickets', dir: 'desc' };
    let currentCustomerPage = 1;
    const customersPerPage = 10;

    window.loadCustomers = async function() {
        const body = document.getElementById('customers-table-body');
        if (body && !window.customersData) {
            body.innerHTML = Array.from({ length: 8 }, () => '<tr><td colspan="9"><span class="skeleton sk-row"></span></td></tr>').join('');
        }
        try {
            const res = await fetch(`${API_BASE}/agent/customers`, {
                headers: getAuthHeaders(),
                credentials: 'include'
            });
            if (!res.ok && body) body.innerHTML = '<tr><td colspan="9" style="text-align:center; padding: 24px; color: var(--ink-muted);">Could not load customers.</td></tr>';
            if (res.ok) {
                window.customersData = await res.json();
                const totalBadge = document.getElementById('customer-total-badge');
                if (totalBadge) totalBadge.textContent = `${window.customersData.length} Profiles`;
                renderCustomers();
            }
        } catch (e) {
            console.error('Failed to load customers', e);
        }
    };

    function renderCustomers() {
        const tbody = document.getElementById('customers-table-body');
        if (!tbody) return;

        const searchInput = document.getElementById('customer-search-input');
        const query = searchInput ? searchInput.value.toLowerCase().trim() : '';
        const tierFilter = document.getElementById('customer-tier-filter')?.value || 'all';
        const healthFilter = document.getElementById('customer-health-filter')?.value || 'all';

        let filtered = window.customersData || [];

        // Search query
        if (query) {
            filtered = filtered.filter(c => 
                (c.name && c.name.toLowerCase().includes(query)) ||
                (c.email && c.email.toLowerCase().includes(query)) ||
                (c.tier && c.tier.toLowerCase().includes(query)) ||
                (c.location && (c.location.country.toLowerCase().includes(query) || c.location.city.toLowerCase().includes(query)))
            );
        }

        // Tier filter
        if (tierFilter !== 'all') {
            filtered = filtered.filter(c => c.tier && c.tier.toLowerCase() === tierFilter.toLowerCase());
        }

        // Health filter
        if (healthFilter !== 'all') {
            filtered = filtered.filter(c => c.health_label && c.health_label.toLowerCase() === healthFilter.toLowerCase());
        }

        // Sorting
        const sorted = [...filtered].sort((a, b) => {
            let valA = a[currentCustomerSort.column];
            let valB = b[currentCustomerSort.column];
            if (valA === null || valA === undefined) valA = '';
            if (valB === null || valB === undefined) valB = '';
            if (typeof valA === 'string' && valA.startsWith('$')) {
                valA = parseFloat(valA.replace(/[^0-9.-]+/g,"")) || 0;
                valB = parseFloat(valB.replace(/[^0-9.-]+/g,"")) || 0;
            }
            if (valA < valB) return currentCustomerSort.dir === 'asc' ? -1 : 1;
            if (valA > valB) return currentCustomerSort.dir === 'asc' ? 1 : -1;
            return 0;
        });

        // Pagination
        const totalCount = sorted.length;
        const totalPages = Math.max(1, Math.ceil(totalCount / customersPerPage));
        if (currentCustomerPage > totalPages) currentCustomerPage = totalPages;
        const startIdx = (currentCustomerPage - 1) * customersPerPage;
        const paginated = sorted.slice(startIdx, startIdx + customersPerPage);

        function formatAgo(isoStr) {
            if (!isoStr) return "—";
            const diff = (new Date() - new Date(isoStr)) / 1000;
            if (diff < 60) return "Just now";
            const mins = Math.floor(diff / 60);
            if (mins < 60) return `${mins}m ago`;
            const hrs = Math.floor(mins / 60);
            if (hrs < 24) return `${hrs}h ago`;
            const days = Math.floor(hrs / 24);
            return `${days}d ago`;
        }

        const all = window.customersData || [];
        const table = document.getElementById('customers-table');
        if (table) {
            table.classList.toggle('hide-col-tier', !all.some(c => c.tier));
            table.classList.toggle('hide-col-ltv', !all.some(c => c.lifetime_value || c.total_orders != null));
            table.classList.toggle('hide-col-region', !all.some(c => c.location));
        }
        tbody.innerHTML = paginated.map(c => {
            const avatarUrl = c.email ? customerAvatarUrl(c.email) : 'images/default-avatar.png?v=2';
            const resRatio = c.resolved_ratio != null ? Math.round(c.resolved_ratio * 100) : 0;
            const avgCsatVal = c.avg_csat != null ? c.avg_csat.toFixed(1) : '—';
            const resText = c.resolved_ratio != null ? resRatio + '%' : '—';
            const lastActive = formatAgo(c.last_active);
            const tier = c.tier || '';
            const tierClass = tier.toLowerCase().includes('enterprise') ? 'enterprise' : (tier.toLowerCase().includes('gold') ? 'gold' : (tier.toLowerCase().includes('silver') ? 'silver' : (tier.toLowerCase().includes('bronze') ? 'bronze' : 'starter')));
            
            let healthClass = c.health_score == null ? 'nodata' : 'healthy';
            if ((c.health_label || '').toLowerCase().includes('risk')) healthClass = 'risk';
            else if ((c.health_label || '').toLowerCase().includes('neutral')) healthClass = 'neutral';

                        const safeEmail = escapeHtml(c.email || '');

            return `
                <tr onclick="openCustomerDrawer('${safeEmail}')" style="cursor: pointer;">
                    <td>
                        <div class="customer-cell" style="display: flex; align-items: center; gap: 10px;">
                            ${initialsAvatar(c.name || c.email, c.email, 32)}
                            <div>
                                <div class="name" style="font-weight: 600; color: var(--text-main, var(--ink)); font-size: 13.5px;">${escapeHtml(c.name || safeEmail)}${c.demo ? ' <span class="badge" title="Sample data from demo mode (USE_MOCK_INTEGRATIONS)">Demo</span>' : ''}</div>
                                <div class="email" style="font-size: 11.5px; color: var(--text-dim); font-family: var(--font-mono, monospace);">${safeEmail}</div>
                            </div>
                        </div>
                    </td>
                    <td>${tier ? `<span class="badge-tier badge-tier-${tierClass}">${escapeHtml(tier)}</span>` : '<span style="color: var(--text-dim);">—</span>'}</td>
                    <td>
                        <span class="health-badge ${healthClass}">
                            <span class="status-dot"></span>
                            <span>${c.health_score != null ? `${c.health_score}% ${escapeHtml(c.health_label || '')}` : 'Not enough data'}</span>
                        </span>
                    </td>
                    <td>
                        <div style="font-weight: 700; color: var(--text-main, var(--ink)); font-variant-numeric: tabular-nums;">${escapeHtml(c.lifetime_value || '—')}</div>
                        <div style="font-size: 11px; color: var(--text-dim);">${c.total_orders != null ? c.total_orders + ' orders' : ''}</div>
                    </td>
                    <td>
                        <div style="display: flex; align-items: center; gap: 8px;">
                            <span style="font-weight: 600; color: var(--text-main, var(--ink)); min-width: 18px; font-variant-numeric: tabular-nums;">${c.total_tickets}</span>
                            <div style="width: 48px; height: 4px; border-radius: 999px; background: var(--bg-hover); overflow: hidden;">
                                <div style="height: 100%; width: ${resRatio}%; background: var(--success); border-radius: 999px;"></div>
                            </div>
                            <span style="font-size: 11px; color: var(--text-dim); font-variant-numeric: tabular-nums;">${resText}</span>
                        </div>
                    </td>
                    <td>
                        <span class="${c.avg_csat == null ? 'no-rating' : ''}" style="display: inline-flex; align-items: center; gap: 4px; font-weight: 700; color: var(--warning); font-size: 13px;">
                            <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"></polygon></svg>
                            ${avgCsatVal}
                        </span>
                    </td>
                    <td>
                        ${c.location ? `<span class="country-chip" title="${escapeHtml(c.location.country || '')}"><span class="flag-icon">${c.location.flag || ''}</span><span class="country-code" style="font-weight: 600;">${c.location.code || ''}</span><span style="color: var(--text-dim); font-size: 11px;">${escapeHtml(c.location.city || '')}</span></span>` : '<span style="color: var(--text-dim);">—</span>'}
                    </td>
                    <td style="font-size: 12px; color: var(--text-dim);">${lastActive}</td>
                    <td style="text-align: right;">
                        <button class="btn-table-action" onclick="event.stopPropagation(); openCustomerDrawer('${safeEmail}');">
                            <span>Profile</span>
                            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M5 12h14"></path><path d="m12 5 7 7-7 7"></path></svg>
                        </button>
                    </td>
                </tr>
            `;
        }).join('');

        // Update Pagination Footer
        const infoEl = document.getElementById('customer-pagination-info');
        if (infoEl) {
            const start = totalCount > 0 ? startIdx + 1 : 0;
            const end = Math.min(startIdx + customersPerPage, totalCount);
            infoEl.textContent = `Showing ${start}-${end} of ${totalCount} customer accounts`;
        }

        const prevBtn = document.getElementById('cust-prev-btn');
        if (prevBtn) {
            prevBtn.disabled = currentCustomerPage <= 1;
            prevBtn.onclick = () => { if (currentCustomerPage > 1) { currentCustomerPage--; renderCustomers(); } };
        }
        const nextBtn = document.getElementById('cust-next-btn');
        if (nextBtn) {
            nextBtn.disabled = currentCustomerPage >= totalPages;
            nextBtn.onclick = () => { if (currentCustomerPage < totalPages) { currentCustomerPage++; renderCustomers(); } };
        }

        const pageNumbersEl = document.getElementById('cust-page-numbers');
        if (pageNumbersEl) {
            pageNumbersEl.innerHTML = '';
            for (let p = 1; p <= totalPages; p++) {
                const pBtn = document.createElement('button');
                pBtn.className = `page-num-btn ${p === currentCustomerPage ? 'active' : ''}`;
                pBtn.textContent = p;
                pBtn.onclick = () => { currentCustomerPage = p; renderCustomers(); };
                pageNumbersEl.appendChild(pBtn);
            }
        }
    }

    // Slide-Over Customer Details Drawer Open / Close / Switch Tab
    window.openCustomerDrawer = function(email) {
        const cust = (window.customersData || []).find(c => c.email && c.email.toLowerCase() === email.toLowerCase());
        if (!cust) return;

        const drawer = document.getElementById('customer-drawer');
        const backdrop = document.getElementById('customer-drawer-backdrop');
        if (!drawer || !backdrop) return;

        // Header info
        const nameEl = document.getElementById('drawer-customer-name');
        if (nameEl) nameEl.textContent = (cust.name || cust.email) + (cust.demo ? '  (demo data)' : '');
        const emailEl = document.getElementById('drawer-customer-email');
        if (emailEl) emailEl.textContent = cust.email;
        const tierEl = document.getElementById('drawer-customer-tier');
        if (tierEl) {
            tierEl.style.display = cust.tier ? '' : 'none';
            tierEl.textContent = cust.tier || '';
            const tierClass = (cust.tier || 'gold').toLowerCase().includes('enterprise') ? 'enterprise' : 'gold';
            tierEl.className = `badge badge-tier badge-tier-${tierClass}`;
        }
        const avatarEl = document.getElementById('drawer-customer-avatar');
        if (avatarEl) { avatarEl.className = `drawer-avatar av av-${avatarTone(cust.email)}`; avatarEl.style.setProperty('--av', '56px'); avatarEl.textContent = avatarInitials(cust.name || cust.email); }

        // KPI cards
        const ltvEl = document.getElementById('drawer-kpi-ltv');
        if (ltvEl) ltvEl.textContent = cust.lifetime_value || '—';
        const ordersEl = document.getElementById('drawer-kpi-orders');
        if (ordersEl) ordersEl.textContent = cust.total_orders != null ? cust.total_orders : '—';
        const healthEl = document.getElementById('drawer-kpi-health');
        if (healthEl) healthEl.textContent = cust.health_score != null ? `${cust.health_score}%` : '—';
        const csatEl = document.getElementById('drawer-kpi-csat');
        if (csatEl) csatEl.textContent = cust.avg_csat != null ? `${cust.avg_csat.toFixed(1)} ★` : '—';

        // Profile Details
        const phoneEl = document.getElementById('drawer-info-phone');
        if (phoneEl) phoneEl.textContent = cust.phone || 'Not on file';
        const locEl = document.getElementById('drawer-info-location');
        if (locEl) locEl.textContent = cust.location ? `${cust.location.flag || ''} ${cust.location.city || cust.location.country || ''}`.trim() : 'Not on file';
        const sentEl = document.getElementById('drawer-info-sentiment');
        if (sentEl) sentEl.textContent = cust.sentiment || '—';
        const activeEl = document.getElementById('drawer-info-last-active');
        if (activeEl) activeEl.textContent = cust.last_active ? new Date(cust.last_active).toLocaleString() : '—';

        // Tags list
        const tagsEl = document.getElementById('drawer-info-tags');
        if (tagsEl) {
            tagsEl.innerHTML = '';
            (cust.tags || []).forEach(t => {
                const sp = document.createElement('span');
                sp.className = 'metric-chip chip-accent';
                sp.style.marginRight = '6px';
                sp.textContent = t;
                tagsEl.appendChild(sp);
            });
        }

        // AI relationship summary
        const aiEl = document.getElementById('drawer-ai-summary');
        if (aiEl) {
            const n = cust.total_tickets || 0;
            const bits = [`${n} support conversation${n === 1 ? '' : 's'}`];
            if (cust.resolved_ratio != null) bits.push(`${Math.round(cust.resolved_ratio * 100)}% resolved`);
            if (cust.avg_csat != null) bits.push(`average rating ${cust.avg_csat.toFixed(1)}★`);
            if (cust.health_label) bits.push(`account health: ${cust.health_label}`);
            aiEl.textContent = `${cust.name || 'Customer'}: ${bits.join(' · ')}.`;
        }

        // Tickets history tab
        const ticketsList = document.getElementById('drawer-tickets-list');
        if (ticketsList) {
            ticketsList.innerHTML = '';
            const convs = cust.recent_conversations || [];
            if (convs.length === 0) {
                ticketsList.innerHTML = '<div style="padding: 16px; color: var(--ink-muted); text-align: center;">No previous conversations found.</div>';
            } else {
                convs.forEach(c => {
                    const card = document.createElement('div');
                    card.className = 'drawer-record-card';
                    const ticketId = c.short_id ? `#${c.short_id.toUpperCase()}` : `#${c.session_id.substring(0,8).toUpperCase()}`;
                    const dateStr = c.created_at ? new Date(c.created_at).toLocaleDateString() : 'Recent';
                    card.innerHTML = `
                        <div>
                            <div style="font-weight: 600; color: var(--ink); font-size: 13px;">${ticketId}</div>
                            <div style="font-size: 11.5px; color: var(--ink-soft);">${dateStr} • Priority: ${c.priority || 'Normal'}</div>
                        </div>
                        <div>
                            <span class="metric-chip ${c.resolved ? 'chip-success' : 'chip-warning'}">${c.resolved ? 'Resolved' : 'Open'}</span>
                        </div>
                    `;
                    card.onclick = () => {
                        closeCustomerDrawer();
                        switchView('conversations');
                        openConversation(c.session_id, cust.email, c.short_id, false, c.created_at);
                    };
                    ticketsList.appendChild(card);
                });
            }
        }

        // Orders history tab
        const ordersList = document.getElementById('drawer-orders-list');
        if (ordersList) {
            ordersList.innerHTML = '';
            const orders = cust.orders || [];
            if (orders.length === 0) {
                ordersList.innerHTML = '<div style="padding: 20px; text-align: center; color: var(--ink-muted); font-size: 12.5px;">No orders on file for this customer.</div>';
            } else {
                orders.forEach(o => {
                    const card = document.createElement('div');
                    card.className = 'drawer-record-card';
                    const invUrl = o.invoice_url || (o.order_id ? `https://wrennon.com/invoice/${o.order_id}` : null);
                    card.innerHTML = `
                        <div>
                            <div style="font-weight: 600; color: var(--ink); font-size: 13px;">Order #${o.order_id}</div>
                            <div style="font-size: 11.5px; color: var(--ink-soft); display: flex; align-items: center; gap: 6px; margin-top: 2px;">
                                <span>${o.order_date || 'Recent'} • ${o.carrier || 'FedEx'}</span>
                                ${invUrl ? `• <a href="${escapeAttr(safeHttpUrl(invUrl))}" target="_blank" rel="noopener noreferrer" style="color: var(--accent); font-weight: 500; text-decoration: underline;">Invoice</a>` : ''}
                            </div>
                        </div>
                        <div style="text-align: right;">
                            <div style="font-weight: 700; color: var(--ink);">${o.total_amount || '$0.00'}</div>
                            <span class="metric-chip chip-success">${o.status || 'Delivered'}</span>
                        </div>
                    `;
                    ordersList.appendChild(card);
                });
            }
        }

        switchDrawerTab('profile');
        backdrop.classList.remove('hidden');
        drawer.classList.remove('hidden');
    };

    window.closeCustomerDrawer = function() {
        const drawer = document.getElementById('customer-drawer');
        const backdrop = document.getElementById('customer-drawer-backdrop');
        if (drawer) drawer.classList.add('hidden');
        if (backdrop) backdrop.classList.add('hidden');
    };

    window.switchDrawerTab = function(tabName) {
        document.querySelectorAll('.drawer-tab').forEach(b => {
            b.classList.toggle('active', b.dataset.tab === tabName);
        });
        document.querySelectorAll('.drawer-tab-content').forEach(p => {
            p.classList.add('hidden');
        });
        const target = document.getElementById(`drawer-tab-${tabName}`);
        if (target) target.classList.remove('hidden');
    };

    // Customer Filtering & Sorting event listeners
    const searchInput = document.getElementById('customer-search-input');
    if (searchInput) searchInput.addEventListener('input', () => { currentCustomerPage = 1; renderCustomers(); });
    
    const tierFilter = document.getElementById('customer-tier-filter');
    if (tierFilter) tierFilter.addEventListener('change', () => { currentCustomerPage = 1; renderCustomers(); });

    const healthFilter = document.getElementById('customer-health-filter');
    if (healthFilter) healthFilter.addEventListener('change', () => { currentCustomerPage = 1; renderCustomers(); });

    const sortFilter = document.getElementById('customer-sort-filter');
    if (sortFilter) sortFilter.addEventListener('change', (e) => {
        const val = e.target.value;
        if (val === 'tickets_desc') { currentCustomerSort = { column: 'total_tickets', dir: 'desc' }; }
        else if (val === 'ltv_desc') { currentCustomerSort = { column: 'lifetime_value', dir: 'desc' }; }
        else if (val === 'csat_desc') { currentCustomerSort = { column: 'avg_csat', dir: 'desc' }; }
        else if (val === 'active_desc') { currentCustomerSort = { column: 'last_active', dir: 'desc' }; }
        else if (val === 'name_asc') { currentCustomerSort = { column: 'name', dir: 'asc' }; }
        renderCustomers();
    });

    // Table Column Headers Sortable Click
    document.querySelectorAll('#customers-table th.sortable').forEach(th => {
        th.addEventListener('click', () => {
            const col = th.dataset.sort;
            if (currentCustomerSort.column === col) {
                currentCustomerSort.dir = currentCustomerSort.dir === 'asc' ? 'desc' : 'asc';
            } else {
                currentCustomerSort.column = col;
                currentCustomerSort.dir = 'desc';
            }
            renderCustomers();
        });
    });

    // CSV Export for Customers
    const exportBtn = document.getElementById('customer-export-btn');
    if (exportBtn) {
        exportBtn.addEventListener('click', () => {
            let filtered = window.customersData || [];
            let csv = 'Customer Name,Email,Phone,Plan Tier,Health Score,Retention,Lifetime Value,Total Orders,Total Tickets,FCR Ratio,CSAT,Country,Last Active\n';
            filtered.forEach(c => {
                const resRatio = c.resolved_ratio != null ? (c.resolved_ratio * 100).toFixed(0) + '%' : '';
                const avgCsat = c.avg_csat != null ? c.avg_csat.toFixed(1) : '';
                csv += `"${c.name || ''}","${c.email || ''}","${c.phone || ''}","${c.tier || ''}",${c.health_score ?? ''},"${c.health_label || ''}","${c.lifetime_value || ''}",${c.total_orders || 0},${c.total_tickets || 0},"${resRatio}","${avgCsat}","${c.location?.country || ''}","${c.last_active || ''}"\n`;
            });
            const blob = new Blob([csv], { type: 'text/csv' });
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `wrennon_customer_directory_${new Date().toISOString().slice(0,10)}.csv`;
            a.click();
            window.URL.revokeObjectURL(url);
        });
    }

    // Analytics Report Export
    window.exportAnalyticsReport = function() {
        const rangeSelect = document.getElementById('analytics-date-range');
        const rangeVal = rangeSelect ? rangeSelect.value : '7d';
        const csvCell = (value) => {
          let text = String(value ?? '').trim();
          if (/^[=+\-@]/.test(text)) text = `'${text}`;
          return `"${text.replace(/"/g, '""')}"`;
        };
        const read = (id) => {
          const value = document.getElementById(id)?.innerText?.trim() || '';
          return value === '—' || value === '–' ? '' : value;
        };
        const rows = [
          ['Metric', 'Value', 'Period', 'Role', 'Resolved', 'Avg MTTR', 'One-touch', 'CSAT', 'AI assist'],
          ['Total inbound volume', read('kpi-total-volume'), rangeVal],
          ['SLA compliance', read('kpi-sla-compliance'), rangeVal],
          ['First response time', read('analytics-first-response'), rangeVal],
          ['Mean resolution time', read('analytics-avg-resolution-time'), rangeVal],
          ['First contact resolution', read('analytics-one-touch'), rangeVal],
          ['Customer CSAT', read('analytics-rolling-csat'), rangeVal],
          ['CSAT responses', read('analytics-csat-count'), rangeVal],
          ['AI resolution rate', read('analytics-deflection-rate'), rangeVal],
          ['AI resolved conversations', read('analytics-ai-resolved'), rangeVal],
          ['Assisted revenue', read('analytics-revenue'), 'all time'],
          ['Successful product upsells', read('analytics-upsells'), 'all time'],
        ];
        document.querySelectorAll('#analytics-leaderboard-body tr').forEach((row) => {
          const cells = Array.from(row.cells || []).map((cell) => cell.innerText.trim());
          if (cells.length && cells[0] && !/Nothing resolved/i.test(cells[0])) {
            rows.push(['Agent performance', cells[0], rangeVal, ...cells.slice(1)]);
          }
        });
        const csv = rows.map((row) => [...row, ...Array(Math.max(0, 9 - row.length)).fill('')].map(csvCell).join(',')).join('\r\n');
        const blob = new Blob([csv], { type: 'text/csv' });
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `wrennon_analytics_report_${rangeVal}_${new Date().toISOString().slice(0,10)}.csv`;
        a.click();
        window.URL.revokeObjectURL(url);
        if (window.showToast) window.showToast('Analytics report downloaded', 'success');
    };

    renderCustomers();

    // Re-render and Theme Observer
    const themeObserver = new MutationObserver((mutations) => {
        mutations.forEach((mutation) => {
            if (mutation.attributeName === 'data-theme') {
                window.refreshCharts();
            }
        });
    });
    themeObserver.observe(document.documentElement, { attributes: true });

    if (typeof Chart !== 'undefined') {
        initCharts();
    } else {
        setTimeout(initCharts, 1000);
    }
});

document.addEventListener('DOMContentLoaded', () => {
  const convOverflowBtn = document.getElementById('conv-overflow-btn');
  const convOverflowMenu = document.getElementById('conv-overflow-menu');
  if (convOverflowBtn && convOverflowMenu) {
      convOverflowBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          convOverflowMenu.classList.toggle('hidden');
      });
      document.addEventListener('click', (e) => {
          if (!convOverflowMenu.contains(e.target) && e.target !== convOverflowBtn) {
              convOverflowMenu.classList.add('hidden');
          }
      });
  }

  const mergeBtn = document.getElementById('merge-ticket-btn');
  if (mergeBtn) {
      mergeBtn.addEventListener('click', () => {
          convOverflowMenu.classList.add('hidden');
          const modal = document.getElementById('merge-modal');
          modal.style.display = 'flex';
      });
  }

  const confirmMergeBtn = document.getElementById('confirm-merge-btn');
  if (confirmMergeBtn) {
      confirmMergeBtn.addEventListener('click', async () => {
          const targetId = document.getElementById('merge-target-input').value.trim();
          if (!targetId) {
              window.showToast("Please enter a target ticket ID", "error");
              return;
          }
          
          let resolvedTargetId = targetId;
          // If they entered a short_id, we should technically find the session_id
          // But our API currently takes target_session_id. 
          // Wait, the agent might enter a short ID since that's what they see. 
          // But since the API requires target_session_id, we might need a backend fix to resolve short_ids.
          // For now, let's just send what they typed.
          
          try {
              const res = await fetch(`${API_BASE}/agent/conversations/${activeSessionId}/merge`, {
                  method: "POST",
                  headers: getAuthHeaders({ "Content-Type": "application/json" }),
                  body: JSON.stringify({ target_session_id: resolvedTargetId })
              });
              if (!res.ok) {
                  const data = await res.json();
                  throw new Error(data.detail || 'Failed to merge');
              }
              window.showToast("Ticket merged successfully!");
              document.getElementById('merge-modal').style.display = 'none';
              window.loadConversation(activeSessionId); // reload to show banner
          } catch (err) {
              window.showToast(err.message, "error");
          }
      });
  }
});

// ==========================================
// DEVELOPER SETTINGS (API KEYS IN STUDIO)
// ==========================================

document.addEventListener("DOMContentLoaded", () => {
  const apiKeysList = document.getElementById("api-keys-list");
  if (!apiKeysList) return;

  const createApiKeyBtn = document.getElementById("create-api-key-btn");
  const newApiKeyName = document.getElementById("new-api-key-name");
  const newApiKeyExpiry = document.getElementById("new-api-key-expiry");
  const newApiKeyResult = document.getElementById("new-api-key-result");
  const newApiKeyValue = document.getElementById("new-api-key-value");
  const copyApiKeyBtn = document.getElementById("copy-api-key-btn");
  const copyApiKeyText = document.getElementById("copy-api-key-text");
  const dismissApiKeyBtn = document.getElementById("dismiss-api-key-btn");
  const showRevokedToggle = document.getElementById("api-keys-show-revoked");

  function getSelectedScopes() {
    return Array.from(document.querySelectorAll('input[name="api-key-scope"]:checked')).map(
      (cb) => cb.value
    );
  }

  function renderApiKeyDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
  }

  async function loadApiKeys() {
    window.updateApiKeysAccessUI?.();
    try {
      apiKeysList.innerHTML = '<div class="ag-empty-state">Loading API keys...</div>';

      const response = await fetch(`${API_BASE}/api-keys`, {
        headers: getAuthHeaders(),
        credentials: "include",
      });

      if (!response.ok) {
        if (response.status === 403) {
          localStorage.setItem("agent_can_manage_api_keys", "false");
          window.updateApiKeysAccessUI?.();
          apiKeysList.innerHTML =
            '<div class="ag-empty-state">You do not have permission to view or issue workspace API keys.</div>';
          return;
        }
        throw new Error("Failed to load API keys");
      }

      const keys = await response.json();
      const showRevoked = Boolean(showRevokedToggle?.checked);
      const visibleKeys = showRevoked ? keys : keys.filter((k) => k.is_active !== false);

      if (!visibleKeys.length) {
        const hasRevoked = keys.some((k) => k.is_active === false);
        apiKeysList.innerHTML = `<div class="ag-empty-state">${
          hasRevoked
            ? "No active API keys. Enable \"Show revoked\" above to inspect historical keys."
            : "No API keys generated yet. Create a scoped credential above to connect integrations."
        }</div>`;
        return;
      }

      apiKeysList.innerHTML = "";
      const now = Date.now();
      visibleKeys.forEach((key) => {
        const isActive = key.is_active !== false;
        const expiresAtMs = key.expires_at ? Date.parse(key.expires_at) : NaN;
        const isExpired = isActive && !Number.isNaN(expiresAtMs) && expiresAtMs < now;

        const row = document.createElement("div");
        row.className = "ag-key-row" + (!isActive ? " is-revoked" : "");

        let statusBadge = '<span class="ag-status-pill granted">Active</span>';
        if (!isActive) {
          statusBadge = '<span class="ag-status-pill denied">Revoked</span>';
        } else if (isExpired) {
          statusBadge = '<span class="ag-status-pill denied">Expired</span>';
        }

        const scopes = Array.isArray(key.scopes) && key.scopes.length ? key.scopes : ["legacy:all"];
        const scopesHtml = scopes
          .map((s) => `<span class="ag-key-scope-tag">${escapeHtml(s)}</span>`)
          .join("");

        const metaParts = [];
        const createdText = renderApiKeyDate(key.created_at);
        if (createdText) metaParts.push(`Created ${createdText}`);
        if (key.created_by_username) metaParts.push(`By @${escapeHtml(key.created_by_username)}`);
        metaParts.push(key.last_used_at ? `Last used ${renderApiKeyDate(key.last_used_at)}` : "Never used");
        metaParts.push(key.expires_at ? `Expires ${renderApiKeyDate(key.expires_at)}` : "No expiration");
        if (!isActive && key.revoked_by) metaParts.push(`Revoked by @${escapeHtml(key.revoked_by)}`);

        row.innerHTML = `
          <div class="ag-key-main">
            <div class="ag-key-title-line">
              <span class="ag-key-name">${escapeHtml(key.name)}</span>
              <code class="ag-key-prefix">${escapeHtml(key.prefix || "wk_live_")}…</code>
              ${statusBadge}
            </div>
            <div class="ag-key-meta">${metaParts.map((p) => `<span>${p}</span>`).join("")}</div>
            <div class="ag-key-scopes">${scopesHtml}</div>
          </div>
          ${
            isActive
              ? `<button type="button" class="ag-danger-btn revoke-key-btn" data-id="${escapeAttr(key.id)}">Revoke</button>`
              : ""
          }
        `;
        apiKeysList.appendChild(row);
      });

      apiKeysList.querySelectorAll(".revoke-key-btn").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (
            !confirm(
              "Revoke this API key? Requests authenticating with this token will immediately fail."
            )
          ) {
            return;
          }
          const id = btn.dataset.id;
          btn.disabled = true;
          btn.textContent = "Revoking...";
          try {
            const res = await fetch(`${API_BASE}/api-keys/${encodeURIComponent(id)}`, {
              method: "DELETE",
              headers: getAuthHeaders(),
              credentials: "include",
            });
            if (res.ok) {
              if (typeof flashSettingsFooterStatus === "function") {
                flashSettingsFooterStatus("API key revoked");
              }
              if (window.showToast) window.showToast("API key revoked.", "info");
              await loadApiKeys();
            } else {
              btn.disabled = false;
              btn.textContent = "Revoke";
              if (window.showToast) window.showToast("Failed to revoke API key.", "error");
            }
          } catch (err) {
            console.error("Error revoking API key:", err);
            btn.disabled = false;
            btn.textContent = "Revoke";
            if (window.showToast) window.showToast("Network error revoking API key.", "error");
          }
        });
      });
    } catch (err) {
      console.error("Error loading API keys:", err);
      apiKeysList.innerHTML = '<div class="ag-empty-state">Failed to load API keys.</div>';
    }
  }
  window.loadApiKeys = loadApiKeys;

  createApiKeyBtn?.addEventListener("click", async () => {
    const name = (newApiKeyName?.value || "").trim();
    if (!name) {
      if (window.showToast) window.showToast("Enter a name for the API key.", "warning");
      newApiKeyName?.focus();
      return;
    }

    const scopes = getSelectedScopes();
    if (!scopes.length) {
      if (window.showToast) window.showToast("Select at least one API scope.", "warning");
      return;
    }

    const rawExpiry = newApiKeyExpiry?.value || "90";
    const expires_in_days = rawExpiry === "never" ? null : parseInt(rawExpiry, 10);

    try {
      createApiKeyBtn.disabled = true;
      createApiKeyBtn.textContent = "Generating...";

      const response = await fetch(`${API_BASE}/api-keys`, {
        method: "POST",
        headers: getAuthHeaders({ "Content-Type": "application/json" }),
        credentials: "include",
        body: JSON.stringify({ name, scopes, expires_in_days }),
      });

      if (!response.ok) {
        const errData = await response.json().catch(() => ({}));
        if (response.status === 403) {
          localStorage.setItem("agent_can_manage_api_keys", "false");
          window.updateApiKeysAccessUI?.();
          if (window.showToast) window.showToast("You do not have permission to manage API keys.", "error");
        } else {
          if (window.showToast) {
            window.showToast(errData.detail || "Failed to generate API key.", "error");
          }
        }
        return;
      }

      const result = await response.json();
      if (newApiKeyValue) newApiKeyValue.textContent = result.raw_key;
      if (copyApiKeyText) copyApiKeyText.textContent = "Copy";
      if (newApiKeyResult) newApiKeyResult.classList.remove("hidden");
      if (newApiKeyName) newApiKeyName.value = "";

      if (typeof flashSettingsFooterStatus === "function") {
        flashSettingsFooterStatus("API key generated");
      }
      if (window.showToast) window.showToast("API key generated. Copy and store it safely.", "success");
      await loadApiKeys();
    } catch (err) {
      console.error("Error generating API key:", err);
      if (window.showToast) window.showToast("Network error generating API key.", "error");
    } finally {
      createApiKeyBtn.disabled = false;
      createApiKeyBtn.textContent = "Generate Key";
    }
  });

  copyApiKeyBtn?.addEventListener("click", async () => {
    const key = newApiKeyValue?.textContent || "";
    if (!key) return;
    try {
      await navigator.clipboard.writeText(key);
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = key;
      ta.setAttribute("readonly", "");
      ta.style.position = "absolute";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    if (copyApiKeyText) {
      copyApiKeyText.textContent = "Copied!";
      setTimeout(() => {
        if (copyApiKeyText) copyApiKeyText.textContent = "Copy";
      }, 2000);
    }
    if (window.showToast) window.showToast("API key copied to clipboard.", "success");
  });

  dismissApiKeyBtn?.addEventListener("click", () => {
    if (newApiKeyValue) newApiKeyValue.textContent = "";
    if (newApiKeyResult) newApiKeyResult.classList.add("hidden");
  });
});

window.addEventListener("hashchange", () => {
  if (window.location.hash && window.location.hash.startsWith("#settings") && typeof window.openSettingsModal === "function") {
    const requestedTab = window.location.hash === "#settings" ? "appearance" : window.location.hash.replace(/^#settings-/, "");
    window.openSettingsModal(requestedTab || "appearance");
  }
});
