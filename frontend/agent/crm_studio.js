/* Wrennon Single-Shop E-Commerce CRM, Knowledge Base, Omnichannel & Automation Studio */
(function () {
  "use strict";

  const STAGE_LABELS = {
    lead: "Lead",
    qualified: "Qualified",
    proposal: "Proposal",
    won: "Won",
    lost: "Lost",
  };

  const CHANNEL_LABELS = {
    web: "Web Chat",
    web_chat: "Web Chat",
    email: "Email",
    whatsapp: "WhatsApp",
    instagram: "Instagram",
    facebook: "Messenger",
    sms: "SMS",
    voice: "Voice",
  };

  const state = {
    activeTab: "pipeline",
    contacts: [],
    companies: [],
    customFields: [],
    mentions: [],
    deals: [],
    pipelineValue: 0,
    wonValue: 0,
    tasks: [],
    channels: [],
    calls: [],
    teams: [],
    rules: [],
    aiTools: [],
    articles: [],
    kbDocs: [],
    opsSnapshot: null,
    evalReport: null,
    endpoints: [],
    deliveries: [],
    selectedTimeline: null,
    lastWebhookSecret: null,
    kbPollTimer: null,
  };

  function apiRoot() {
    if (typeof API_BASE === "string" && API_BASE) return API_BASE;
    return "/api";
  }

  function authHdrs(extra = {}) {
    if (typeof getAuthHeaders === "function") return getAuthHeaders(extra);
    return Object.assign({ "X-Wrennon-Client": "agent-dashboard" }, extra);
  }

  function esc(val) {
    if (typeof escapeHtml === "function") return escapeHtml(String(val ?? ""));
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg, type = "info") {
    if (typeof window.showToast === "function") {
      window.showToast(msg, type);
    }
  }

  function fmtMoney(num, currency = "USD") {
    const n = Number(num || 0);
    return `${esc(currency)} $${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    } catch {
      return esc(iso);
    }
  }

  async function apiFetch(path, options = {}) {
    const opts = Object.assign({ credentials: "include" }, options);
    const isForm = opts.body instanceof FormData;
    const extraHeaders = (opts.body && !isForm) ? { "Content-Type": "application/json" } : {};
    opts.headers = authHdrs(Object.assign(extraHeaders, opts.headers || {}));
    const res = await fetch(`${apiRoot()}${path}`, opts);
    let data = null;
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      data = await res.json().catch(() => null);
    }
    if (!res.ok) {
      const err = new Error((data && data.detail) || `Request failed (${res.status})`);
      err.status = res.status;
      throw err;
    }
    return data || {};
  }

  function setStatusText(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = String(val);
  }

  function updateKpis() {
    setStatusText("crm-kpi-pipeline", `$${Number(state.pipelineValue || 0).toLocaleString(undefined, { maximumFractionDigits: 0 })}`);
    setStatusText("crm-kpi-won", `$${Number(state.wonValue || 0).toLocaleString(undefined, { maximumFractionDigits: 0 })}`);
    setStatusText("crm-kpi-contacts", String(state.contacts.length));
    const activeRules = state.rules.filter((r) => r.is_active).length;
    setStatusText("crm-kpi-rules", String(activeRules));
    const activeChannels = state.channels.filter((c) => c.is_active).length;
    setStatusText("crm-kpi-channels", String(activeChannels));
  }

  async function loadAllData() {
    const results = await Promise.allSettled([
      apiFetch("/crm/deals"),
      apiFetch("/crm/contacts?limit=100"),
      apiFetch("/crm/tasks"),
      apiFetch("/channels/accounts"),
      apiFetch("/teams"),
      apiFetch("/workflows/rules"),
      apiFetch("/webhooks/endpoints"),
      apiFetch("/webhooks/deliveries?limit=30"),
      apiFetch("/crm/companies"),
      apiFetch("/crm/calls?limit=30"),
      apiFetch("/workflows/ai-tools"),
      apiFetch("/admin/help-articles"),
      apiFetch("/admin/kb"),
      apiFetch("/crm/custom-fields"),
      apiFetch("/crm/mentions"),
      apiFetch("/admin/ops/monitoring"),
    ]);

    if (results[0].status === "fulfilled") {
      state.deals = results[0].value.items || [];
      state.pipelineValue = results[0].value.pipeline_value || 0;
      state.wonValue = results[0].value.won_value || 0;
    }
    if (results[1].status === "fulfilled") state.contacts = results[1].value.items || [];
    if (results[2].status === "fulfilled") state.tasks = results[2].value.items || [];
    if (results[3].status === "fulfilled") state.channels = results[3].value.items || [];
    if (results[4].status === "fulfilled") state.teams = results[4].value.items || [];
    if (results[5].status === "fulfilled") state.rules = results[5].value.items || [];
    if (results[6].status === "fulfilled") state.endpoints = results[6].value.items || [];
    else if (results[6].reason && results[6].reason.status === 403) state.endpoints = null;
    if (results[7].status === "fulfilled") state.deliveries = results[7].value.items || [];
    else if (results[7].reason && results[7].reason.status === 403) state.deliveries = null;
    if (results[8].status === "fulfilled") state.companies = results[8].value.items || [];
    if (results[9].status === "fulfilled") state.calls = results[9].value.items || [];
    if (results[10].status === "fulfilled") state.aiTools = results[10].value.items || [];
    if (results[11].status === "fulfilled") state.articles = results[11].value.items || [];
    else if (results[11].reason && results[11].reason.status === 403) state.articles = null;
    if (results[12].status === "fulfilled") state.kbDocs = Array.isArray(results[12].value) ? results[12].value : [];
    else if (results[12].reason && results[12].reason.status === 403) state.kbDocs = null;
    if (results[13].status === "fulfilled") state.customFields = results[13].value.items || [];
    if (results[14].status === "fulfilled") state.mentions = results[14].value.items || [];
    if (results[15].status === "fulfilled") state.opsSnapshot = results[15].value || null;
    else if (results[15].reason && results[15].reason.status === 403) state.opsSnapshot = false;

    updateKpis();
    renderActiveTab();
    scheduleKbPollIfPending();
  }

  function scheduleKbPollIfPending() {
    if (state.kbPollTimer) {
      clearTimeout(state.kbPollTimer);
      state.kbPollTimer = null;
    }
    const docs = Array.isArray(state.kbDocs) ? state.kbDocs : [];
    if (docs.some((d) => d.status === "queued" || d.status === "processing")) {
      state.kbPollTimer = setTimeout(async () => {
        try {
          const updated = await apiFetch("/admin/kb");
          state.kbDocs = Array.isArray(updated) ? updated : [];
          if (state.activeTab === "platform") renderPlatformTab();
          scheduleKbPollIfPending();
        } catch (_) {}
      }, 2500);
    }
  }

  function renderActiveTab() {
    const tab = state.activeTab;
    document.querySelectorAll("#crm-tab-selector .segment-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.crmTab === tab);
    });
    document.querySelectorAll(".crm-tab-pane").forEach((pane) => {
      pane.classList.toggle("hidden", pane.dataset.crmPane !== tab);
    });

    if (tab === "pipeline") renderPipeline();
    else if (tab === "contacts") renderContactsAndTasks();
    else if (tab === "channels") renderChannels();
    else if (tab === "automation") renderAutomation();
    else if (tab === "webhooks") renderWebhooks();
    else if (tab === "platform") renderPlatformTab();
  }

  function renderPipeline() {
    const board = document.getElementById("crm-deals-board");
    const contactSelect = document.getElementById("crm-deal-contact-id");
    if (contactSelect) {
      const currentVal = contactSelect.value;
      const opts = ['<option value="">No linked contact</option>'].concat(
        state.contacts.map((c) => {
          const label = c.full_name || c.email || c.phone || c.id;
          return `<option value="${esc(c.id)}">${esc(label)}${c.email ? ` (${esc(c.email)})` : ""}</option>`;
        })
      );
      contactSelect.innerHTML = opts.join("");
      contactSelect.value = currentVal;
    }
    if (!board) return;

    const stages = Object.keys(STAGE_LABELS);
    board.innerHTML = stages
      .map((stage) => {
        const items = state.deals.filter((d) => d.stage === stage);
        const colTotal = items.reduce((acc, d) => acc + Number(d.amount || 0), 0);
        const cardsHtml = items.length
          ? items
              .map((d) => {
                const stageOptions = stages
                  .map((s) => `<option value="${esc(s)}"${s === d.stage ? " selected" : ""}>${esc(STAGE_LABELS[s])}</option>`)
                  .join("");
                const attrChip = d.attribution_source
                  ? `<span class="crm-pill crm-pill--accent">${esc(d.attribution_source.replace("_", " "))}</span>`
                  : "";
                const orderChip = d.attributed_order_id
                  ? `<span class="crm-pill">Order #${esc(d.attributed_order_id)}</span>`
                  : "";
                return `
                  <div class="crm-deal-card">
                    <div class="crm-deal-title">${esc(d.title)}</div>
                    <div class="crm-deal-amount">${fmtMoney(d.amount, d.currency || "USD")}</div>
                    <div class="crm-chip-row">${attrChip}${orderChip}</div>
                    <div class="crm-deal-footer">
                      <span class="crm-muted">${esc(d.assigned_agent || "Unassigned")}</span>
                      <select class="crm-mini-select" data-crm-action="move-deal" data-id="${esc(d.id)}" aria-label="Deal stage">
                        ${stageOptions}
                      </select>
                    </div>
                  </div>
                `;
              })
              .join("")
          : '<div class="crm-empty-col">No deals</div>';

        return `
          <div class="crm-kanban-col">
            <div class="crm-kanban-head">
              <span>${esc(STAGE_LABELS[stage])} (${items.length})</span>
              <span class="crm-kanban-sum">$${colTotal.toLocaleString(undefined, { maximumFractionDigits: 0 })}</span>
            </div>
            <div class="crm-kanban-list">${cardsHtml}</div>
          </div>
        `;
      })
      .join("");
  }

  function renderContactsAndTasks() {
    const tbody = document.getElementById("crm-contacts-tbody");
    if (tbody) {
      tbody.innerHTML = state.contacts.length
        ? state.contacts
            .map((c) => {
              const idents = (c.identities || [])
                .map((i) => `<span class="crm-pill crm-pill--chan">${esc(CHANNEL_LABELS[i.channel] || i.channel)}: ${esc(i.external_id)}</span>`)
                .join(" ");
              const tags = (c.tags || [])
                .map((t) => `<span class="crm-pill">${esc(t)}</span>`)
                .join(" ");
              return `
                <tr>
                  <td>
                    <div class="crm-strong">${esc(c.full_name || "Unnamed Contact")}</div>
                    <div class="crm-muted">${esc(c.email || c.phone || c.id)}</div>
                  </td>
                  <td><div class="crm-chip-row">${idents || '<span class="crm-muted">—</span>'}</div></td>
                  <td><div class="crm-chip-row">${tags || '<span class="crm-muted">—</span>'}</div></td>
                  <td style="text-align:right; font-weight:600;">$${Number(c.lifetime_value || 0).toFixed(2)}</td>
                  <td style="text-align:center;">${Number(c.orders_count || 0)}</td>
                  <td style="text-align:right;">
                    <button type="button" class="crm-btn-sm" data-crm-action="view-timeline" data-id="${esc(c.id)}">Timeline</button>
                  </td>
                </tr>
              `;
            })
            .join("")
        : '<tr><td colspan="6" class="crm-empty-row">No unified CRM contacts yet. Create one above or ingest an omnichannel message.</td></tr>';
    }

    const tlBox = document.getElementById("crm-timeline-box");
    if (tlBox) {
      if (!state.selectedTimeline) {
        tlBox.innerHTML = '<div class="crm-muted">Select "Timeline" on any contact to inspect unified cross-channel events, deals &amp; tasks.</div>';
      } else {
        const c = state.selectedTimeline.contact || {};
        const events = state.selectedTimeline.timeline || [];
        tlBox.innerHTML = `
          <div class="crm-tl-header">
            <div>
              <strong>${esc(c.full_name || c.email || c.phone || c.id)}</strong>
              <span class="crm-muted"> · LTV $${Number(c.lifetime_value || 0).toFixed(2)} · ${Number(c.orders_count || 0)} orders</span>
            </div>
            <button type="button" class="crm-btn-sm" data-crm-action="close-timeline">Clear</button>
          </div>
          <div class="crm-tl-events">
            ${
              events.length
                ? events
                    .slice(0, 20)
                    .map(
                      (e) => `
                  <div class="crm-tl-item">
                    <span class="crm-pill crm-pill--accent">${esc(e.kind)}</span>
                    ${e.channel ? `<span class="crm-pill crm-pill--chan">${esc(CHANNEL_LABELS[e.channel] || e.channel)}</span>` : ""}
                    <span class="crm-strong">${esc(e.title || e.preview || e.sender || "")}</span>
                    ${e.amount !== undefined ? `<span class="crm-muted">$${Number(e.amount).toFixed(2)} (${esc(e.stage || "")})</span>` : ""}
                    <span class="crm-muted crm-tl-time">${fmtTime(e.timestamp)}</span>
                  </div>`
                    )
                    .join("")
                : '<div class="crm-muted">No recorded events for this contact yet.</div>'
            }
          </div>
        `;
      }
    }

    const tasksList = document.getElementById("crm-tasks-list");
    if (tasksList) {
      tasksList.innerHTML = state.tasks.length
        ? state.tasks
            .map((t) => {
              const isDone = t.status === "done";
              return `
                <div class="crm-task-row ${isDone ? "crm-task-row--done" : ""}">
                  <button type="button" class="crm-btn-sm" data-crm-action="toggle-task" data-id="${esc(t.id)}" data-status="${esc(t.status)}">
                    ${isDone ? "Reopen" : "Complete"}
                  </button>
                  <div class="crm-task-body">
                    <div class="crm-strong">${esc(t.title)}</div>
                    <div class="crm-muted">${esc(t.priority)} · ${esc(t.status)}${t.assigned_agent ? ` · @${esc(t.assigned_agent)}` : ""}</div>
                  </div>
                </div>
              `;
            })
            .join("")
        : '<div class="crm-muted">No CRM follow-up tasks yet.</div>';
    }

    const compSel = document.getElementById("crm-contact-company-id");
    if (compSel) {
      const cur = compSel.value;
      compSel.innerHTML = '<option value="">No Company</option>' + state.companies.map(c => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("");
      compSel.value = cur;
    }

    const compBox = document.getElementById("crm-companies-list");
    if (compBox) {
      compBox.innerHTML = state.companies.length
        ? state.companies.map(co => `
            <div class="crm-list-card">
              <div class="crm-list-head">
                <strong>${esc(co.name)}</strong>
                <span class="crm-pill crm-pill--accent">${esc(co.tier)} · $${Number(co.arr || 0).toLocaleString()} ARR</span>
              </div>
              <div class="crm-muted">${esc(co.domain || "No domain")}</div>
            </div>`).join("")
        : '<div class="crm-muted">No B2B companies added yet.</div>';
    }

    const cfBox = document.getElementById("crm-custom-fields-list");
    if (cfBox) {
      cfBox.innerHTML = state.customFields.length
        ? state.customFields.map(f => `<span class="crm-pill">${esc(f.label)} (<code>${esc(f.field_key)}</code> · ${esc(f.entity_type)})</span>`).join(" ")
        : '<span class="crm-muted">No custom field schemas defined yet.</span>';
    }

    const mBox = document.getElementById("crm-mentions-list");
    if (mBox) {
      mBox.innerHTML = state.mentions.length
        ? state.mentions.slice(0, 10).map(m => `
            <div class="crm-tl-item">
              <span class="crm-pill ${m.is_read ? "" : "crm-pill--accent"}">${m.is_read ? "Read" : "Unread"}</span>
              <span class="crm-strong">From @${esc(m.author_username)}</span>
              <span class="crm-muted">${esc(m.snippet || "")}</span>
              ${!m.is_read ? `<button type="button" class="crm-btn-sm" data-crm-action="mark-mention-read" data-id="${esc(m.id)}">Mark Read</button>` : ""}
            </div>`).join("")
        : '<div class="crm-muted">No @mentions yet. Mention an agent inside any internal note (@username).</div>';
    }
  }

  function renderChannels() {
    const teamSelect = document.getElementById("crm-channel-team-id");
    if (teamSelect) {
      const cur = teamSelect.value;
      teamSelect.innerHTML =
        '<option value="">No default team</option>' +
        state.teams.map((t) => `<option value="${esc(t.id)}">${esc(t.name)} (${esc(t.routing_strategy)})</option>`).join("");
      teamSelect.value = cur;
    }

    const tbody = document.getElementById("crm-channels-tbody");
    if (tbody) {
      tbody.innerHTML = state.channels.length
        ? state.channels
            .map(
              (ch) => `
            <tr>
              <td><span class="crm-pill crm-pill--chan">${esc(CHANNEL_LABELS[ch.channel] || ch.channel)}</span></td>
              <td class="crm-strong">${esc(ch.name)}</td>
              <td><code>${esc(ch.address_or_id)}</code></td>
              <td><code>${esc(ch.ingest_path)}</code></td>
              <td>
                ${ch.has_webhook_secret ? '<span class="crm-pill crm-pill--ok">HMAC Signed</span>' : '<span class="crm-pill">Open</span>'}
                ${ch.config?.provider ? `<span class="crm-pill crm-pill--chan">${esc(String(ch.config.provider).toUpperCase())}</span>` : ""}
                ${ch.config?.imap_host ? '<span class="crm-pill crm-pill--ok">IMAP Sync</span>' : ""}
              </td>
              <td style="text-align:right;">
                ${ch.channel === "email" && ch.config?.imap_host ? `<button type="button" class="crm-btn-sm" data-crm-action="sync-imap" data-id="${esc(ch.id)}">Sync Inbox</button>` : ""}
                <button type="button" class="crm-btn-sm crm-btn-danger" data-crm-action="delete-channel" data-id="${esc(ch.id)}">Remove</button>
              </td>
            </tr>
          `
            )
            .join("")
        : '<tr><td colspan="6" class="crm-empty-row">No omnichannel accounts connected yet (Email, WhatsApp, Instagram, Messenger, SMS).</td></tr>';
    }

    const callsBody = document.getElementById("crm-calls-tbody");
    if (callsBody) {
      callsBody.innerHTML = state.calls.length
        ? state.calls.map(c => `
            <tr>
              <td><span class="crm-pill crm-pill--chan">${esc(c.direction)}</span></td>
              <td><code>${esc(c.from_number)}</code></td>
              <td>${esc(c.status)}</td>
              <td>${Number(c.duration_seconds || 0)}s</td>
              <td>${esc(c.summary_text || c.transcript_text || "—")}</td>
            </tr>`).join("")
        : '<tr><td colspan="5" class="crm-empty-row">No voice calls logged yet.</td></tr>';
    }
  }

  function renderAutomation() {
    const teamSel = document.getElementById("crm-member-team-id");
    if (teamSel) {
      const cur = teamSel.value;
      teamSel.innerHTML = state.teams.length
        ? state.teams.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("")
        : '<option value="">Create a team first</option>';
      if (cur) teamSel.value = cur;
    }

    const teamsBox = document.getElementById("crm-teams-list");
    if (teamsBox) {
      teamsBox.innerHTML = state.teams.length
        ? state.teams
            .map((t) => {
              const membersHtml = (t.members || []).length
                ? t.members
                    .map(
                      (m) => `
                  <span class="crm-pill">
                    @${esc(m.agent_username)}
                    <button type="button" class="crm-pill-x" data-crm-action="remove-team-member" data-team-id="${esc(t.id)}" data-username="${esc(m.agent_username)}" title="Remove member">&times;</button>
                  </span>
                `
                    )
                    .join(" ")
                : '<span class="crm-muted">No members yet</span>';
              return `
                <div class="crm-list-card">
                  <div class="crm-list-head">
                    <strong>${esc(t.name)}</strong>
                    <span class="crm-pill crm-pill--accent">${esc(t.routing_strategy)} · max ${Number(t.max_concurrent_per_agent || 10)}</span>
                  </div>
                  <div class="crm-chip-row">${membersHtml}</div>
                </div>
              `;
            })
            .join("")
        : '<div class="crm-muted">No routing teams configured yet.</div>';
    }

    const rulesBox = document.getElementById("crm-rules-list");
    if (rulesBox) {
      rulesBox.innerHTML = state.rules.length
        ? state.rules
            .map((r) => {
              const condSummary = (r.conditions || []).map((c) => `${c.field} ${c.op} ${JSON.stringify(c.value)}`).join(" AND ") || "Always match";
              const actSummary = (r.actions || []).map((a) => {
                const detail = a.priority || a.agent_username || a.team_id || (Array.isArray(a.tags) ? a.tags.join(",") : null) || a.title || a.content || a.event_type || a.value || "";
                return `${a.type}: ${detail}`;
              }).join(", ");
              return `
                <div class="crm-list-card">
                  <div class="crm-list-head">
                    <div>
                      <strong>${esc(r.name)}</strong>
                      <span class="crm-pill crm-pill--chan">${esc(r.trigger_event)}</span>
                      <span class="crm-pill ${r.is_active ? "crm-pill--ok" : ""}">${r.is_active ? "Active" : "Paused"}</span>
                    </div>
                    <div class="crm-chip-row">
                      <button type="button" class="crm-btn-sm" data-crm-action="toggle-rule" data-id="${esc(r.id)}" data-active="${r.is_active ? "1" : "0"}">
                        ${r.is_active ? "Pause" : "Enable"}
                      </button>
                      <button type="button" class="crm-btn-sm crm-btn-danger" data-crm-action="delete-rule" data-id="${esc(r.id)}">Delete</button>
                    </div>
                  </div>
                  <div class="crm-muted">IF ${esc(condSummary)} &rarr; THEN ${esc(actSummary)} (runs: ${Number(r.execution_count || 0)})</div>
                </div>
              `;
            })
            .join("")
        : '<div class="crm-muted">No automation workflow rules yet.</div>';
    }

    const toolsBox = document.getElementById("crm-aitools-list");
    if (toolsBox) {
      toolsBox.innerHTML = state.aiTools.length
        ? state.aiTools.map(t => `
            <div class="crm-list-card">
              <div class="crm-list-head">
                <div>
                  <strong>${esc(t.name)}</strong>
                  <span class="crm-pill crm-pill--chan">${esc(t.http_method)}</span>
                  ${t.requires_confirmation ? '<span class="crm-pill crm-pill--warn">Confirm Gate</span>' : ''}
                </div>
                <button type="button" class="crm-btn-sm crm-btn-danger" data-crm-action="delete-aitool" data-id="${esc(t.id)}">Delete</button>
              </div>
              <div class="crm-muted">${esc(t.description)} · <code>${esc(t.endpoint_url)}</code> (runs: ${Number(t.execution_count || 0)})</div>
            </div>`).join("")
        : '<div class="crm-muted">No custom AI HTTP actions registered yet.</div>';
    }
  }

  function renderPlatformTab() {
    const kbBox = document.getElementById("crm-kb-docs-list");
    if (kbBox) {
      if (state.kbDocs === null) {
        kbBox.innerHTML = '<div class="crm-muted">Manager permissions required to manage Knowledge Base documents.</div>';
      } else if (!state.kbDocs.length) {
        kbBox.innerHTML = '<div class="crm-muted">No KB policy files uploaded yet (PDF, TXT, MD up to 20 MB).</div>';
      } else {
        kbBox.innerHTML = state.kbDocs.map(d => `
          <div class="crm-list-card">
            <div class="crm-list-head">
              <div>
                <strong>${esc(d.title)}</strong>
                <span class="crm-pill ${d.status === "indexed" ? "crm-pill--ok" : d.status === "failed" ? "crm-pill--warn" : "crm-pill--chan"}">${esc(d.status)}</span>
                <span class="crm-muted">${Number(d.chunk_count || 0)} chunks</span>
              </div>
              <button type="button" class="crm-btn-sm crm-btn-danger" data-crm-action="delete-kb-doc" data-id="${esc(d.doc_id)}">Delete</button>
            </div>
            ${d.last_error ? `<div class="crm-muted" style="color:var(--danger-ink,#ef4444);">${esc(d.last_error)}</div>` : `<div class="crm-muted">Updated ${fmtTime(d.updated_at)}</div>`}
          </div>`).join("");
      }
    }

    const artBox = document.getElementById("crm-articles-list");
    if (artBox) {
      if (state.articles === null) {
        artBox.innerHTML = '<div class="crm-muted">Manager permissions required to manage Help Center articles.</div>';
      } else {
        artBox.innerHTML = state.articles.length
          ? state.articles.map(a => `
              <div class="crm-list-card">
                <div class="crm-list-head">
                  <div><strong>${esc(a.title)}</strong> <span class="crm-pill">${esc(a.category)}</span></div>
                  <button type="button" class="crm-btn-sm crm-btn-danger" data-crm-action="delete-article" data-id="${esc(a.id)}">Delete</button>
                </div>
                <div class="crm-muted">/api/public/help/articles/${esc(a.slug)} · ${Number(a.view_count || 0)} views · ${Number(a.helpful_count || 0)} helpful</div>
              </div>`).join("")
          : '<div class="crm-muted">No help center articles published yet.</div>';
      }
    }

    const opsBox = document.getElementById("crm-ops-monitoring");
    if (opsBox) {
      if (state.opsSnapshot === false) {
        opsBox.innerHTML = '<div class="crm-muted">Manager permissions required for cluster health &amp; backup snapshots.</div>';
      } else if (!state.opsSnapshot) {
        opsBox.innerHTML = '<div class="crm-muted">Click "Run Probe" or "Backup Now" to capture health &amp; database backups.</div>';
      } else {
        const up = state.opsSnapshot.uptime || {};
        const bkMeta = state.opsSnapshot.backups || {};
        const bks = Array.isArray(bkMeta.items) ? bkMeta.items : [];
        opsBox.innerHTML = `
          <div class="crm-chip-row" style="margin-bottom:8px;">
            <span class="crm-pill crm-pill--ok">Uptime: ${Number(up.uptime_pct ?? 100).toFixed(2)}%</span>
            <span class="crm-pill">Status: ${esc(up.current_status || "operational")}</span>
            <span class="crm-pill">P95: ${Number(up.p95_latency_ms || 0)} ms</span>
            <span class="crm-pill">Backups: ${Number(bkMeta.count || bks.length)}</span>
          </div>
          ${bks.slice(0, 4).map(b => `<div class="crm-muted">${esc(b.db_file || b.id || "backup")} · ${Number(b.db_size_bytes || 0)} B · ${fmtTime(b.timestamp)}</div>`).join("")}
        `;
      }
    }

    const evalBox = document.getElementById("crm-eval-results");
    if (evalBox) {
      if (!state.evalReport) {
        evalBox.innerHTML = '<div class="crm-muted">Click "Run Evaluation" to verify safety gates, schema contracts, and regression checks.</div>';
      } else {
        const r = state.evalReport;
        evalBox.innerHTML = `
          <div class="crm-strong" style="margin-bottom:6px;">Result: ${Number(r.passed)}/${Number(r.total)} passed (${esc(r.mode)})</div>
          ${(r.results || []).map(item => `
            <div class="crm-tl-item">
              <span class="crm-pill ${item.result === 'PASS' ? 'crm-pill--ok' : 'crm-pill--warn'}">${esc(item.result)}</span>
              <strong>${esc(item.scenario)}</strong>
              <span class="crm-muted">${esc(item.detail || '')}</span>
            </div>`).join('')}
        `;
      }
    }
  }

  function renderWebhooks() {
    const secretBanner = document.getElementById("crm-webhook-secret-banner");
    if (secretBanner) {
      if (state.lastWebhookSecret) {
        secretBanner.classList.remove("hidden");
        secretBanner.innerHTML = `
          <div>
            <strong>Signing Secret (save now — shown once):</strong>
            <code>${esc(state.lastWebhookSecret)}</code>
          </div>
          <button type="button" class="crm-btn-sm" data-crm-action="dismiss-secret">Dismiss</button>
        `;
      } else {
        secretBanner.classList.add("hidden");
        secretBanner.innerHTML = "";
      }
    }

    const epBody = document.getElementById("crm-webhooks-tbody");
    if (epBody) {
      if (state.endpoints === null) {
        epBody.innerHTML = '<tr><td colspan="5" class="crm-empty-row">Manager permissions required to manage outbound webhooks.</td></tr>';
      } else if (!state.endpoints.length) {
        epBody.innerHTML = '<tr><td colspan="5" class="crm-empty-row">No outbound webhook endpoints registered yet.</td></tr>';
      } else {
        epBody.innerHTML = state.endpoints
          .map(
            (ep) => `
            <tr>
              <td class="crm-strong">${esc(ep.name)}</td>
              <td><code>${esc(ep.url)}</code></td>
              <td>${(ep.events || []).map((e) => `<span class="crm-pill">${esc(e)}</span>`).join(" ")}</td>
              <td>${ep.failure_count ? `<span class="crm-pill crm-pill--warn">${Number(ep.failure_count)} failures</span>` : '<span class="crm-pill crm-pill--ok">Healthy</span>'}</td>
              <td style="text-align:right;">
                <button type="button" class="crm-btn-sm crm-btn-danger" data-crm-action="delete-webhook" data-id="${esc(ep.id)}">Remove</button>
              </td>
            </tr>
          `
          )
          .join("");
      }
    }

    const delBody = document.getElementById("crm-deliveries-tbody");
    if (delBody) {
      if (state.deliveries === null) {
        delBody.innerHTML = '<tr><td colspan="5" class="crm-empty-row">Manager permissions required to inspect webhook deliveries.</td></tr>';
      } else if (!state.deliveries.length) {
        delBody.innerHTML = '<tr><td colspan="5" class="crm-empty-row">No outbound webhook deliveries logged yet.</td></tr>';
      } else {
        delBody.innerHTML = state.deliveries
          .map(
            (d) => `
            <tr>
              <td><code>${esc(d.event_type)}</code></td>
              <td><span class="crm-pill ${d.status === "delivered" ? "crm-pill--ok" : d.status === "dead_letter" ? "crm-pill--warn" : ""}">${esc(d.status)}</span></td>
              <td style="text-align:center;">${Number(d.attempts || 0)}</td>
              <td>${d.response_status ? esc(d.response_status) : esc(d.error_message || "Pending")}</td>
              <td style="text-align:right;">
                ${d.status !== "delivered" ? `<button type="button" class="crm-btn-sm" data-crm-action="retry-delivery" data-id="${esc(d.id)}">Retry</button>` : '<span class="crm-muted">OK</span>'}
              </td>
            </tr>
          `
          )
          .join("");
      }
    }
  }

  async function handleActionClick(btn) {
    const action = btn.dataset.crmAction;
    if (!action) return;

    if (action === "refresh") {
      await loadAllData();
      toast("CRM workspace refreshed", "success");
      return;
    }

    if (action === "sla-sweep") {
      try {
        const res = await apiFetch("/teams/sla/sweep", { method: "POST" });
        toast(`SLA sweep checked: ${res.breached_count || 0} escalated`, "info");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "view-timeline") {
      try {
        state.selectedTimeline = await apiFetch(`/crm/contacts/${encodeURIComponent(btn.dataset.id)}/timeline`);
        renderContactsAndTasks();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "close-timeline") {
      state.selectedTimeline = null;
      renderContactsAndTasks();
      return;
    }

    if (action === "mark-mention-read") {
      try {
        await apiFetch(`/crm/mentions/${encodeURIComponent(btn.dataset.id)}/read`, { method: "POST" });
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "toggle-task") {
      const nextStatus = btn.dataset.status === "done" ? "open" : "done";
      try {
        await apiFetch(`/crm/tasks/${encodeURIComponent(btn.dataset.id)}`, {
          method: "PATCH",
          body: JSON.stringify({ status: nextStatus }),
        });
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "sync-imap") {
      try {
        btn.disabled = true;
        toast("Syncing email inbox via IMAP...", "info");
        const res = await apiFetch(`/channels/accounts/${encodeURIComponent(btn.dataset.id)}/sync-imap`, { method: "POST" });
        toast(`IMAP sync done: ${Number(res.fetched || 0)} fetched, ${Number(res.processed || 0)} processed`, "success");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
      return;
    }

    if (action === "delete-channel") {
      try {
        await apiFetch(`/channels/accounts/${encodeURIComponent(btn.dataset.id)}`, { method: "DELETE" });
        toast("Channel removed", "info");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "remove-team-member") {
      try {
        await apiFetch(
          `/teams/${encodeURIComponent(btn.dataset.teamId)}/members/${encodeURIComponent(btn.dataset.username)}`,
          { method: "DELETE" }
        );
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "toggle-rule") {
      const nextActive = btn.dataset.active !== "1";
      try {
        await apiFetch(`/workflows/rules/${encodeURIComponent(btn.dataset.id)}`, {
          method: "PATCH",
          body: JSON.stringify({ is_active: nextActive }),
        });
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "delete-rule") {
      try {
        await apiFetch(`/workflows/rules/${encodeURIComponent(btn.dataset.id)}`, { method: "DELETE" });
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "delete-webhook") {
      try {
        await apiFetch(`/webhooks/endpoints/${encodeURIComponent(btn.dataset.id)}`, { method: "DELETE" });
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "retry-delivery") {
      try {
        await apiFetch(`/webhooks/deliveries/${encodeURIComponent(btn.dataset.id)}/retry`, { method: "POST" });
        toast("Webhook delivery queued", "success");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "dismiss-secret") {
      state.lastWebhookSecret = null;
      renderWebhooks();
      return;
    }

    if (action === "delete-aitool") {
      try {
        await apiFetch(`/workflows/ai-tools/${encodeURIComponent(btn.dataset.id)}`, { method: "DELETE" });
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "delete-kb-doc") {
      try {
        await apiFetch(`/admin/kb/${encodeURIComponent(btn.dataset.id)}`, { method: "DELETE" });
        toast("Knowledge document purged", "info");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "delete-article") {
      try {
        await apiFetch(`/admin/help-articles/${encodeURIComponent(btn.dataset.id)}`, { method: "DELETE" });
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "ops-probe") {
      try {
        const res = await apiFetch("/admin/ops/probe", { method: "POST" });
        toast(`Probe complete: ${res.status} (${res.latency_ms}ms)`, "info");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
      return;
    }

    if (action === "ops-backup") {
      try {
        const res = await apiFetch("/admin/ops/backup", { method: "POST" });
        toast(`Backup saved: ${res.db_file || res.id || "ok"}`, "success");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
    }
  }

  async function handleFormSubmit(form) {
    const fid = form.id;
    try {
      if (fid === "crm-new-deal-form") {
        await apiFetch("/crm/deals", {
          method: "POST",
          body: JSON.stringify({
            title: document.getElementById("crm-deal-title").value.trim(),
            amount: Number(document.getElementById("crm-deal-amount").value || 0),
            stage: document.getElementById("crm-deal-stage").value,
            contact_id: document.getElementById("crm-deal-contact-id").value || null,
          }),
        });
        form.reset();
        toast("Deal created", "success");
        await loadAllData();
      } else if (fid === "crm-order-attr-form") {
        const res = await apiFetch("/crm/attribution/order-event", {
          method: "POST",
          body: JSON.stringify({
            external_order_id: document.getElementById("crm-attr-order-id").value.trim(),
            amount: Number(document.getElementById("crm-attr-amount").value || 0),
            email: document.getElementById("crm-attr-email").value.trim() || null,
          }),
        });
        form.reset();
        toast(res.attributed ? "Order attributed to recent support conversation!" : "Order recorded on contact LTV", "success");
        await loadAllData();
      } else if (fid === "crm-new-contact-form") {
        const rawTags = document.getElementById("crm-contact-tags").value.trim();
        await apiFetch("/crm/contacts", {
          method: "POST",
          body: JSON.stringify({
            full_name: document.getElementById("crm-contact-name").value.trim() || null,
            email: document.getElementById("crm-contact-email").value.trim() || null,
            phone: document.getElementById("crm-contact-phone").value.trim() || null,
            tags: rawTags ? rawTags.split(",").map((s) => s.trim()).filter(Boolean) : [],
            company_id: document.getElementById("crm-contact-company-id")?.value || null,
          }),
        });
        form.reset();
        toast("Contact saved", "success");
        await loadAllData();
      } else if (fid === "crm-new-company-form") {
        await apiFetch("/crm/companies", {
          method: "POST",
          body: JSON.stringify({
            name: document.getElementById("crm-company-name").value.trim(),
            domain: document.getElementById("crm-company-domain").value.trim() || null,
            tier: document.getElementById("crm-company-tier").value,
            arr: Number(document.getElementById("crm-company-arr").value || 0),
          }),
        });
        form.reset();
        toast("Company created", "success");
        await loadAllData();
      } else if (fid === "crm-new-task-form") {
        await apiFetch("/crm/tasks", {
          method: "POST",
          body: JSON.stringify({
            title: document.getElementById("crm-task-title").value.trim(),
            priority: document.getElementById("crm-task-priority").value,
          }),
        });
        form.reset();
        toast("Task added", "success");
        await loadAllData();
      } else if (fid === "crm-new-custom-field-form") {
        await apiFetch("/crm/custom-fields", {
          method: "POST",
          body: JSON.stringify({
            field_key: document.getElementById("crm-cf-key").value.trim(),
            label: document.getElementById("crm-cf-label").value.trim(),
            entity_type: document.getElementById("crm-cf-entity").value,
            field_type: document.getElementById("crm-cf-type").value,
          }),
        });
        form.reset();
        toast("Custom field saved", "success");
        await loadAllData();
      } else if (fid === "crm-new-channel-form") {
        const teamId = document.getElementById("crm-channel-team-id").value;
        const chanType = document.getElementById("crm-channel-type").value;
        const config = {
          ...(teamId ? { default_team_id: teamId } : {}),
          auto_ai_reply: Boolean(document.getElementById("crm-channel-auto-ai")?.checked),
        };
        const credentials = {};
        if (chanType === "email") {
          const provider = document.getElementById("crm-email-provider")?.value || "smtp";
          config.provider = provider;
          config.from_email = document.getElementById("crm-channel-address").value.trim();
          config.sender_name = document.getElementById("crm-channel-name").value.trim();
          if (provider === "smtp") {
            const smtpHost = document.getElementById("crm-email-smtp-host")?.value.trim();
            const smtpPort = Number(document.getElementById("crm-email-smtp-port")?.value || 587);
            const smtpUser = document.getElementById("crm-email-smtp-user")?.value.trim();
            const smtpPass = document.getElementById("crm-email-smtp-pass")?.value || "";
            const imapHost = document.getElementById("crm-email-imap-host")?.value.trim();
            const imapPort = Number(document.getElementById("crm-email-imap-port")?.value || 993);
            if (smtpHost) {
              config.smtp_host = smtpHost;
              config.smtp_port = smtpPort;
            }
            if (smtpUser) config.smtp_username = smtpUser;
            if (smtpPass) credentials.smtp_password = smtpPass;
            if (imapHost) {
              config.imap_host = imapHost;
              config.imap_port = imapPort;
            }
          } else if (provider === "resend" || provider === "sendgrid") {
            const apiKey = document.getElementById("crm-email-api-key")?.value.trim();
            if (apiKey) credentials[provider === "resend" ? "resend_api_key" : "sendgrid_api_key"] = apiKey;
          } else if (provider === "relay") {
            const relayUrl = document.getElementById("crm-email-relay-url")?.value.trim();
            if (relayUrl) config.outbound_webhook_url = relayUrl;
          }
        }
        await apiFetch("/channels/accounts", {
          method: "POST",
          body: JSON.stringify({
            channel: chanType,
            name: document.getElementById("crm-channel-name").value.trim(),
            address_or_id: document.getElementById("crm-channel-address").value.trim(),
            webhook_secret: document.getElementById("crm-channel-secret").value.trim() || null,
            config,
            ...(Object.keys(credentials).length ? { credentials } : {}),
          }),
        });
        form.reset();
        syncEmailChannelFields();
        toast("Channel account connected", "success");
        await loadAllData();
      } else if (fid === "crm-new-team-form") {
        const slaRaw = document.getElementById("crm-team-sla").value;
        await apiFetch("/teams", {
          method: "POST",
          body: JSON.stringify({
            name: document.getElementById("crm-team-name").value.trim(),
            routing_strategy: document.getElementById("crm-team-strategy").value,
            max_concurrent_per_agent: Number(document.getElementById("crm-team-cap").value || 10),
            sla_minutes_override: slaRaw ? Number(slaRaw) : null,
          }),
        });
        form.reset();
        toast("Support team created", "success");
        await loadAllData();
      } else if (fid === "crm-add-member-form") {
        const tid = document.getElementById("crm-member-team-id").value;
        if (!tid) return toast("Select a team first", "error");
        await apiFetch(`/teams/${encodeURIComponent(tid)}/members`, {
          method: "POST",
          body: JSON.stringify({
            agent_username: document.getElementById("crm-member-username").value.trim(),
          }),
        });
        form.reset();
        toast("Team member assigned", "success");
        await loadAllData();
      } else if (fid === "crm-new-rule-form") {
        const field = document.getElementById("crm-rule-cond-field").value.trim();
        const op = document.getElementById("crm-rule-cond-op").value;
        const rawVal = document.getElementById("crm-rule-cond-val").value.trim();
        const conditions = field ? [{ field, op, value: rawVal }] : [];
        const actType = document.getElementById("crm-rule-act-type").value;
        const actVal = document.getElementById("crm-rule-act-val").value.trim();
        const actObj = { type: actType };
        if (actType === "set_priority") actObj.priority = actVal;
        else if (actType === "add_tags") actObj.tags = actVal.split(",").map((s) => s.trim()).filter(Boolean);
        else if (actType === "assign_team") actObj.team_id = actVal;
        else if (actType === "assign_agent") actObj.agent_username = actVal;
        else if (actType === "create_task") actObj.title = actVal;
        else if (actType === "dispatch_webhook") actObj.event_type = actVal;
        else actObj.value = actVal;
        await apiFetch("/workflows/rules", {
          method: "POST",
          body: JSON.stringify({
            name: document.getElementById("crm-rule-name").value.trim(),
            trigger_event: document.getElementById("crm-rule-trigger").value,
            conditions,
            actions: [actObj],
          }),
        });
        form.reset();
        toast("Workflow rule saved", "success");
        await loadAllData();
      } else if (fid === "crm-dryrun-form") {
        let ctxObj = {};
        const rawCtx = document.getElementById("crm-dryrun-context").value.trim();
        if (rawCtx) ctxObj = JSON.parse(rawCtx);
        const res = await apiFetch("/workflows/rules/test", {
          method: "POST",
          body: JSON.stringify({
            trigger_event: document.getElementById("crm-dryrun-trigger").value,
            context: ctxObj,
          }),
        });
        const out = document.getElementById("crm-dryrun-result");
        if (out) {
          const names = (res.matched || []).map((m) => `${m.rule_name} (${(m.actions || []).map((a) => a.type).join(", ")})`);
          out.textContent = res.matched_count ? `Matched ${res.matched_count} rule(s): ${names.join(" | ")}` : "No rules matched this test context.";
        }
      } else if (fid === "crm-new-webhook-form") {
        const rawEvents = document.getElementById("crm-webhook-events").value.trim();
        const res = await apiFetch("/webhooks/endpoints", {
          method: "POST",
          body: JSON.stringify({
            name: document.getElementById("crm-webhook-name").value.trim(),
            url: document.getElementById("crm-webhook-url").value.trim(),
            events: rawEvents ? rawEvents.split(",").map((s) => s.trim()).filter(Boolean) : ["*"],
          }),
        });
        form.reset();
        state.lastWebhookSecret = res.signing_secret || null;
        toast("Webhook endpoint registered", "success");
        await loadAllData();
      } else if (fid === "crm-new-aitool-form") {
        await apiFetch("/workflows/ai-tools", {
          method: "POST",
          body: JSON.stringify({
            name: document.getElementById("crm-aitool-name").value.trim(),
            description: document.getElementById("crm-aitool-desc").value.trim(),
            http_method: document.getElementById("crm-aitool-method").value,
            endpoint_url: document.getElementById("crm-aitool-url").value.trim(),
            requires_confirmation: Boolean(document.getElementById("crm-aitool-confirm")?.checked),
          }),
        });
        form.reset();
        toast("Custom AI Action saved", "success");
        await loadAllData();
      } else if (fid === "crm-kb-upload-form") {
        const title = document.getElementById("crm-kb-title").value.trim();
        const fileEl = document.getElementById("crm-kb-file");
        const f = fileEl?.files?.[0];
        if (!f) return toast("Select a PDF, TXT or MD file", "error");
        const fd = new FormData();
        fd.append("title", title);
        fd.append("file", f);
        await apiFetch("/admin/kb/upload", { method: "POST", body: fd });
        form.reset();
        toast("Document queued for indexing", "success");
        await loadAllData();
      } else if (fid === "crm-new-article-form") {
        await apiFetch("/admin/help-articles", {
          method: "POST",
          body: JSON.stringify({
            title: document.getElementById("crm-art-title").value.trim(),
            category: document.getElementById("crm-art-category").value.trim() || "General",
            body_md: document.getElementById("crm-art-body").value.trim(),
          }),
        });
        form.reset();
        toast("Help Center article published", "success");
        await loadAllData();
      } else if (fid === "crm-eval-run-form") {
        const mode = document.getElementById("crm-eval-mode").value;
        toast("Running AI safety evaluations...", "info");
        state.evalReport = await apiFetch("/admin/evals/run", {
          method: "POST",
          body: JSON.stringify({ mode }),
        });
        renderPlatformTab();
        toast(`Eval complete: ${state.evalReport.passed}/${state.evalReport.total} passed`, "success");
      }
    } catch (err) {
      toast(err.message || "Operation failed", "error");
    }
  }

  function syncEmailChannelFields() {
    const chanSel = document.getElementById("crm-channel-type");
    const emailFields = document.getElementById("crm-email-fields");
    if (!chanSel || !emailFields) return;
    const isEmail = chanSel.value === "email";
    emailFields.classList.toggle("hidden", !isEmail);
    if (!isEmail) return;
    const prov = document.getElementById("crm-email-provider")?.value || "smtp";
    document.getElementById("crm-email-smtp-wrap")?.classList.toggle("hidden", prov !== "smtp");
    document.getElementById("crm-email-api-wrap")?.classList.toggle("hidden", prov !== "resend" && prov !== "sendgrid");
    document.getElementById("crm-email-relay-wrap")?.classList.toggle("hidden", prov !== "relay");
  }

  function bindEvents() {
    const root = document.getElementById("view-crm");
    if (!root || root.dataset.crmBound === "1") return;
    root.dataset.crmBound = "1";
    syncEmailChannelFields();

    root.addEventListener("click", (ev) => {
      const tabBtn = ev.target.closest("#crm-tab-selector .segment-btn");
      if (tabBtn && tabBtn.dataset.crmTab) {
        state.activeTab = tabBtn.dataset.crmTab;
        renderActiveTab();
        return;
      }
      const actionBtn = ev.target.closest("[data-crm-action]");
      if (actionBtn && actionBtn.tagName === "BUTTON") {
        handleActionClick(actionBtn);
      }
    });

    root.addEventListener("change", async (ev) => {
      if (ev.target.id === "crm-channel-type" || ev.target.id === "crm-email-provider") {
        syncEmailChannelFields();
        return;
      }
      const sel = ev.target.closest('select[data-crm-action="move-deal"]');
      if (!sel) return;
      try {
        await apiFetch(`/crm/deals/${encodeURIComponent(sel.dataset.id)}`, {
          method: "PATCH",
          body: JSON.stringify({ stage: sel.value }),
        });
        toast(`Moved deal to ${STAGE_LABELS[sel.value] || sel.value}`, "success");
        await loadAllData();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    root.addEventListener("submit", (ev) => {
      const form = ev.target.closest("form");
      if (!form) return;
      ev.preventDefault();
      handleFormSubmit(form);
    });
  }

  window.loadCrmStudio = function () {
    bindEvents();
    loadAllData();
  };

  document.addEventListener("DOMContentLoaded", bindEvents);
})();
