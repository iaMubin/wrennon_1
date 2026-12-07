(() => {
  "use strict";

  const BACKEND_URL = (["3000", "5173", "8001", "8002", "8080"].includes(window.location.port) || window.location.protocol === "file:")
    ? `${window.location.protocol === "https:" ? "https:" : "http:"}//${window.location.hostname || "localhost"}:8000`
    : window.location.origin;

  function portalBasePath() {
    const m = window.location.pathname.match(/^\/portal\/([^/]+)/);
    return m ? `/api/portal/${encodeURIComponent(m[1])}/tickets` : "/api/portal/tickets";
  }

  let customerToken = "";
  let sessionToken = "";
  try {
    customerToken = localStorage.getItem("nb_token") || "";
    sessionToken = localStorage.getItem("wrennon_session_token") || "";
  } catch (_) {}

  let activeSessionId = null;

  function authHeaders(extra = {}) {
    const h = Object.assign({}, extra);
    if (customerToken) h["Authorization"] = `Bearer ${customerToken}`;
    if (sessionToken) h["X-Session-Token"] = sessionToken;
    return h;
  }

  function setStatus(msg) {
    const el = document.getElementById("portal-auth-status");
    if (el) el.textContent = msg;
  }

  async function loadTickets() {
    if (!customerToken && !sessionToken) return;
    const res = await fetch(
      `${BACKEND_URL}${portalBasePath()}`,
      { headers: authHeaders() }
    );
    if (!res.ok) {
      if (res.status === 401) {
        document.getElementById("portal-auth-card").style.display = "block";
        document.getElementById("portal-tickets-section").style.display = "none";
      }
      return;
    }
    const data = await res.json();
    document.getElementById("portal-auth-card").style.display = customerToken ? "none" : "block";
    document.getElementById("portal-tickets-section").style.display = "block";

    const box = document.getElementById("portal-tickets-list");
    box.innerHTML = "";
    const items = data.items || [];
    if (!items.length) {
      box.textContent = "No conversations found for your account yet.";
      return;
    }

    items.forEach((t) => {
      const row = document.createElement("div");
      row.style.cssText = "display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-bottom:1px solid #e2e8f0;gap:12px;";

      const info = document.createElement("div");
      const title = document.createElement("strong");
      title.textContent = `${t.subject || t.short_id} (${t.channel || "web"})`;
      const meta = document.createElement("div");
      meta.style.cssText = "font-size:12px;color:var(--text-muted);";
      meta.textContent = `#${t.short_id} · Status: ${t.status}${t.csat_rating ? ` · CSAT: ${t.csat_rating}/5` : ""}`;
      info.appendChild(title);
      info.appendChild(meta);

      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "topic-chip";
      openBtn.textContent = "View";
      openBtn.addEventListener("click", () => openTicketDetail(t.session_id));

      row.appendChild(info);
      row.appendChild(openBtn);
      box.appendChild(row);
    });
  }

  async function openTicketDetail(sid) {
    const res = await fetch(
      `${BACKEND_URL}${portalBasePath()}/${encodeURIComponent(sid)}`,
      { headers: authHeaders() }
    );
    if (!res.ok) return;
    const data = await res.json();
    activeSessionId = sid;

    document.getElementById("portal-detail-title").textContent = `${data.subject || sid} (${data.status})`;
    const msgBox = document.getElementById("portal-messages-list");
    msgBox.innerHTML = "";
    (data.messages || []).forEach((m) => {
      const div = document.createElement("div");
      div.style.cssText = "padding:8px 10px;margin-bottom:6px;border-radius:8px;background:rgba(148,163,184,0.12);";
      const who = document.createElement("strong");
      who.textContent = m.sender === "human" ? "You: " : `${String(m.sender || "SUPPORT").toUpperCase()}: `;
      const txt = document.createElement("span");
      txt.textContent = m.content;
      div.appendChild(who);
      div.appendChild(txt);
      msgBox.appendChild(div);
    });
    document.getElementById("portal-detail-section").style.display = "block";
  }

  document.getElementById("portal-login-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const email = document.getElementById("portal-email").value.trim();
    const password = document.getElementById("portal-password").value;
    setStatus("Signing in...");
    const res = await fetch(`${BACKEND_URL}/api/store/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.token) {
      setStatus(data.detail || "Invalid credentials.");
      return;
    }
    customerToken = data.token;
    try { localStorage.setItem("nb_token", customerToken); } catch (_) {}
    setStatus("");
    loadTickets();
  });

  document.getElementById("portal-reply-form")?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!activeSessionId) return;
    const input = document.getElementById("portal-reply-input");
    const content = input.value.trim();
    if (!content) return;
    const res = await fetch(
      `${BACKEND_URL}${portalBasePath()}/${encodeURIComponent(activeSessionId)}/reply`,
      {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ content }),
      }
    );
    if (res.ok) {
      input.value = "";
      openTicketDetail(activeSessionId);
    }
  });

  document.querySelectorAll(".portal-csat-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!activeSessionId) return;
      const rating = Number(btn.dataset.rating || 5);
      const res = await fetch(
        `${BACKEND_URL}${portalBasePath()}/${encodeURIComponent(activeSessionId)}/csat`,
        {
          method: "POST",
          headers: authHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({ rating }),
        }
      );
      if (res.ok) openTicketDetail(activeSessionId);
    });
  });

  document.getElementById("portal-refresh-btn")?.addEventListener("click", loadTickets);
  document.getElementById("portal-close-detail-btn")?.addEventListener("click", () => {
    document.getElementById("portal-detail-section").style.display = "none";
    activeSessionId = null;
  });

  document.addEventListener("DOMContentLoaded", loadTickets);
})();
