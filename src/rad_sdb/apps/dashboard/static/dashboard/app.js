(function () {
  function escHtml(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }
  function safeLocalUrl(u) {
    const s = String(u || "#");
    return s.startsWith("/") && !s.startsWith("//") ? s : "#";
  }

  // Theme persistence (dark default matching ui-design-spec.md)
  const root = document.documentElement;
  const savedTheme = localStorage.getItem("udb-theme");
  if (savedTheme === "light") root.setAttribute("data-theme", "light");

  const themeBtn = document.getElementById("theme-toggle");
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      if (next === "light") root.setAttribute("data-theme", "light");
      else root.removeAttribute("data-theme");
      localStorage.setItem("udb-theme", next);
      window.dispatchEvent(new CustomEvent("udb-theme-changed", { detail: { theme: next } }));
    });
  }

  // Modal helpers
  function openModal(id) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add("open");
    const input = el.querySelector("input");
    if (input) setTimeout(() => input.focus(), 40);
  }
  function closeModal(el) {
    if (el) el.classList.remove("open");
  }

  document.querySelectorAll("[data-open-modal]").forEach((btn) => {
    btn.addEventListener("click", () => openModal(btn.getAttribute("data-open-modal")));
  });
  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.closest(".modal-backdrop")));
  });
  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeModal(backdrop);
    });
  });

  // Command palette (Ctrl+K / Cmd+K)
  const cmdModal = document.getElementById("cmd-modal");
  const cmdInput = document.getElementById("cmd-input");
  const cmdResults = document.getElementById("cmd-results");
  let searchTimer = null;

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openModal("cmd-modal");
    } else if (e.key === "Escape") {
      document.querySelectorAll(".modal-backdrop.open").forEach(closeModal);
    }
  });

  if (cmdInput && cmdResults) {
    cmdInput.addEventListener("input", () => {
      clearTimeout(searchTimer);
      const q = cmdInput.value.trim();
      if (!q) {
        cmdResults.innerHTML = '<div class="muted" style="padding:8px 10px;">Type a table, column, or database name…</div>';
        return;
      }
      searchTimer = setTimeout(async () => {
        try {
          const resp = await fetch("/api/search/?q=" + encodeURIComponent(q));
          const data = await resp.json();
          const hits = data.hits || [];
          if (!hits.length) {
            cmdResults.innerHTML = '<div class="muted" style="padding:8px 10px;">No matching objects.</div>';
            return;
          }
          cmdResults.innerHTML = hits
            .map(
              (h) =>
                `<a class="cmd-item" href="${escHtml(safeLocalUrl(h.url))}"><span><strong class="mono">${escHtml(h.label)}</strong> <span class="muted">${escHtml(h.sub)}</span></span><span class="badge">${escHtml(h.type)}</span></a>`
            )
            .join("");
        } catch (_err) {
          cmdResults.innerHTML = '<div class="muted" style="padding:8px 10px;">Search failed.</div>';
        }
      }, 150);
    });
  }

  // Connecting state overlay (Spec §5)
  document.querySelectorAll("[data-connect-name]").forEach((link) => {
    link.addEventListener("click", (e) => {
      const overlay = document.getElementById("connect-overlay");
      const title = document.getElementById("connect-title");
      const name = link.getAttribute("data-connect-name") || "database";
      const href = link.getAttribute("href");
      if (!overlay || !href) return;
      e.preventDefault();
      if (title) title.textContent = "Connecting to " + name.toUpperCase() + "...";
      overlay.classList.add("open");
      setTimeout(() => { window.location.href = href; }, 240);
    });
  });

  // Tab switchers
  document.querySelectorAll("[data-tab-group]").forEach((group) => {
    const gid = group.getAttribute("data-tab-group");
    group.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.getAttribute("data-tab-target");
        group.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        document.querySelectorAll(`[data-tab-pane-group="${gid}"]`).forEach((p) => {
          p.classList.toggle("active", p.getAttribute("data-tab-pane") === target);
        });
      });
    });
  });

  // Copy buttons
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = document.getElementById(btn.getAttribute("data-copy-target"));
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent || "");
        const prev = btn.textContent;
        btn.textContent = "Copied";
        setTimeout(() => { btn.textContent = prev; }, 1200);
      } catch (_err) {
        btn.textContent = "Failed";
      }
    });
  });

  // DB Explorer table filter
  const tblFilter = document.getElementById("explorer-table-filter");
  if (tblFilter) {
    tblFilter.addEventListener("input", () => {
      const q = tblFilter.value.toLowerCase();
      document.querySelectorAll(".table-list-item").forEach((item) => {
        item.style.display = item.textContent.toLowerCase().includes(q) ? "flex" : "none";
      });
    });
  }
})();
