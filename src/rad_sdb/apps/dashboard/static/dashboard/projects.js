/* Zero-dependency UI helpers for Projects Dashboard, Access Policy, API Keys, AI Model Wizard,
   AI Chat-style Project Workspace Chat UI, and Integration Hub. */
(function () {
  function getCookie(name) {
    const match = document.cookie.match(new RegExp("(^|; )" + name + "=([^;]+)"));
    return match ? decodeURIComponent(match[2]) : "";
  }

  function escHtml(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Copy buttons
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-copy-text], [data-copy-target]");
    if (!btn) return;
    let text = btn.getAttribute("data-copy-text") || "";
    const targetId = btn.getAttribute("data-copy-target");
    if (targetId) {
      const el = document.getElementById(targetId);
      text = el ? (el.value !== undefined && el.tagName === "INPUT" ? el.value : el.textContent || "") : "";
    }
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    const orig = btn.innerHTML;
    btn.classList.add("is-copied");
    btn.textContent = "Copied!";
    setTimeout(() => {
      btn.classList.remove("is-copied");
      btn.innerHTML = orig;
    }, 1500);
  });

  // Reveal / Hide password inputs
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-reveal-input]");
    if (!btn) return;
    const inp = document.getElementById(btn.getAttribute("data-reveal-input"));
    if (!inp) return;
    const show = inp.type === "password";
    inp.type = show ? "text" : "password";
    btn.textContent = show ? "Hide" : "Show";
  });

  // Delegated confirm dialogs (avoids inline onsubmit JS & apostrophe/XSS breakage)
  document.addEventListener("submit", (e) => {
    const form = e.target.closest("form[data-confirm-msg]");
    if (!form) return;
    const msg = form.getAttribute("data-confirm-msg") || "Are you sure?";
    if (!window.confirm(msg)) {
      e.preventDefault();
    }
  });

  // Stripe / Gemini-style API Key Management modals, toast, search/filter/sort
  let pjkToastTimer = null;
  const showPjkToast = (msg) => {
    const t = document.getElementById("pjk-toast");
    if (!t) return;
    t.textContent = msg;
    t.classList.add("show");
    clearTimeout(pjkToastTimer);
    pjkToastTimer = setTimeout(() => t.classList.remove("show"), 2400);
  };
  const copyPjkText = (txt, label) => {
    if (!txt) return;
    const done = () => showPjkToast(label || "Copied to clipboard");
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(done).catch(done);
    } else {
      const ta = document.createElement("textarea");
      ta.value = txt;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      done();
    }
  };
  // Portal API key modals & toast straight to document.body so NO parent overflow/stacking context traps them
  const portalPjkModals = () => {
    document.querySelectorAll(".pjk-modal-backdrop, #pjk-toast").forEach((node) => {
      if (node.parentElement !== document.body) {
        document.body.appendChild(node);
      }
    });
    syncBodyScrollLock();
  };
  const syncBodyScrollLock = () => {
    const anyOpen = Boolean(document.querySelector(".pjk-modal-backdrop.open:not([hidden])"));
    document.body.classList.toggle("pjk-modal-open", anyOpen);
  };
  const openPjkModal = (id) => {
    document.querySelectorAll(".pjk-modal-backdrop.open").forEach((m) => {
      if (m.id !== id) {
        m.classList.remove("open");
        m.hidden = true;
      }
    });
    const el = document.getElementById(id);
    if (el) {
      el.hidden = false;
      el.classList.add("open");
    }
    syncBodyScrollLock();
  };
  const closePjkModal = (id) => {
    const el = document.getElementById(id);
    if (el) {
      el.classList.remove("open");
      el.hidden = true;
    }
    syncBodyScrollLock();
  };
  portalPjkModals();
  const openConfirmModal = ({ action, keyId, title, msg, label, danger }) => {
    const cm = document.getElementById("pjk-confirm-modal");
    if (!cm) return;
    document.getElementById("pjk-confirm-action-input").value = action;
    document.getElementById("pjk-confirm-key-id-input").value = keyId;
    document.getElementById("pjk-confirm-title").textContent = title;
    document.getElementById("pjk-confirm-msg").textContent = msg;
    const submitBtn = document.getElementById("pjk-confirm-submit-btn");
    submitBtn.textContent = label || "Confirm";
    submitBtn.className = danger ? "btn btn-danger pjk-btn" : "btn btn-primary pjk-btn";
    openPjkModal("pjk-confirm-modal");
  };

  // Toggle custom expiration date pickers
  const bindExpPicker = (selId, dateId) => {
    const sel = document.getElementById(selId);
    const dt = document.getElementById(dateId);
    if (!sel || !dt) return;
    sel.addEventListener("change", () => {
      const isCustom = sel.value === "custom";
      dt.style.display = isCustom ? "block" : "none";
      dt.required = isCustom;
    });
  };
  bindExpPicker("pjk-create-exp-mode", "pjk-create-exp-date");
  bindExpPicker("pjk-edit-exp-mode", "pjk-edit-exp-date");

  // Search, status filter, sort on API keys table
  const pjkSearch = document.getElementById("pjk-search-input");
  const pjkSort = document.getElementById("pjk-sort-select");
  const pjkTbody = document.getElementById("pjk-keys-tbody");
  let pjkStatusFilter = "all";
  const applyPjkFilters = () => {
    if (!pjkTbody) return;
    const q = (pjkSearch?.value || "").trim().toLowerCase();
    const rows = Array.from(pjkTbody.querySelectorAll(".pjk-key-row-item"));
    let visible = 0;
    rows.forEach((r) => {
      const stOk = pjkStatusFilter === "all" || r.getAttribute("data-key-status") === pjkStatusFilter;
      const qOk = !q || (r.getAttribute("data-search") || "").includes(q);
      const show = stOk && qOk;
      r.style.display = show ? "" : "none";
      if (show) visible += 1;
    });
    const sortMode = pjkSort?.value || "newest";
    rows.sort((a, b) => {
      if (sortMode === "name") return (a.getAttribute("data-key-name") || "").localeCompare(b.getAttribute("data-key-name") || "");
      const da = a.getAttribute("data-key-created") || "";
      const db = b.getAttribute("data-key-created") || "";
      return sortMode === "oldest" ? da.localeCompare(db) : db.localeCompare(da);
    });
    rows.forEach((r) => pjkTbody.appendChild(r));
    const nm = document.getElementById("pjk-no-match");
    if (nm) nm.classList.toggle("is-hidden", rows.length === 0 || visible > 0);
  };
  pjkSearch?.addEventListener("input", applyPjkFilters);
  pjkSort?.addEventListener("change", applyPjkFilters);

  document.addEventListener("click", (e) => {
    // Open Create API Key modal
    if (e.target.closest("#pjk-open-create-btn, [data-pjk-trigger-create]")) {
      openPjkModal("pjk-create-modal");
      return;
    }
    // Status filter pills
    const fp = e.target.closest("[data-pjk-status-filter]");
    if (fp) {
      pjkStatusFilter = fp.getAttribute("data-pjk-status-filter") || "all";
      document.querySelectorAll("[data-pjk-status-filter]").forEach((x) => x.classList.toggle("active", x === fp));
      applyPjkFilters();
      return;
    }
    // Copy buttons with toast
    const copyBtn = e.target.closest("[data-pjk-copy]");
    if (copyBtn) {
      copyPjkText(copyBtn.getAttribute("data-pjk-copy") || "", "Copied to clipboard");
      return;
    }
    // Close modal (and clear one-time secret from DOM on dismissal!)
    const closeBtn = e.target.closest("[data-pjk-close]");
    if (closeBtn) {
      const clearId = closeBtn.getAttribute("data-pjk-clear-secret");
      if (clearId) {
        const inp = document.getElementById(clearId);
        if (inp) inp.value = "";
      }
      closePjkModal(closeBtn.getAttribute("data-pjk-close"));
      return;
    }
    if (e.target.classList && e.target.classList.contains("pjk-modal-backdrop")) {
      if (e.target.id === "pjk-created-modal") {
        const inp = document.getElementById("pjk-once-secret-input");
        if (inp) inp.value = "";
      }
      closePjkModal(e.target.id);
      return;
    }
    const tog = e.target.closest("[data-pjk-toggle-secret]");
    if (tog) {
      const inp = document.getElementById(tog.getAttribute("data-pjk-toggle-secret"));
      if (!inp) return;
      const show = inp.type === "password";
      inp.type = show ? "text" : "password";
      tog.textContent = show ? "Hide" : "Show";
      return;
    }
    // Confirmation modal triggers (table row Rotate / Revoke / Delete)
    const cf = e.target.closest("[data-pjk-confirm-action]");
    if (cf) {
      openConfirmModal({
        action: cf.getAttribute("data-pjk-confirm-action") || "",
        keyId: cf.getAttribute("data-pjk-confirm-key-id") || "",
        title: cf.getAttribute("data-pjk-confirm-title") || "Confirm Action",
        msg: cf.getAttribute("data-pjk-confirm-msg") || "",
        label: cf.getAttribute("data-pjk-confirm-label") || "Confirm",
        danger: cf.getAttribute("data-pjk-confirm-danger") === "1",
      });
      return;
    }
    // Open Edit API Key modal (non-secret metadata only)
    const editBtn = e.target.closest("[data-open-edit-key]");
    if (!editBtn) return;
    const modal = document.getElementById("pjk-edit-modal");
    if (!modal) return;
    const keyId = editBtn.getAttribute("data-open-edit-key") || "";
    const keyName = editBtn.getAttribute("data-key-name") || "";
    const keyPrefix = editBtn.getAttribute("data-key-prefix") || "";
    const status = editBtn.getAttribute("data-key-status") || "active";
    const scopes = (editBtn.getAttribute("data-key-scopes") || "chat").split(",").map((s) => s.trim());

    document.getElementById("pjk-edit-key-id").value = keyId;
    document.getElementById("pjk-edit-name").value = keyName;
    document.getElementById("pjk-edit-rpm").value = editBtn.getAttribute("data-key-rpm") || "";
    document.getElementById("pjk-edit-masked-key").value = keyPrefix + "_••••••••••••••••";
    document.getElementById("pjk-meta-id").textContent = keyId || "—";
    document.getElementById("pjk-meta-prefix").textContent = keyPrefix || "—";
    document.getElementById("pjk-meta-created").textContent = editBtn.getAttribute("data-key-created") || "—";
    document.getElementById("pjk-meta-expires").textContent = editBtn.getAttribute("data-key-expires") || "Never";
    document.getElementById("pjk-meta-last-used").textContent = editBtn.getAttribute("data-key-last-used") || "Never";
    document.getElementById("pjk-meta-status").textContent = status.charAt(0).toUpperCase() + status.slice(1);
    const pill = document.getElementById("pjk-edit-status-pill");
    if (pill) {
      pill.textContent = status.charAt(0).toUpperCase() + status.slice(1);
      pill.className = "pj-pill " + (status === "active" ? "is-ok" : status === "revoked" ? "is-err" : "is-warn");
    }
    document.querySelectorAll("[data-pjk-edit-scope]").forEach((cb) => {
      cb.checked = scopes.includes(cb.getAttribute("data-pjk-edit-scope"));
    });
    const expSel = document.getElementById("pjk-edit-exp-mode");
    const expDt = document.getElementById("pjk-edit-exp-date");
    if (expSel) expSel.value = "keep";
    if (expDt) { expDt.style.display = "none"; expDt.value = ""; expDt.required = false; }

    document.getElementById("pjk-edit-copy-prefix").onclick = () => copyPjkText(keyPrefix, "Copied key prefix (not a secret)");
    document.getElementById("pjk-edit-copy-id").onclick = () => copyPjkText(keyId, "Copied key ID");
    const rotBtn = document.getElementById("pjk-edit-rotate-btn");
    const revBtn = document.getElementById("pjk-edit-revoke-btn");
    const delBtn = document.getElementById("pjk-edit-delete-btn");
    if (rotBtn) {
      rotBtn.style.display = status === "active" ? "" : "none";
      rotBtn.onclick = () => {
        closePjkModal("pjk-edit-modal");
        openConfirmModal({
          action: "rotate",
          keyId,
          title: `Rotate API Key '${keyName}'?`,
          msg: `This immediately revokes ${keyPrefix}_•••• and generates a brand-new replacement secret shown once. Update your external apps right after rotating.`,
          label: "Rotate Key",
          danger: false,
        });
      };
    }
    if (revBtn) {
      revBtn.style.display = status === "active" ? "" : "none";
      revBtn.onclick = () => {
        closePjkModal("pjk-edit-modal");
        openConfirmModal({
          action: "revoke",
          keyId,
          title: `Revoke API Key '${keyName}'?`,
          msg: `Revoking immediately blocks authentication for ${keyPrefix}_••••. This cannot be undone.`,
          label: "Revoke Key",
          danger: true,
        });
      };
    }
    if (delBtn) {
      delBtn.onclick = () => {
        closePjkModal("pjk-edit-modal");
        openConfirmModal({
          action: "delete",
          keyId,
          title: `Delete API Key '${keyName}'?`,
          msg: "Permanently deletes this API key record. Your project and database will NOT be deleted.",
          label: "Delete Key",
          danger: true,
        });
      };
    }
    openPjkModal("pjk-edit-modal");
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (document.getElementById("pjk-created-modal")?.classList.contains("open")) {
        const inp = document.getElementById("pjk-once-secret-input");
        if (inp) inp.value = "";
      }
      document.querySelectorAll(".pjk-modal-backdrop.open").forEach((m) => {
        m.classList.remove("open");
        m.hidden = true;
      });
      syncBodyScrollLock();
    }
  });

  // Projects Cards vs Table toggle
  const viewBtns = document.querySelectorAll("[data-pj-view]");
  if (viewBtns.length) {
    const cardsEl = document.getElementById("pj-cards-view");
    const tableEl = document.getElementById("pj-table-view");
    const applyView = (mode) => {
      viewBtns.forEach((b) => b.classList.toggle("active", b.getAttribute("data-pj-view") === mode));
      if (cardsEl) cardsEl.classList.toggle("is-hidden", mode !== "cards");
      if (tableEl) tableEl.classList.toggle("is-hidden", mode !== "table");
      try { localStorage.setItem("rad-projects-view", mode); } catch {}
    };
    viewBtns.forEach((btn) => btn.addEventListener("click", () => applyView(btn.getAttribute("data-pj-view"))));
    let saved = "table";
    try { saved = localStorage.getItem("rad-projects-view") || "table"; } catch {}
    applyView(saved === "cards" ? "cards" : "table");
  }

  // Integration Hub code snippet tabs
  document.querySelectorAll("[data-code-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const group = btn.closest("[data-code-group]") || document;
      const key = btn.getAttribute("data-code-tab");
      group.querySelectorAll("[data-code-tab]").forEach((b) => b.classList.toggle("active", b === btn));
      group.querySelectorAll("[data-code-pane]").forEach((p) => p.classList.toggle("active", p.getAttribute("data-code-pane") === key));
    });
  });

  // Source & Catalog Allowed Tables Search, Filter, Bulk Actions & Compact JSON Save
  const catForm = document.getElementById("pj-permissions-form");
  const catTbody = document.getElementById("pj-cat-tbody");
  const catSearch = document.getElementById("pj-cat-search");
  const catType = document.getElementById("pj-cat-type");
  const catStats = document.getElementById("pj-cat-stats");
  const catVisCount = document.getElementById("pj-cat-visible-count");
  const catNoMatch = document.getElementById("pj-cat-no-match");
  let catStatusFilter = "all";

  const updateCatCounts = () => {
    if (!catTbody) return;
    const rows = Array.from(catTbody.querySelectorAll(".pj-cat-row"));
    const allowedCount = rows.filter((r) => r.querySelector(".pj-cat-allow-cb")?.checked).length;
    const visibleCount = rows.filter((r) => r.style.display !== "none").length;
    if (catStats) catStats.textContent = `${allowedCount} allowed / ${rows.length} total`;
    if (catVisCount) catVisCount.textContent = `Showing ${visibleCount} of ${rows.length}`;
    if (catNoMatch) catNoMatch.classList.toggle("is-hidden", rows.length === 0 || visibleCount > 0);
  };

  const applyCatFilter = () => {
    if (!catTbody) return;
    const q = (catSearch?.value || "").trim().toLowerCase();
    const typeVal = catType?.value || "all";
    catTbody.querySelectorAll(".pj-cat-row").forEach((row) => {
      const hay = row.getAttribute("data-cat-search") || "";
      const rType = row.getAttribute("data-cat-type") || "";
      const checked = Boolean(row.querySelector(".pj-cat-allow-cb")?.checked);
      const qOk = !q || hay.includes(q);
      const tOk = typeVal === "all" || rType === typeVal;
      const isUdb = row.getAttribute("data-cat-udb") === "1";
      const sOk =
        catStatusFilter === "all" ||
        (catStatusFilter === "udb" && isUdb) ||
        (catStatusFilter === "allowed" && checked) ||
        (catStatusFilter === "denied" && !checked);
      row.style.display = qOk && tOk && sOk ? "" : "none";
    });
    updateCatCounts();
  };

  if (catTbody) {
    catSearch?.addEventListener("input", applyCatFilter);
    catType?.addEventListener("change", applyCatFilter);
    catTbody.addEventListener("change", (e) => {
      if (e.target.classList?.contains("pj-cat-allow-cb")) {
        if (catStatusFilter !== "all") applyCatFilter();
        else updateCatCounts();
      }
    });
    document.querySelectorAll("[data-cat-status]").forEach((btn) => {
      btn.addEventListener("click", () => {
        catStatusFilter = btn.getAttribute("data-cat-status") || "all";
        document.querySelectorAll("[data-cat-status]").forEach((x) => x.classList.toggle("active", x === btn));
        applyCatFilter();
      });
    });
    document.getElementById("pj-allow-visible")?.addEventListener("click", () => {
      catTbody.querySelectorAll(".pj-cat-row").forEach((r) => {
        if (r.style.display !== "none") {
          const cb = r.querySelector(".pj-cat-allow-cb");
          if (cb) cb.checked = true;
        }
      });
      applyCatFilter();
    });
    document.getElementById("pj-clear-visible")?.addEventListener("click", () => {
      catTbody.querySelectorAll(".pj-cat-row").forEach((r) => {
        if (r.style.display !== "none") {
          const cb = r.querySelector(".pj-cat-allow-cb");
          if (cb) cb.checked = false;
        }
      });
      applyCatFilter();
    });
    document.getElementById("pj-allow-all")?.addEventListener("click", () => {
      catTbody.querySelectorAll(".pj-cat-allow-cb").forEach((cb) => (cb.checked = true));
      applyCatFilter();
    });
    document.getElementById("pj-allow-none")?.addEventListener("click", () => {
      catTbody.querySelectorAll(".pj-cat-allow-cb").forEach((cb) => (cb.checked = false));
      applyCatFilter();
    });
    updateCatCounts();
  }

  // Serialize permissions into one compact JSON field so saving 449+ tables never hits form-field limits
  catForm?.addEventListener("submit", () => {
    const jsonIn = document.getElementById("pj-permissions-json");
    if (!jsonIn || !catTbody) return;
    const rows = Array.from(catTbody.querySelectorAll(".pj-cat-row"));
    const entries = rows.map((r) => ({
      schema_name: r.querySelector('input[name="all_schemas"]')?.value || "",
      table_name: r.querySelector('input[name="all_tables"]')?.value || "",
      is_allowed: Boolean(r.querySelector(".pj-cat-allow-cb")?.checked),
      blocked_columns: r.querySelector(".pj-cat-blocked-in")?.value || "",
    }));
    jsonIn.value = JSON.stringify(entries);
    catTbody.querySelectorAll("input").forEach((inp) => (inp.disabled = true));
  });

  // ── Access Policy Tab: Trust Mode cards + Table Chips + Live HMAC Generator ──
  const trustCards = document.querySelectorAll("[data-trust-card]");
  const hmacSection = document.getElementById("pjp-hmac-section");
  if (trustCards.length) {
    const syncTrust = (mode) => {
      trustCards.forEach((c) => {
        const active = c.getAttribute("data-trust-card") === mode;
        c.classList.toggle("active", active);
        const inp = c.querySelector("input[type='radio']");
        if (inp) inp.checked = active;
      });
      if (hmacSection) hmacSection.classList.toggle("is-hidden", mode !== "signed_hmac");
    };
    trustCards.forEach((card) => card.addEventListener("click", () => syncTrust(card.getAttribute("data-trust-card"))));
  }

  // Clickable table chips for Role Policies
  const chipWrap = document.getElementById("pjp-role-chips");
  const roleTablesInput = document.getElementById("pjp-role-tables-input");
  if (chipWrap && roleTablesInput) {
    const syncChips = () => {
      const picked = Array.from(chipWrap.querySelectorAll(".pjp-tchip.selected")).map((c) => c.getAttribute("data-table"));
      roleTablesInput.value = picked.join(", ");
    };
    chipWrap.addEventListener("click", (e) => {
      const chip = e.target.closest(".pjp-tchip");
      if (!chip) return;
      chip.classList.toggle("selected");
      syncChips();
    });
  }

  // Offline Web Crypto HMAC Header Generator inside Access Policy
  const hmacGenBtn = document.getElementById("pjp-hmac-gen-btn");
  if (hmacGenBtn) {
    hmacGenBtn.addEventListener("click", async () => {
      const sec = (document.getElementById("pjp-hmac-test-secret")?.value || "").trim();
      const uid = (document.getElementById("pjp-hmac-test-uid")?.value || "user-42").trim();
      const role = (document.getElementById("pjp-hmac-test-role")?.value || "viewer").trim().toLowerCase();
      const out = document.getElementById("pjp-hmac-test-out");
      if (!out) return;
      if (!sec) {
        out.textContent = "Enter a signing secret above to preview signed X-RAD-User-* headers.";
        return;
      }
      const ts = Math.floor(Date.now() / 1000).toString();
      const nonce = Array.from(crypto.getRandomValues(new Uint8Array(8))).map((b) => b.toString(16).padStart(2, "0")).join("");
      const canonical = `${ts}.${nonce}.${uid}.${role}`;
      const enc = new TextEncoder();
      const key = await crypto.subtle.importKey("raw", enc.encode(sec), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
      const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(canonical));
      const sig = Array.from(new Uint8Array(sigBuf)).map((b) => b.toString(16).padStart(2, "0")).join("");
      out.textContent =
        `X-RAD-User-Id: ${uid}\nX-RAD-User-Role: ${role}\nX-RAD-User-Timestamp: ${ts}\nX-RAD-User-Nonce: ${nonce}\nX-RAD-User-Signature: ${sig}`;
    });
  }

  // ── AI Model Tab: 2-Step Provider Card Wizard (matching ai_providers.html) ──
  const aiWizard = document.getElementById("pja-wizard-root");
  const aiPresetsEl = document.getElementById("rad-ai-presets-data");
  let aiPresetsData = window.__RAD_AI_PRESETS || null;
  if (!aiPresetsData && aiPresetsEl) {
    try { aiPresetsData = JSON.parse(aiPresetsEl.textContent || "{}"); } catch { aiPresetsData = {}; }
  }
  if (aiWizard && aiPresetsData) {
    const presets = aiPresetsData;
    const modelsUrl = aiWizard.getAttribute("data-models-url");
    const csrf = aiWizard.getAttribute("data-csrf") || getCookie("csrftoken");
    const modeInheritBtn = document.getElementById("pja-mode-inherit");
    const modeCustomBtn = document.getElementById("pja-mode-custom");
    const modeInput = document.getElementById("pja-inherit-input");
    const inheritBox = document.getElementById("pja-inherit-panel");
    const customBox = document.getElementById("pja-custom-panel");
    const step1El = document.getElementById("pja-step-1");
    const step2El = document.getElementById("pja-step-2");
    const st1 = document.getElementById("pja-stepper-1");
    const st2 = document.getElementById("pja-stepper-2");
    const stLine = document.getElementById("pja-stepper-line");
    const provInput = document.getElementById("pja-provider-input");
    const cfgTitle = document.getElementById("pja-cfg-title");
    const modelSel = document.getElementById("pja-model-select");
    const modelInp = document.getElementById("pja-model-input");
    const baseInp = document.getElementById("pja-base-url");
    const refInp = document.getElementById("pja-secret-ref");
    const keyInp = document.getElementById("pja-api-key");
    const refreshBtn = document.getElementById("pja-refresh-models");
    const modelsBadge = document.getElementById("pja-models-badge");
    const modelsNote = document.getElementById("pja-models-note");

    const setMode = (inherit) => {
      if (modeInput) modeInput.value = inherit ? "1" : "0";
      if (modeInheritBtn) modeInheritBtn.classList.toggle("active", inherit);
      if (modeCustomBtn) modeCustomBtn.classList.toggle("active", !inherit);
      if (inheritBox) inheritBox.classList.toggle("is-hidden", !inherit);
      if (customBox) customBox.classList.toggle("is-hidden", inherit);
    };
    if (modeInheritBtn) modeInheritBtn.addEventListener("click", () => setMode(true));
    if (modeCustomBtn) modeCustomBtn.addEventListener("click", () => setMode(false));
    document.getElementById("pja-switch-custom-btn")?.addEventListener("click", () => {
      setMode(false);
      goStep(1);
    });

    const goStep = (n) => {
      if (step1El) step1El.classList.toggle("is-hidden", n !== 1);
      if (step2El) step2El.classList.toggle("is-hidden", n !== 2);
      if (st1) { st1.classList.toggle("active", n === 1); st1.classList.toggle("done", n === 2); }
      if (st2) st2.classList.toggle("active", n === 2);
      if (stLine) stLine.classList.toggle("done", n === 2);
    };

    const populateModels = (list, currentVal) => {
      if (!modelSel || !modelInp) return;
      const items = Array.isArray(list) && list.length ? list : [currentVal || "custom"];
      modelSel.innerHTML = items.map((m) => `<option value="${escHtml(m)}">${escHtml(m)}</option>`).join("")
        + `<option value="__custom__">Custom model ID…</option>`;
      if (currentVal && items.includes(currentVal)) {
        modelSel.value = currentVal;
        modelInp.style.display = "none";
        modelInp.value = currentVal;
      } else if (currentVal) {
        modelSel.value = "__custom__";
        modelInp.style.display = "block";
        modelInp.value = currentVal;
      } else {
        modelSel.value = items[0];
        modelInp.style.display = "none";
        modelInp.value = items[0];
      }
    };

    if (modelSel && modelInp) {
      modelSel.addEventListener("change", () => {
        if (modelSel.value === "__custom__") {
          modelInp.style.display = "block";
          modelInp.focus();
        } else {
          modelInp.style.display = "none";
          modelInp.value = modelSel.value;
        }
      });
    }

    const pickProvider = (pid) => {
      const p = presets[pid];
      if (!p) return;
      aiWizard.querySelectorAll("[data-pja-pick]").forEach((c) => c.classList.toggle("selected", c.getAttribute("data-pja-pick") === pid));
      if (provInput) provInput.value = pid;
      if (cfgTitle) cfgTitle.textContent = `Configure ${p.label || pid}`;
      if (baseInp) baseInp.value = p.default_base_url || "";
      if (refInp) refInp.value = p.default_env_var ? `env://${p.default_env_var}` : "none://";
      populateModels(p.available_models || [p.default_model], p.default_model || "");
    };

    aiWizard.querySelectorAll("[data-pja-pick]").forEach((card) => {
      card.addEventListener("click", () => pickProvider(card.getAttribute("data-pja-pick")));
    });
    document.getElementById("pja-continue-btn")?.addEventListener("click", () => goStep(2));
    document.getElementById("pja-back-btn")?.addEventListener("click", () => goStep(1));
    document.getElementById("pja-edit-btn")?.addEventListener("click", () => {
      setMode(false);
      goStep(2);
      step2El?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
    st1?.addEventListener("click", () => goStep(1));
    st2?.addEventListener("click", () => goStep(2));

    // Seed dropdown on initial load
    const initPid = provInput?.value || "builtin";
    const initPreset = presets[initPid] || {};
    populateModels(initPreset.available_models || [modelInp?.value || ""], modelInp?.value || initPreset.default_model || "");

    // Live Refresh Models
    refreshBtn?.addEventListener("click", async () => {
      refreshBtn.disabled = true;
      if (modelsNote) modelsNote.textContent = "Fetching live models…";
      try {
        const resp = await fetch(modelsUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
          body: JSON.stringify({
            provider: provInput?.value || "builtin",
            base_url: baseInp?.value || "",
            api_key: keyInp?.value || "",
          }),
        });
        const data = await resp.json();
        populateModels(data.models || [], modelInp?.value || "");
        if (modelsBadge) modelsBadge.textContent = data.source || "preset";
        if (modelsNote) modelsNote.textContent = data.message || `Loaded ${(data.models || []).length} model(s).`;
      } catch (err) {
        if (modelsNote) modelsNote.textContent = `Could not refresh models: ${err.message}`;
      } finally {
        refreshBtn.disabled = false;
      }
    });
  }

  // Interactive Architecture Flow Diagram (Integration Hub)
  const diagRoot = document.getElementById("ih-interactive-diagram");
  if (diagRoot) {
    const stepsData = {
      "1": {
        owner: "Customer Environment",
        title: "Step 1 · Existing Application Chat UI",
        desc: "Your web or mobile frontend stays 100% unchanged. When an end user asks a question, the UI sends a normal request to your own application backend — never directly to RAD-SDB.",
        security: "No RAD API key or DB credential ever touches the browser or mobile app.",
        sample: `// Browser / Mobile -> Your Backend\nfetch("/api/assistant/ask", {\n  method: "POST",\n  body: JSON.stringify({ message: "Show total sales" })\n});`
      },
      "2": {
        owner: "Customer Backend",
        title: "Step 2 · Authenticated Backend Call",
        desc: "Your backend verifies the logged-in user, reads RAD_PROJECT_API_KEY from server environment variables, and calls RAD-SDB over HTTPS. Optional signed_hmac headers prove user identity and role.",
        security: "Server-to-server secret only. Supports HMAC signing + replay nonce protection.",
        sample: `POST /v1/chat/completions\nAuthorization: Bearer rad_pk_********\nContent-Type: application/json\n\n{ "messages": [{ "role": "user", "content": "..." }] }`
      },
      "3": {
        owner: "RAD-SDB Server",
        title: "Step 3 · API Key & Project Resolution",
        desc: "RAD-SDB hashes the bearer token with HMAC-SHA256, verifies expiry/revocation/scope, applies per-key/project rate limits, and resolves the owning Project from the database record.",
        security: "Caller-supplied project_id, source_id, or model overrides are strictly ignored.",
        sample: `key_hash = HMAC-SHA256(pepper, bearer_token)\nproject  = resolve_project(key_hash)\nassert project.status == "active"\nrate_limit.enforce(key_id, project_id)`
      },
      "4": {
        owner: "RAD-SDB Guarded Engine",
        title: "Step 4 · Catalog Pruning, AI & SQLGlot AST Guard",
        desc: "Loads only the project's active snapshot and allowlisted tables, strips blocked columns before prompting AI, then validates generated SQL with SQLGlot AST (read-only SELECT only, zero DDL/DML).",
        security: "Deterministic server-side allowlist — fail-closed on empty policy or parse errors.",
        sample: `✓ single_statement\n✓ read_only_root (no DDL/DML)\n✓ project_table_allowlist_passed\n✓ project_column_policy_passed`
      },
      "5": {
        owner: "Read-Only Database",
        title: "Step 5 · Bounded Read-Only Execution & Response",
        desc: "Executes the validated query through a dedicated read-only DB session with timeout and row caps, logs non-secret telemetry (request_id, latency, status), and returns safe JSON or SSE.",
        security: "Zero API keys, passwords, prompts, or raw query rows written to request logs.",
        sample: `HTTP 200 OK · X-Request-Id: req_...\n{\n  "object": "chat.completion",\n  "choices": [{ "message": { "role": "assistant", "content": "..." } }]\n}`
      }
    };
    const btns = Array.from(diagRoot.querySelectorAll("[data-ih-step]"));
    const ownerEl = document.getElementById("ih-ins-owner");
    const titleEl = document.getElementById("ih-ins-title");
    const descEl = document.getElementById("ih-ins-desc");
    const secEl = document.getElementById("ih-ins-sec");
    const codeEl = document.getElementById("ih-ins-code");
    const prevBtn = document.getElementById("ih-step-prev");
    const nextBtn = document.getElementById("ih-step-next");
    const autoBtn = document.getElementById("ih-step-auto");
    let current = 1;
    let timer = null;

    const showStep = (n) => {
      current = ((n - 1 + 5) % 5) + 1;
      const d = stepsData[String(current)];
      if (!d) return;
      btns.forEach((b) => b.classList.toggle("active", b.getAttribute("data-ih-step") === String(current)));
      if (ownerEl) ownerEl.textContent = d.owner;
      if (titleEl) titleEl.textContent = d.title;
      if (descEl) descEl.textContent = d.desc;
      if (secEl) secEl.textContent = "✓ " + d.security;
      if (codeEl) codeEl.textContent = d.sample;
    };

    btns.forEach((b) => b.addEventListener("click", () => {
      if (timer) { clearInterval(timer); timer = null; if (autoBtn) autoBtn.textContent = "Auto-Walk"; }
      showStep(Number(b.getAttribute("data-ih-step")));
    }));
    if (prevBtn) prevBtn.addEventListener("click", () => showStep(current - 1));
    if (nextBtn) nextBtn.addEventListener("click", () => showStep(current + 1));
    if (autoBtn) autoBtn.addEventListener("click", () => {
      if (timer) { clearInterval(timer); timer = null; autoBtn.textContent = "Auto-Walk"; }
      else { autoBtn.textContent = "Pause Walk"; timer = setInterval(() => showStep(current + 1), 2600); }
    });
    showStep(1);
  }

  // ── Interactive AI Chat-Style Project Workspace Chat UI (matching chat.html) ──
  const chatRoot = document.getElementById("pj-chat-root");
  if (chatRoot) {
    const sendUrl = chatRoot.getAttribute("data-send-url");
    const historyUrl = chatRoot.getAttribute("data-history-url");
    const clearUrl = chatRoot.getAttribute("data-clear-url");
    const layoutEl = document.getElementById("pjc-layout");
    const logEl = document.getElementById("pj-chat-log");
    const inputEl = document.getElementById("pj-chat-input");
    const sendBtn = document.getElementById("pj-chat-send");
    const clearBtn = document.getElementById("pj-chat-clear");
    const toggleSideBtn = document.getElementById("pjc-toggle-side");
    const closeSideBtn = document.getElementById("pjc-close-side");
    const roleEl = document.getElementById("pj-chat-role");
    const turnsCountEl = document.getElementById("pjc-turns-count");
    const cfgMaxRows = document.getElementById("pjc-cfg-max-rows");
    const cfgMaxTables = document.getElementById("pjc-cfg-max-tables");
    const cfgShowSql = document.getElementById("pjc-cfg-show-sql");
    const cfgShowPipe = document.getElementById("pjc-cfg-show-pipeline");
    const cfgExpandPipe = document.getElementById("pjc-cfg-expand-pipeline");
    const statIn = document.getElementById("pjc-stat-in");
    const statOut = document.getElementById("pjc-stat-out");
    const statRate = document.getElementById("pjc-stat-rate");
    const statAvg = document.getElementById("pjc-stat-avg");
    const statLast = document.getElementById("pjc-stat-last");
    const statSaved = document.getElementById("pjc-stat-saved");
    const welcomeTemplate = logEl ? logEl.innerHTML : "";
    const csrf = chatRoot.getAttribute("data-csrf") || getCookie("csrftoken");

    let turnCount = 0;
    let totalIn = 0;
    let totalOut = 0;
    let totalMs = 0;

    const updateTelemetry = (d) => {
      turnCount += 1;
      totalIn += Number(d.input_tokens || 0);
      totalOut += Number(d.output_tokens || 0);
      const ms = Number(d.duration_ms || 0);
      totalMs += ms;
      if (turnsCountEl) turnsCountEl.textContent = String(turnCount);
      if (statIn) statIn.textContent = String(totalIn);
      if (statOut) statOut.textContent = String(totalOut);
      if (statRate) statRate.textContent = `${Number(d.tokens_per_sec || 0).toFixed(1)} tok/s`;
      if (statAvg) statAvg.textContent = `${Math.round(totalMs / turnCount)} ms`;
      if (statLast) statLast.textContent = `${Math.round(ms)} ms`;
      if (statSaved) statSaved.textContent = `${Number(d.tokens_saved_pct || 0).toFixed(0)}%`;
    };

    const scrollBottom = () => { if (logEl) logEl.scrollTop = logEl.scrollHeight; };

    toggleSideBtn?.addEventListener("click", () => layoutEl?.classList.toggle("side-closed"));
    closeSideBtn?.addEventListener("click", () => layoutEl?.classList.add("side-closed"));

    logEl.addEventListener("click", (e) => {
      const tabBtn = e.target.closest("[data-pjc-tab]");
      if (!tabBtn) return;
      const card = tabBtn.closest(".pjc-resp-card");
      if (!card) return;
      const key = tabBtn.getAttribute("data-pjc-tab");
      card.querySelectorAll("[data-pjc-tab]").forEach((b) => b.classList.toggle("active", b === tabBtn));
      card.querySelectorAll("[data-pjc-pane]").forEach((p) => p.classList.toggle("active", p.getAttribute("data-pjc-pane") === key));
    });

    const buildSvgChart = (cols, rows) => {
      if (!cols.length || !rows.length) return `<div class="muted" style="font-size:12px;">No data to plot.</div>`;
      const labelCol = cols.find((c) => rows.some((r) => typeof r[c] === "string" && isNaN(Number(r[c])))) || cols[0];
      const numCol = cols.find((c) => c !== labelCol && rows.every((r) => r[c] === null || r[c] === "" || !isNaN(Number(r[c]))));
      if (!numCol) return `<div class="muted" style="font-size:12px;">No numeric column available for chart preview.</div>`;
      const pts = rows.slice(0, 12).map((r) => ({ label: String(r[labelCol] ?? ""), val: Number(r[numCol] || 0) }));
      const maxV = Math.max(1, ...pts.map((p) => Math.abs(p.val)));
      const barW = 46; const gap = 14; const chartH = 150;
      const svgW = Math.max(360, pts.length * (barW + gap) + 32);
      const bars = pts.map((p, idx) => {
        const h = Math.max(4, Math.round((Math.abs(p.val) / maxV) * (chartH - 36)));
        const x = 20 + idx * (barW + gap);
        const y = chartH - 22 - h;
        const lbl = p.label.length > 8 ? p.label.slice(0, 7) + "…" : p.label;
        return `<g>
          <rect x="${x}" y="${y}" width="${barW}" height="${h}" rx="5" fill="#2563eb" opacity="0.88"><title>${escHtml(p.label)}: ${escHtml(p.val)}</title></rect>
          <text x="${x + barW / 2}" y="${y - 4}" text-anchor="middle" font-size="10" fill="#475569">${escHtml(p.val)}</text>
          <text x="${x + barW / 2}" y="${chartH - 6}" text-anchor="middle" font-size="10" fill="#64748b">${escHtml(lbl)}</text>
        </g>`;
      }).join("");
      return `<div class="pjc-chart-box"><div class="pj-meta-k" style="margin-bottom:6px;">${escHtml(numCol)} by ${escHtml(labelCol)} (top ${pts.length})</div><svg width="${svgW}" height="${chartH}" viewBox="0 0 ${svgW} ${chartH}" role="img">${bars}</svg></div>`;
    };

    const buildStructure = (data, cols, rows) => {
      const struct = data.structured_output || {};
      const kind = struct.kind || (rows.length ? "table" : "summary");
      const colItems = cols.map((c) => `<div class="pjc-trace-item"><div class="pj-meta-k">Column</div><div class="mono" style="margin-top:2px;">${escHtml(c)}</div></div>`).join("");
      return `<div class="pjc-struct-grid">
        <div class="pjc-trace-item"><div class="pj-meta-k">Output Kind</div><div class="mono" style="margin-top:2px;">${escHtml(kind)}</div></div>
        <div class="pjc-trace-item"><div class="pj-meta-k">Rows Returned</div><div class="mono" style="margin-top:2px;">${escHtml(data.row_count ?? rows.length)}</div></div>
        ${colItems}
      </div>`;
    };

    const appendUserCard = (text) => {
      logEl.querySelector(".pjc-welcome")?.remove();
      const div = document.createElement("div");
      div.className = "pjc-user-card";
      div.innerHTML = `<span class="pjc-user-avatar"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg></span><span>${escHtml(text)}</span>`;
      logEl.appendChild(div);
      scrollBottom();
    };

    const appendPending = () => {
      const div = document.createElement("div");
      div.className = "pjc-bot-turn";
      div.innerHTML = `<div class="pjc-pipe" style="padding:10px 14px;"><span class="pjc-loading-dots"><span></span><span></span><span></span> Running against active snapshot &amp; SQL guard…</span></div>`;
      logEl.appendChild(div);
      scrollBottom();
      return div;
    };

    const renderBotTurn = (el, question, data) => {
      const tid = "pjc_" + Math.random().toString(36).slice(2, 9);
      if (!data.ok) {
        el.innerHTML = `<div class="pjc-resp-card is-err"><div class="pjc-resp-strip"><span class="pjc-strip-badge">✕ Query Blocked / Error</span><span class="pjc-strip-meta">${escHtml(data.request_id || "")}</span></div><div class="pjc-resp-body" style="color:var(--z-err,#b91c1c);font-size:13px;">${escHtml(data.error || "Unknown error")}</div></div>`;
        scrollBottom();
        return;
      }
      const cols = Array.isArray(data.columns) ? data.columns : [];
      const rows = Array.isArray(data.rows) ? data.rows : [];
      const steps = Array.isArray(data.reasoning_steps) ? data.reasoning_steps : [];
      const astChecks = Array.isArray(data.ast_checks) ? data.ast_checks : [];
      const normQ = data.normalized_question || question;
      const showPipe = cfgShowPipe ? cfgShowPipe.checked : true;
      const expandPipe = cfgExpandPipe ? cfgExpandPipe.checked : false;
      const showSql = cfgShowSql ? cfgShowSql.checked : true;
      const roleChip = data.simulate_role ? `<span class="pjc-strip-chip">role: ${escHtml(data.simulate_role)}</span>` : "";

      const tableHtml = cols.length && rows.length
        ? `<div class="pj-chat-table-wrap"><table class="pj-chat-table"><thead><tr>${cols.map((c) => `<th>${escHtml(c)}</th>`).join("")}</tr></thead><tbody>${rows.slice(0, 50).map((r) => `<tr>${cols.map((c) => `<td>${escHtml(r[c])}</td>`).join("")}</tr>`).join("")}</tbody></table></div><div class="pj-sub-note">Showing ${Math.min(rows.length, 50)} of ${escHtml(data.row_count ?? rows.length)} row(s).</div>`
        : `<div class="muted" style="font-size:12px;">No tabular rows returned.</div>`;

      const chartHtml = buildSvgChart(cols, rows);
      const structHtml = buildStructure(data, cols, rows);
      const sqlHtml = !showSql
        ? `<div class="pj-notice">SQL panel hidden by your Settings toggle.</div>`
        : data.sql_preview
          ? `<div style="display:flex;justify-content:flex-end;margin-bottom:6px;"><button type="button" class="pj-copy-btn" data-copy-target="${tid}_sql">Copy SQL</button></div><pre id="${tid}_sql" class="ih-pre">${escHtml(data.sql_preview)}</pre>`
          : `<div class="pj-notice is-warn">SQL preview is hidden because <code>expose_sql</code> is disabled in <strong>Access Policy</strong>.</div>`;

      const stepsHtml = steps.length
        ? `<ul class="ev-list">${steps.map((s) => `<li>${escHtml(s)}</li>`).join("")}</ul>`
        : `<div class="muted">No detailed steps emitted.</div>`;

      const pipeHtml = showPipe ? `
        <details class="pjc-pipe"${expandPipe ? " open" : ""}>
          <summary>
            <span class="pjc-pipe-left"><span class="pjc-pipe-ok">✓</span><span>Pipeline completed · ${data.validation_valid === true ? "SQLGlot AST Valid" : "Checked"} · <strong>${escHtml(data.row_count ?? 0)} row(s)</strong></span></span>
            <span class="mono muted">${escHtml(data.duration_ms ?? 0)}ms</span>
          </summary>
          <div class="pjc-pipe-body">${stepsHtml}</div>
        </details>` : "";

      el.innerHTML = `${pipeHtml}
        <div class="pjc-resp-card">
          <div class="pjc-resp-strip">
            <div class="pjc-resp-strip-left">
              <span class="pjc-strip-badge">✓ Verified Read-Only Answer</span>
              <span class="pjc-strip-chip mono">${escHtml(data.provider_used || "builtin")}${data.model_used ? " / " + escHtml(data.model_used) : ""}</span>
              ${roleChip}
            </div>
            <span class="pjc-strip-meta">${escHtml(data.duration_ms ?? 0)}ms · ${escHtml(data.row_count ?? 0)} row(s) · snap:${escHtml((data.pinned_snapshot_id || "").slice(0, 10))}</span>
          </div>
          <div class="pjc-resp-body">
            <div class="pjc-q-row">
              <div class="pjc-q-left">
                <span class="pjc-q-badge">Q</span>
                <div><div class="pjc-q-lbl">Normalized Question</div><div class="pjc-q-text">${escHtml(normQ)}</div></div>
              </div>
              <button type="button" class="pj-copy-btn" data-copy-target="${tid}_ans">Copy Answer</button>
            </div>
            <div class="pjc-tabs">
              <button type="button" class="pjc-tab-btn active" data-pjc-tab="resp">Response</button>
              <button type="button" class="pjc-tab-btn" data-pjc-tab="table">Table (${rows.length})</button>
              <button type="button" class="pjc-tab-btn" data-pjc-tab="struct">Structure</button>
              <button type="button" class="pjc-tab-btn" data-pjc-tab="chart">Chart</button>
              <button type="button" class="pjc-tab-btn" data-pjc-tab="sql">SQL</button>
              <button type="button" class="pjc-tab-btn" data-pjc-tab="trace">Trace</button>
            </div>
            <div class="pjc-tab-pane active" data-pjc-pane="resp"><div class="pjc-summary-lead"><span class="pjc-summary-check">✓</span><div id="${tid}_ans">${escHtml(data.answer || "Completed.")}</div></div></div>
            <div class="pjc-tab-pane" data-pjc-pane="table">${tableHtml}</div>
            <div class="pjc-tab-pane" data-pjc-pane="struct">${structHtml}</div>
            <div class="pjc-tab-pane" data-pjc-pane="chart">${chartHtml}</div>
            <div class="pjc-tab-pane" data-pjc-pane="sql">${sqlHtml}</div>
            <div class="pjc-tab-pane" data-pjc-pane="trace">
              <div class="pjc-trace-grid">
                <div class="pjc-trace-item"><div class="pj-meta-k">Request ID</div><div class="mono" style="margin-top:2px;">${escHtml(data.request_id || "—")}</div></div>
                <div class="pjc-trace-item"><div class="pj-meta-k">Snapshot ID</div><div class="mono" style="margin-top:2px;">${escHtml((data.pinned_snapshot_id || "—").slice(0, 16))}</div></div>
                <div class="pjc-trace-item"><div class="pj-meta-k">Tables Sent</div><div class="mono" style="margin-top:2px;">${escHtml(data.tables_sent_to_ai ?? 0)} / ${escHtml(data.tables_in_snapshot ?? 0)}</div></div>
                <div class="pjc-trace-item"><div class="pj-meta-k">Tokens Saved</div><div class="mono" style="margin-top:2px;">${escHtml(data.tokens_saved_pct ?? 0)}%</div></div>
              </div>
              ${astChecks.length ? `<div style="margin-top:8px;display:flex;gap:5px;flex-wrap:wrap;">${astChecks.map((c) => `<span class="pj-pill is-ok">${escHtml(c)}</span>`).join("")}</div>` : ""}
              <div style="margin-top:8px;">${stepsHtml}</div>
            </div>
          </div>
        </div>`;
      scrollBottom();
    };

    const sendMessage = async (forcedText) => {
      const text = (forcedText !== undefined ? forcedText : inputEl.value).trim();
      if (!text) return;
      inputEl.value = "";
      syncSend();
      appendUserCard(text);
      const pending = appendPending();
      sendBtn.disabled = true;
      try {
        const resp = await fetch(sendUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
          body: JSON.stringify({
            question: text,
            simulate_role: roleEl ? roleEl.value : "",
            max_rows: cfgMaxRows ? Number(cfgMaxRows.value || 200) : null,
            max_context_tables: cfgMaxTables ? Number(cfgMaxTables.value || 8) : null,
          }),
        });
        const data = await resp.json();
        renderBotTurn(pending, text, data);
        if (data.ok) updateTelemetry(data);
      } catch (err) {
        pending.innerHTML = `<div class="pjc-resp-card is-err"><div class="pjc-resp-body" style="color:var(--z-err,#b91c1c);">Network error: ${escHtml(err.message)}</div></div>`;
      } finally {
        syncSend();
        inputEl.focus();
      }
    };

    const syncSend = () => {
      if (!sendBtn || !inputEl) return;
      sendBtn.disabled = inputEl.disabled || !inputEl.value.trim();
      inputEl.style.height = "auto";
      inputEl.style.height = Math.min(inputEl.scrollHeight, 120) + "px";
    };
    inputEl?.addEventListener("input", syncSend);
    syncSend();

    sendBtn.addEventListener("click", () => sendMessage());
    inputEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); if (!sendBtn.disabled) sendMessage(); }
    });
    logEl.addEventListener("click", (e) => {
      const chip = e.target.closest("[data-pj-prompt]");
      if (chip) sendMessage(chip.getAttribute("data-pj-prompt") || "");
    });
    clearBtn?.addEventListener("click", async () => {
      try { await fetch(clearUrl, { method: "POST", headers: { "X-CSRFToken": csrf } }); } catch {}
      logEl.innerHTML = welcomeTemplate;
      turnCount = 0; totalIn = 0; totalOut = 0; totalMs = 0;
      if (turnsCountEl) turnsCountEl.textContent = "0";
      if (statIn) statIn.textContent = "0";
      if (statOut) statOut.textContent = "0";
      if (statRate) statRate.textContent = "0 tok/s";
      if (statAvg) statAvg.textContent = "0 ms";
      if (statLast) statLast.textContent = "—";
      if (statSaved) statSaved.textContent = "—";
    });

    // Hydrate persisted chat history on page load so conversations survive refreshes & restarts
    if (historyUrl) {
      fetch(historyUrl)
        .then((r) => (r.ok ? r.json() : { turns: [] }))
        .then((payload) => {
          const turns = Array.isArray(payload.turns) ? payload.turns : [];
          if (!turns.length) return;
          turns.forEach((t) => {
            appendUserCard(t.question || "");
            const botEl = document.createElement("div");
            botEl.className = "pjc-bot-turn";
            logEl.appendChild(botEl);
            renderBotTurn(botEl, t.question || "", t);
            updateTelemetry(t);
          });
          scrollBottom();
        })
        .catch(() => {});
    }
  }
})();
