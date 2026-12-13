(() => {
  "use strict";

  const state = {
    data: null,
    strings: {},
    version: 0,
    dedupAccount: "target",
    lastSourceUserId: "",
    selectedPlaylistIds: new Set(),
    playlistsInitialized: false,
    lastLogCount: 0,
    hadBackupReady: false,
  };

  const $ = (id) => document.getElementById(id);

  const CHECK_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>`;
  const MUSIC_SVG = `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 18V5l12-2v13"></path><circle cx="6" cy="18" r="3"></circle><circle cx="18" cy="16" r="3"></circle></svg>`;

  function isSafeSpotifyImageUrl(url) {
    if (!url || typeof url !== "string") return false;
    try {
      const u = new URL(url);
      if (u.protocol !== "https:" || u.port) return false;
      const h = u.hostname.toLowerCase();
      return h === "scdn.co" || h.endsWith(".scdn.co") || h === "spotifycdn.com" || h.endsWith(".spotifycdn.com");
    } catch {
      return false;
    }
  }

  function t(key, vars = {}) {
    const str = (state.strings && state.strings[key]) || key;
    return str.replace(/\{(\w+)\}/g, (_, k) => (k in vars ? String(vars[k]) : `{${k}}`));
  }

  function toast(message, isError = false) {
    const stack = $("toast-stack");
    const el = document.createElement("div");
    el.className = "toast" + (isError ? " error" : "");
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(6px)";
      el.style.transition = "all 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, 3200);
  }

  async function api(method, path, body = null) {
    const opts = {
      method,
      headers: { "X-SpotShift-Client": "1" },
    };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  async function copyToClipboard(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast(`${t("copied_msg")} ${text.length > 42 ? text.slice(0, 42) + "..." : text}`);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(t("copied_msg"));
    }
  }

  function switchTab(tabId) {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      const active = btn.dataset.tab === tabId;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".page").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `page-${tabId}`);
    });
  }

  function applyTranslations() {
    if (!state.data) return;
    document.documentElement.lang = state.data.config.language || "en";
    document.title = t("app_title");
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.getAttribute("data-i18n");
      if (key) el.textContent = t(key);
    });
    document.querySelectorAll("[data-i18n-title]").forEach((el) => {
      const key = el.getAttribute("data-i18n-title");
      if (key) el.title = t(key);
    });

    const cidInput = $("client-id-input");
    if (cidInput) cidInput.placeholder = t("client_id_placeholder");
    const searchInput = $("playlist-search");
    if (searchInput) searchInput.placeholder = t("search_placeholder");

    const redirectUri = state.data.config.redirect_uri;
    const pill = $("guide-redirect-pill");
    if (pill) pill.textContent = redirectUri;
    $("btn-guide-copy-uri").textContent = `${t("copy_btn")} Redirect URI`;

    document.querySelectorAll("#lang-switcher .seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.lang === state.data.config.language);
    });
    applyTheme(state.data.config.theme || "neon");
  }

  function resolveTheme(theme) {
    if (theme !== "auto") return theme || "neon";
    const m = new Date().getMonth() + 1;
    if (m === 12 || m <= 2) return "winter";
    if (m >= 3 && m <= 5) return "spring";
    if (m >= 6 && m <= 8) return "summer";
    return "autumn";
  }

  function applyTheme(theme) {
    const selected = theme || "neon";
    const visual = resolveTheme(selected);
    document.documentElement.setAttribute("data-theme", visual);
    document.querySelectorAll("#theme-switcher .theme-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.themePick === selected);
    });
    SeasonFX.setTheme(visual);
  }

  // Ultra-lightweight seasonal atmospheric canvas (~26fps cap, <=34 particles, 0% CPU on Neon or hidden window)
  const SeasonFX = (() => {
    let canvas = null;
    let ctx = null;
    let currentTheme = "neon";
    let particles = [];
    let rafId = 0;
    let lastFrame = 0;
    const FRAME_MS = 38; // ~26 fps: smooth atmospheric drift, near-zero CPU/GPU

    const CONFIGS = {
      winter: { count: 34, colors: ["rgba(225,247,255,0.85)", "rgba(155,228,255,0.65)", "rgba(255,255,255,0.75)"] },
      spring: { count: 22, colors: ["rgba(255,154,214,0.75)", "rgba(255,204,234,0.7)", "rgba(255,122,198,0.6)"] },
      summer: { count: 20, colors: ["rgba(255,222,92,0.75)", "rgba(255,245,180,0.6)", "rgba(110,245,210,0.55)"] },
      autumn: { count: 20, colors: ["rgba(249,115,22,0.78)", "rgba(245,158,11,0.75)", "rgba(220,68,48,0.72)"] },
    };

    function resize() {
      if (!canvas) return;
      // 1x logical pixels (no retina multiplication) keeps GPU fill-rate minimal
      canvas.width = window.innerWidth;
      canvas.height = window.innerHeight;
    }

    function spawn(theme, randomY) {
      const cfg = CONFIGS[theme];
      const w = canvas ? canvas.width : 1200;
      const h = canvas ? canvas.height : 760;
      const color = cfg.colors[Math.floor(Math.random() * cfg.colors.length)];
      if (theme === "winter") {
        return {
          x: Math.random() * w,
          y: randomY ? Math.random() * h : -8,
          r: 1.6 + Math.random() * 2.8,
          vx: -0.25 + Math.random() * 0.5,
          vy: 0.65 + Math.random() * 1.05,
          phase: Math.random() * 6.28,
          color,
        };
      }
      if (theme === "spring") {
        return {
          x: randomY ? Math.random() * w : w * (0.2 + Math.random() * 0.85),
          y: randomY ? Math.random() * h : -12,
          r: 3.5 + Math.random() * 3.5,
          vx: -(0.5 + Math.random() * 0.7),
          vy: 0.55 + Math.random() * 0.75,
          angle: Math.random() * 6.28,
          spin: (Math.random() - 0.5) * 0.05,
          phase: Math.random() * 6.28,
          color,
        };
      }
      if (theme === "summer") {
        return {
          x: Math.random() * w,
          y: randomY ? h * (0.25 + Math.random() * 0.75) : h + 8,
          r: 1.5 + Math.random() * 2.4,
          vx: 0.35 + Math.random() * 0.55,
          vy: -(0.18 + Math.random() * 0.38),
          phase: Math.random() * 6.28,
          color,
        };
      }
      // autumn leaves
      return {
        x: randomY ? Math.random() * w : Math.random() * w,
        y: randomY ? Math.random() * h : -14,
        r: 4.5 + Math.random() * 4.2,
        vx: -0.45 + Math.random() * 0.9,
        vy: 0.7 + Math.random() * 0.9,
        angle: Math.random() * 6.28,
        spin: (Math.random() - 0.5) * 0.045,
        phase: Math.random() * 6.28,
        color,
      };
    }

    function tick(now) {
      if (!CONFIGS[currentTheme] || document.hidden) {
        rafId = 0;
        return;
      }
      rafId = requestAnimationFrame(tick);
      if (now - lastFrame < FRAME_MS) return;
      lastFrame = now;

      const w = canvas.width;
      const h = canvas.height;
      ctx.clearRect(0, 0, w, h);

      for (let i = 0; i < particles.length; i++) {
        const p = particles[i];
        p.phase += 0.025;
        p.x += p.vx + Math.sin(p.phase) * (currentTheme === "summer" ? 0.35 : 0.45);
        p.y += p.vy;

        ctx.fillStyle = p.color;
        if (currentTheme === "winter") {
          ctx.beginPath();
          ctx.arc(p.x, p.y, p.r, 0, 6.283);
          ctx.fill();
        } else if (currentTheme === "summer") {
          const glowAlpha = 0.45 + 0.55 * Math.sin(p.phase * 1.4);
          ctx.globalAlpha = glowAlpha;
          ctx.beginPath();
          ctx.arc(p.x, p.y, p.r, 0, 6.283);
          ctx.fill();
          ctx.globalAlpha = 1;
        } else {
          // Spring petal or Autumn leaf (lightweight rotated ellipse)
          p.angle += p.spin;
          ctx.save();
          ctx.translate(p.x, p.y);
          ctx.rotate(p.angle);
          ctx.beginPath();
          ctx.ellipse(0, 0, p.r, p.r * (currentTheme === "spring" ? 0.55 : 0.62), 0, 0, 6.283);
          ctx.fill();
          ctx.restore();
        }

        const outBottom = p.y > h + 18;
        const outTop = currentTheme === "summer" && p.y < -18;
        const outSide = p.x < -24 || p.x > w + 24;
        if (outBottom || outTop || outSide) {
          particles[i] = spawn(currentTheme, false);
        }
      }
    }

    function setTheme(theme) {
      if (!canvas) {
        canvas = $("season-fx");
        ctx = canvas ? canvas.getContext("2d") : null;
        window.addEventListener("resize", resize);
        document.addEventListener("visibilitychange", () => {
          if (!document.hidden && CONFIGS[currentTheme] && !rafId) {
            lastFrame = 0;
            rafId = requestAnimationFrame(tick);
          }
        });
      }
      if (!canvas || !ctx) return;

      const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      currentTheme = theme;
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      resize();
      ctx.clearRect(0, 0, canvas.width, canvas.height);

      if (!CONFIGS[theme] || reduced) {
        particles = [];
        return;
      }
      particles = Array.from({ length: CONFIGS[theme].count }, () => spawn(theme, true));
      lastFrame = 0;
      rafId = requestAnimationFrame(tick);
    }

    return { setTheme };
  })();

  function collectTransferPayload() {
    const visibleIds = new Set(getVisiblePlaylists().map((p) => p.id));
    const selected = [...state.selectedPlaylistIds].filter((id) => visibleIds.has(id));
    return {
      playlist_ids: selected,
      include_liked_songs: $("opt-liked").checked,
      include_followed_artists: $("opt-artists").checked,
      include_saved_albums: $("opt-albums").checked,
      include_saved_shows: $("opt-shows").checked,
      transfer_covers: $("opt-covers").checked,
      merge_existing: $("opt-merge").checked,
      deduplicate_by_title: $("opt-dedup").checked,
      preserve_visibility: $("opt-visibility").checked,
    };
  }

  function renderPreviewPanel() {
    const panel = $("preview-panel");
    const report = state.data.preview_report;
    if (!report) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");

    const totals = report.totals || {};
    const lib = report.library || {};
    const sum = $("preview-summary");
    sum.innerHTML = "";
    const chips = [
      [t("preview_badge_create") + ": " + (totals.create || 0), true],
      [t("preview_badge_merge") + ": " + (totals.merge || 0), false],
      [t("preview_tracks_chip", { count: totals.tracks_to_add || 0 }), true],
      [t("preview_dupes_chip", { count: totals.duplicates || 0 }), false],
    ];
    if (totals.covers) chips.push([t("preview_covers_chip", { count: totals.covers }), false]);
    if (lib.liked_songs) chips.push([`${t("include_liked_chk")}: ${lib.liked_songs}`, false]);
    if (lib.followed_artists) chips.push([`${t("include_artists_chk")}: ${lib.followed_artists}`, false]);
    if (lib.saved_albums) chips.push([`${t("include_albums_chk")}: ${lib.saved_albums}`, false]);
    if (lib.saved_shows) chips.push([`${t("include_shows_chk")}: ${lib.saved_shows}`, false]);

    chips.forEach(([label, isAccent]) => {
      const chip = document.createElement("span");
      chip.className = "stat-chip" + (isAccent ? " accent" : "");
      chip.textContent = label;
      sum.appendChild(chip);
    });

    const list = $("preview-list");
    list.innerHTML = "";
    const badgeMap = {
      create: ["preview_badge_create", "mine"],
      merge: ["preview_badge_merge", "warn"],
      up_to_date: ["preview_badge_uptodate", ""],
      error: ["preview_badge_error", "danger"],
    };
    (report.playlists || []).forEach((pl) => {
      const row = document.createElement("div");
      row.className = "preview-row";

      const head = document.createElement("div");
      head.className = "preview-row-head";
      const name = document.createElement("span");
      name.className = "pl-name";
      name.textContent = pl.name;

      const right = document.createElement("div");
      right.className = "quick-row-actions";
      const stats = document.createElement("span");
      stats.className = "pl-count";
      stats.textContent = pl.error || t("preview_stats_fmt", { add: pl.to_add, dupes: pl.duplicates });

      const [bKey, bCls] = badgeMap[pl.action] || ["preview_badge_uptodate", ""];
      const badge = document.createElement("span");
      badge.className = "pill-tag " + bCls;
      badge.textContent = t(bKey);
      right.append(stats, badge);
      head.append(name, right);
      row.appendChild(head);

      if ((pl.sample_new && pl.sample_new.length) || (pl.sample_duplicates && pl.sample_duplicates.length)) {
        const samples = document.createElement("div");
        samples.className = "preview-samples";
        (pl.sample_new || []).slice(0, 4).forEach((s) => {
          const d = document.createElement("div");
          d.textContent = "+ " + s;
          samples.appendChild(d);
        });
        (pl.sample_duplicates || []).slice(0, 3).forEach((s) => {
          const d = document.createElement("div");
          d.className = "text-muted";
          d.textContent = "⊘ " + s;
          samples.appendChild(d);
        });
        row.appendChild(samples);
      }
      list.appendChild(row);
    });
  }

  function renderSkippedBanner() {
    const count = state.data.skipped_count || 0;
    const banner = $("skipped-banner");
    banner.classList.toggle("hidden", count <= 0);
    if (count > 0) {
      $("skipped-banner-title").textContent = t("skipped_report_title", { count });
    }
  }

  function renderDedupList() {
    const list = $("dedup-list");
    const results = state.data.dedup_results || [];
    const totalDupes = results.reduce((acc, r) => acc + (r.duplicate_count || 0), 0);
    $("btn-dedup-clean-all").classList.toggle("hidden", totalDupes <= 0);
    $("btn-dedup-clean-all").disabled = !!state.data.busy;
    $("btn-dedup-scan").disabled = !!state.data.busy;

    list.innerHTML = "";
    if (!results.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = t("dedup_empty_hint");
      list.appendChild(empty);
      return;
    }

    results.forEach((pl) => {
      const row = document.createElement("div");
      row.className = "dedup-row";

      const head = document.createElement("div");
      head.className = "dedup-row-head";

      const title = document.createElement("span");
      title.className = "pl-name";
      title.textContent = `${pl.playlist_name} (${pl.total_items})`;

      const right = document.createElement("div");
      right.className = "quick-row-actions";

      const badge = document.createElement("span");
      badge.className = "pill-tag " + (pl.duplicate_count > 0 ? "warn" : "mine");
      badge.textContent =
        pl.duplicate_count > 0
          ? t("dedup_dupes_badge", { count: pl.duplicate_count })
          : t("dedup_clean_badge");
      right.appendChild(badge);

      if (pl.duplicate_count > 0) {
        const cleanBtn = document.createElement("button");
        cleanBtn.className = "btn btn-danger btn-sm";
        cleanBtn.textContent = t("dedup_clean_one_btn");
        cleanBtn.disabled = !!state.data.busy;
        cleanBtn.addEventListener("click", async () => {
          try {
            const res = await api("POST", "/api/dedup/clean", {
              account: state.data.dedup_account || state.dedupAccount,
              match_by_title: $("dedup-match-title").checked,
              playlist_ids: [pl.playlist_id],
            });
            $("activity-dock").classList.add("expanded");
            applyState(res.state);
          } catch (err) {
            toast(err.message, true);
          }
        });
        right.appendChild(cleanBtn);
      }

      head.append(title, right);
      row.appendChild(head);

      if (pl.duplicates && pl.duplicates.length) {
        const samples = document.createElement("div");
        samples.className = "dedup-samples";
        pl.duplicates.slice(0, 6).forEach((d) => {
          const el = document.createElement("div");
          const reason = d.reason === "same_uri" ? t("dedup_reason_uri") : t("dedup_reason_title");
          el.textContent = `• ${d.label} (${reason})`;
          samples.appendChild(el);
        });
        row.appendChild(samples);
      }

      list.appendChild(row);
    });
  }

  function renderQuickList() {
    const entries = state.data.quick_entries || [];
    const doneCount = entries.filter((e) => e.done).length;
    $("quick-progress-label").textContent = t("quick_progress_fmt", {
      done: doneCount,
      total: entries.length,
    });

    const container = $("quick-list");
    container.innerHTML = "";
    if (!entries.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = t("quick_empty_list");
      container.appendChild(empty);
      return;
    }

    entries.forEach((entry) => {
      const row = document.createElement("div");
      row.className = "quick-row" + (entry.done ? " done" : "");

      const chkLabel = document.createElement("label");
      chkLabel.className = "check-box";
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = !!entry.done;
      chk.addEventListener("change", async () => {
        try {
          const res = await api("POST", "/api/quick/toggle", {
            playlist_id: entry.playlist_id,
            done: chk.checked,
          });
          applyState(res.state);
        } catch (err) {
          toast(err.message, true);
        }
      });
      const visual = document.createElement("span");
      visual.className = "check-visual";
      visual.innerHTML = CHECK_SVG;
      chkLabel.append(chk, visual);

      let cover;
      if (isSafeSpotifyImageUrl(entry.thumbnail_url)) {
        cover = document.createElement("img");
        cover.className = "quick-cover";
        cover.referrerPolicy = "no-referrer";
        cover.src = entry.thumbnail_url;
        cover.alt = "";
      } else {
        cover = document.createElement("div");
        cover.className = "quick-cover";
        cover.innerHTML = MUSIC_SVG;
      }

      const title = document.createElement("div");
      title.className = "quick-title";
      title.textContent = entry.title;
      title.title = entry.title;

      const actions = document.createElement("div");
      actions.className = "quick-row-actions";

      const btnOpen = document.createElement("button");
      btnOpen.className = entry.done ? "btn btn-secondary btn-sm" : "btn btn-primary btn-sm";
      btnOpen.textContent = t("quick_open_app_btn");
      btnOpen.addEventListener("click", () => api("POST", "/api/open", { target: entry.app_uri }));

      const btnCopyName = document.createElement("button");
      btnCopyName.className = "btn btn-secondary btn-sm";
      btnCopyName.textContent = t("quick_copy_name_btn");
      btnCopyName.addEventListener("click", () => copyToClipboard(entry.title));

      const btnWeb = document.createElement("button");
      btnWeb.className = "btn btn-ghost btn-sm";
      btnWeb.textContent = t("quick_open_web_btn");
      btnWeb.addEventListener("click", () => api("POST", "/api/open", { target: entry.web_url }));

      const btnDel = document.createElement("button");
      btnDel.className = "btn btn-ghost btn-sm text-muted";
      btnDel.textContent = "✕";
      btnDel.title = t("quick_remove_btn");
      btnDel.addEventListener("click", async () => {
        const res = await api("POST", "/api/quick/remove", {
          mode: "one",
          playlist_id: entry.playlist_id,
        });
        applyState(res.state);
      });

      actions.append(btnOpen, btnCopyName, btnWeb, btnDel);
      row.append(chkLabel, cover, title, actions);
      container.appendChild(row);
    });
  }

  function renderGdprSummary() {
    const s = state.data.gdpr_summary;
    const statusEl = $("gdpr-status");
    const hasData = !!s;
    $("btn-gdpr-csv").disabled = !hasData;
    $("btn-gdpr-txt").disabled = !hasData;
    statusEl.textContent = hasData
      ? t("quick_gdpr_loaded", { playlists: s.playlists, tracks: s.tracks, liked: s.liked })
      : "";
  }

  function renderAccounts() {
    const src = state.data.source_user;
    const tgt = state.data.target_user;

    $("card-source").classList.toggle("connected", !!src);
    $("avatar-source").textContent = src ? (src.display_name || "S").slice(0, 1).toUpperCase() : "1";
    $("status-source").textContent = src
      ? t("connected_as", { name: src.display_name, id: src.id })
      : t("not_connected");
    $("btn-disconnect-source").classList.toggle("hidden", !src);

    $("card-target").classList.toggle("connected", !!tgt);
    $("avatar-target").textContent = tgt ? (tgt.display_name || "T").slice(0, 1).toUpperCase() : "2";
    $("status-target").textContent = tgt
      ? t("connected_as", { name: tgt.display_name, id: tgt.id })
      : t("not_connected");
    $("btn-disconnect-target").classList.toggle("hidden", !tgt);

    const pending = state.data.pending_auth;
    $("auth-banner").classList.toggle("hidden", !pending);

    const bothConnected = !!(src && tgt);
    const flow = $("flow-arrow");
    if (flow) {
      flow.classList.toggle("ready", bothConnected);
      flow.classList.toggle("flowing", bothConnected && !!state.data.busy);
    }
    const navDot = $("nav-auto-dot");
    if (navDot) {
      navDot.classList.toggle("hidden", !(src || tgt));
    }
  }

  function getVisiblePlaylists() {
    const all = state.data.playlists || [];
    const onlyOwned = $("chk-only-owned").checked;
    const q = ($("playlist-search").value || "").trim().toLowerCase();
    return all.filter((p) => {
      if (onlyOwned && !p.is_owned_by_user) return false;
      if (q && !(p.name || "").toLowerCase().includes(q)) return false;
      return true;
    });
  }

  function renderPlaylists() {
    const all = state.data.playlists || [];
    if (all.length > 0 && !state.playlistsInitialized) {
      state.playlistsInitialized = true;
      all.forEach((p) => {
        if (p.is_owned_by_user) state.selectedPlaylistIds.add(p.id);
      });
    }

    const visible = getVisiblePlaylists();
    const container = $("playlist-list");
    container.innerHTML = "";

    if (!visible.length) {
      if (state.data.source_user && state.data.busy && all.length === 0) {
        for (let i = 0; i < 4; i++) {
          const sk = document.createElement("div");
          sk.className = "skeleton-row";
          const box = document.createElement("div");
          box.className = "skeleton-box";
          const l1 = document.createElement("div");
          l1.className = "skeleton-line w-lg";
          const l2 = document.createElement("div");
          l2.className = "skeleton-line w-sm";
          sk.append(box, l1, l2);
          container.appendChild(sk);
        }
        updateSelectedCounter();
        return;
      }
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = t("no_playlists_loaded");
      container.appendChild(empty);
      updateSelectedCounter();
      return;
    }

    visible.forEach((pl) => {
      const row = document.createElement("label");
      row.className = "pl-row";

      const chkBox = document.createElement("span");
      chkBox.className = "check-box";
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = state.selectedPlaylistIds.has(pl.id);
      chk.addEventListener("change", () => {
        if (chk.checked) state.selectedPlaylistIds.add(pl.id);
        else state.selectedPlaylistIds.delete(pl.id);
        updateSelectedCounter();
      });
      const visual = document.createElement("span");
      visual.className = "check-visual";
      visual.innerHTML = CHECK_SVG;
      chkBox.append(chk, visual);

      let cover;
      if (isSafeSpotifyImageUrl(pl.cover_url)) {
        cover = document.createElement("img");
        cover.className = "pl-cover";
        cover.loading = "lazy";
        cover.referrerPolicy = "no-referrer";
        cover.src = pl.cover_url;
        cover.alt = "";
      } else {
        cover = document.createElement("div");
        cover.className = "pl-cover";
        cover.innerHTML = MUSIC_SVG;
      }

      const name = document.createElement("span");
      name.className = "pl-name";
      name.textContent = pl.name;

      const count = document.createElement("span");
      count.className = "pl-count";
      count.textContent = t("tracks_badge", { count: pl.total_items });

      const tag = document.createElement("span");
      tag.className = "pill-tag" + (pl.is_owned_by_user ? " mine" : "");
      tag.textContent = pl.is_owned_by_user ? t("owner_mine") : t("owner_followed");

      row.append(chkBox, cover, name, count, tag);
      container.appendChild(row);
    });

    updateSelectedCounter();
  }

  function updateSelectedCounter() {
    const visibleIds = new Set(getVisiblePlaylists().map((p) => p.id));
    let count = 0;
    state.selectedPlaylistIds.forEach((id) => {
      if (visibleIds.has(id)) count++;
    });
    $("selected-counter").textContent = count > 0 ? t("selected_count_fmt", { count }) : "";
  }

  function renderDockAndBusy() {
    const busy = !!state.data.busy;
    const prog = state.data.progress || { fraction: 0, current: 0, total: 0 };
    const pct = Math.round((prog.fraction || 0) * 100);

    $("progress-fill").style.width = `${pct}%`;
    $("dock-pct").textContent = prog.total > 0 ? `${pct}%` : "";
    $("dock-dot").classList.toggle("busy", busy);
    const flow = $("flow-arrow");
    if (flow) {
      flow.classList.toggle("flowing", busy && !!(state.data.source_user && state.data.target_user));
    }

    $("btn-start-transfer").disabled = busy;
    $("btn-preview-transfer").disabled = busy;
    $("btn-load-playlists").disabled = busy;
    $("btn-export-json").disabled = busy;
    $("btn-import-json").disabled = busy;
    $("btn-disconnect-source").disabled = busy;
    $("btn-disconnect-target").disabled = busy;
    $("btn-cancel-transfer").classList.toggle("hidden", !busy);

    const logs = state.data.logs || [];
    const latest = logs.length ? logs[logs.length - 1].msg : "";
    $("dock-latest").textContent = latest;

    if (logs.length !== state.lastLogCount) {
      state.lastLogCount = logs.length;
      const box = $("dock-logs");
      box.innerHTML = "";
      logs.forEach((entry) => {
        const line = document.createElement("div");
        line.className = `log-line ${entry.level || "info"}`;
        const ts = document.createElement("span");
        ts.className = "log-ts";
        ts.textContent = entry.ts;
        const msg = document.createElement("span");
        msg.className = "log-msg";
        msg.textContent = entry.msg;
        line.append(ts, msg);
        box.appendChild(line);
      });
      box.scrollTop = box.scrollHeight;
    }

    // Auto-download exported JSON backup once ready
    if (state.data.has_exported_backup && !state.hadBackupReady && !busy) {
      state.hadBackupReady = true;
      window.location.href = "/api/backup/download";
      toast(t("export_json_btn") + " ✓");
    } else if (!state.data.has_exported_backup) {
      state.hadBackupReady = false;
    }
  }

  function applyState(nextState, fullRefresh = true) {
    if (!nextState || nextState.unchanged) return;

    const prevLang = state.data && state.data.config.language;
    const prevTheme = state.data && state.data.config.theme;
    const prevBusy = state.data ? !!state.data.busy : false;
    const prevPlCount = state.data ? (state.data.playlists || []).length : -1;
    const prevQuickSig = state.data ? JSON.stringify(state.data.quick_entries) : "";
    const prevPreviewSig = state.data ? JSON.stringify(state.data.preview_report) : "";
    const prevDedupSig = state.data ? JSON.stringify(state.data.dedup_results) : "";
    const prevAcctSig = state.data
      ? JSON.stringify([state.data.source_user, state.data.target_user, state.data.pending_auth])
      : "";
    const prevGdprSig = state.data ? JSON.stringify(state.data.gdpr_summary) : "";

    if (nextState.strings) {
      state.strings = nextState.strings;
    }
    if (typeof nextState.version === "number") {
      state.version = nextState.version;
    }
    const nextSrcId = nextState.source_user ? nextState.source_user.id : "";
    if (nextSrcId !== state.lastSourceUserId) {
      state.lastSourceUserId = nextSrcId;
      state.selectedPlaylistIds.clear();
      state.playlistsInitialized = false;
    }

    state.data = nextState;

    const cidEl = $("client-id-input");
    if (document.activeElement !== cidEl) {
      cidEl.value = nextState.config.client_id || "";
    }
    $("redirect-uri-input").value = nextState.config.redirect_uri || "";

    const langChanged = fullRefresh || !!nextState.strings || prevLang !== nextState.config.language;
    if (langChanged) {
      applyTranslations();
    } else if (prevTheme !== nextState.config.theme) {
      applyTheme(nextState.config.theme || "neon");
    }
    if (langChanged || prevQuickSig !== JSON.stringify(nextState.quick_entries)) {
      renderQuickList();
    }
    if (langChanged || prevGdprSig !== JSON.stringify(nextState.gdpr_summary)) {
      renderGdprSummary();
    }
    if (
      langChanged ||
      prevAcctSig !== JSON.stringify([nextState.source_user, nextState.target_user, nextState.pending_auth])
    ) {
      renderAccounts();
    }
    if (langChanged || prevPlCount !== (nextState.playlists || []).length || (prevBusy !== !!nextState.busy && (nextState.playlists || []).length === 0)) {
      renderPlaylists();
    }
    if (langChanged || prevPreviewSig !== JSON.stringify(nextState.preview_report)) {
      renderPreviewPanel();
    }
    renderSkippedBanner();
    if (langChanged || prevDedupSig !== JSON.stringify(nextState.dedup_results)) {
      renderDedupList();
    }
    renderDockAndBusy();
  }

  async function pollState() {
    try {
      const next = await api("GET", `/api/state?since=${state.version}`);
      if (!next.unchanged) {
        applyState(next, false);
      }
    } catch {
      // Backend might be restarting or closed
    }
  }

  function schedulePoll() {
    const active = state.data && (state.data.busy || state.data.pending_auth);
    const delay = active ? 500 : 2200;
    setTimeout(async () => {
      await pollState();
      schedulePoll();
    }, delay);
  }

  function setupDropzone(el, onFile) {
    ["dragenter", "dragover"].forEach((evt) => {
      el.addEventListener(evt, (e) => {
        e.preventDefault();
        el.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((evt) => {
      el.addEventListener(evt, (e) => {
        e.preventDefault();
        el.classList.remove("dragover");
      });
    });
    el.addEventListener("drop", (e) => {
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) onFile(file);
    });
  }

  function handleGdprFile(file) {
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const res = await api("POST", "/api/gdpr/parse", {
          filename: file.name,
          content: String(reader.result || ""),
        });
        applyState(res.state);
        toast(file.name + " ✓");
      } catch (err) {
        toast(err.message, true);
      }
    };
    reader.readAsText(file, "utf-8");
  }

  function handleImportFile(file) {
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const res = await api("POST", "/api/backup/import", {
          filename: file.name,
          content: String(reader.result || ""),
          ...collectTransferPayload(),
        });
        $("activity-dock").classList.add("expanded");
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    };
    reader.readAsText(file, "utf-8");
  }

  function bindEvents() {
    // Sidebar tabs
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // Theme switcher
    document.querySelectorAll("#theme-switcher .theme-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const theme = btn.dataset.themePick;
        applyTheme(theme);
        const res = await api("POST", "/api/config", { theme });
        applyState(res, false);
      });
    });

    // Language pills
    document.querySelectorAll("#lang-switcher .seg-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const res = await api("POST", "/api/config", { language: btn.dataset.lang });
        applyState(res, true);
      });
    });

    // Quick page
    $("btn-quick-add").addEventListener("click", async () => {
      const text = $("quick-input").value;
      if (!text.trim()) return;
      try {
        const res = await api("POST", "/api/quick/add", { text });
        $("quick-input").value = "";
        applyState(res.state);
        toast(res.added > 0 ? t("quick_added_count", { count: res.added }) : t("quick_no_links"), res.added === 0);
      } catch (err) {
        toast(err.message, true);
      }
    });

    $("btn-quick-paste").addEventListener("click", async () => {
      try {
        const clip = await navigator.clipboard.readText();
        if (!clip) return;
        const res = await api("POST", "/api/quick/add", { text: clip });
        applyState(res.state);
        toast(res.added > 0 ? t("quick_added_count", { count: res.added }) : t("quick_no_links"), res.added === 0);
      } catch {
        toast("Use Ctrl+V in the box", true);
      }
    });

    $("btn-quick-clear-done").addEventListener("click", async () => {
      const res = await api("POST", "/api/quick/remove", { mode: "done" });
      applyState(res.state);
    });

    $("btn-quick-clear-all").addEventListener("click", async () => {
      const res = await api("POST", "/api/quick/remove", { mode: "all" });
      applyState(res.state);
    });

    // GDPR archive
    $("btn-open-gdpr").addEventListener("click", () => $("gdpr-file-input").click());
    $("gdpr-file-input").addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      if (file) handleGdprFile(file);
      e.target.value = "";
    });
    setupDropzone($("gdpr-dropzone"), handleGdprFile);

    $("btn-gdpr-csv").addEventListener("click", () => {
      window.location.href = "/api/gdpr/download?fmt=csv";
    });
    $("btn-gdpr-txt").addEventListener("click", () => {
      window.location.href = "/api/gdpr/download?fmt=txt";
    });

    // API Config & Auth
    $("btn-save-config").addEventListener("click", async () => {
      const cid = $("client-id-input").value.trim();
      const res = await api("POST", "/api/config", { client_id: cid });
      applyState(res, false);
      toast(t("config_saved"));
    });

    $("btn-copy-redirect").addEventListener("click", () => {
      copyToClipboard($("redirect-uri-input").value);
    });

    const startAuth = async (role) => {
      try {
        const res = await api("POST", "/api/auth/start", {
          role,
          client_id: $("client-id-input").value.trim(),
          open_browser: true,
        });
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    };

    $("btn-login-source").addEventListener("click", () => startAuth("source"));
    $("btn-login-target").addEventListener("click", () => startAuth("target"));

    const disconnectAccount = async (role) => {
      try {
        const res = await api("POST", "/api/auth/disconnect", { role });
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    };
    $("btn-disconnect-source").addEventListener("click", () => disconnectAccount("source"));
    $("btn-disconnect-target").addEventListener("click", () => disconnectAccount("target"));

    $("btn-copy-auth-url").addEventListener("click", () => {
      if (state.data && state.data.pending_auth) {
        copyToClipboard(state.data.pending_auth.auth_url);
      }
    });

    $("btn-cancel-auth").addEventListener("click", async () => {
      const res = await api("POST", "/api/auth/cancel");
      applyState(res.state);
    });

    // Playlists toolbar
    $("btn-load-playlists").addEventListener("click", async () => {
      try {
        state.playlistsInitialized = false;
        const res = await api("POST", "/api/playlists/load");
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    });

    $("btn-select-all").addEventListener("click", () => {
      getVisiblePlaylists().forEach((p) => state.selectedPlaylistIds.add(p.id));
      renderPlaylists();
    });

    $("btn-deselect-all").addEventListener("click", () => {
      getVisiblePlaylists().forEach((p) => state.selectedPlaylistIds.delete(p.id));
      renderPlaylists();
    });

    $("chk-only-owned").addEventListener("change", renderPlaylists);
    $("playlist-search").addEventListener("input", renderPlaylists);

    // Preview & Transfer CTA
    const triggerTransfer = async () => {
      const src = state.data.source_user;
      const tgt = state.data.target_user;
      if (src && tgt && src.id === tgt.id) {
        const ok = window.confirm(t("same_account_warning_body", { name: src.display_name || src.id }));
        if (!ok) return;
      }
      try {
        const res = await api("POST", "/api/transfer/start", collectTransferPayload());
        $("activity-dock").classList.add("expanded");
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    };

    $("btn-start-transfer").addEventListener("click", triggerTransfer);
    $("btn-confirm-preview").addEventListener("click", triggerTransfer);

    $("btn-preview-transfer").addEventListener("click", async () => {
      try {
        const res = await api("POST", "/api/transfer/preview", collectTransferPayload());
        $("activity-dock").classList.add("expanded");
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    });

    $("btn-close-preview").addEventListener("click", async () => {
      const res = await api("POST", "/api/transfer/preview/clear");
      applyState(res.state);
    });

    // Skipped report downloads
    $("btn-skipped-txt").addEventListener("click", () => {
      window.location.href = "/api/skipped/download?fmt=txt";
    });
    $("btn-skipped-csv").addEventListener("click", () => {
      window.location.href = "/api/skipped/download?fmt=csv";
    });

    // Duplicate cleaner tab
    document.querySelectorAll("#dedup-account-switch .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.dedupAccount = btn.dataset.acc;
        document.querySelectorAll("#dedup-account-switch .seg-btn").forEach((b) => {
          b.classList.toggle("active", b.dataset.acc === state.dedupAccount);
        });
      });
    });

    $("btn-dedup-scan").addEventListener("click", async () => {
      try {
        const res = await api("POST", "/api/dedup/scan", {
          account: state.dedupAccount,
          match_by_title: $("dedup-match-title").checked,
        });
        $("activity-dock").classList.add("expanded");
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    });

    $("btn-dedup-clean-all").addEventListener("click", async () => {
      try {
        const res = await api("POST", "/api/dedup/clean", {
          account: state.data.dedup_account || state.dedupAccount,
          match_by_title: $("dedup-match-title").checked,
          playlist_ids: [],
        });
        $("activity-dock").classList.add("expanded");
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    });

    $("btn-cancel-transfer").addEventListener("click", async () => {
      await api("POST", "/api/transfer/cancel");
    });

    // Backup page
    $("btn-export-json").addEventListener("click", async () => {
      try {
        state.hadBackupReady = false;
        const res = await api("POST", "/api/backup/export", collectTransferPayload());
        $("activity-dock").classList.add("expanded");
        applyState(res.state);
      } catch (err) {
        toast(err.message, true);
      }
    });

    $("btn-import-json").addEventListener("click", () => $("import-file-input").click());
    $("import-file-input").addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      if (file) handleImportFile(file);
      e.target.value = "";
    });
    setupDropzone($("import-dropzone"), handleImportFile);

    // Guide external links
    $("btn-open-privacy").addEventListener("click", () =>
      api("POST", "/api/open", { target: "https://www.spotify.com/account/privacy/" })
    );
    $("btn-open-dashboard").addEventListener("click", () =>
      api("POST", "/api/open", { target: "https://developer.spotify.com/dashboard" })
    );
    $("btn-guide-copy-uri").addEventListener("click", () => {
      copyToClipboard(state.data.config.redirect_uri);
    });
    $("guide-redirect-pill").addEventListener("click", () => {
      copyToClipboard(state.data.config.redirect_uri);
    });

    // Activity dock toggle & clear
    $("dock-toggle").addEventListener("click", (e) => {
      if (e.target.closest("#btn-clear-logs")) return;
      $("activity-dock").classList.toggle("expanded");
    });

    $("btn-clear-logs").addEventListener("click", async () => {
      await api("POST", "/api/logs/clear");
      state.lastLogCount = -1;
      pollState();
    });

    // Native app feel: disable browser webpage context menu outside editable/selectable fields
    document.addEventListener("contextmenu", (e) => {
      if (!e.target.closest("input, textarea, .dock-logs, .guide-step-desc, .code-pill")) {
        e.preventDefault();
      }
    });

    // Block browser-only shortcuts (Ctrl+S save webpage, Ctrl+P print page)
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && ["s", "p", "u"].includes(e.key.toLowerCase())) {
        e.preventDefault();
      }
    });

    // Graceful backend shutdown on app window close
    window.addEventListener("beforeunload", () => {
      navigator.sendBeacon("/api/closing", "{}");
    });
  }

  function centerAppWindow() {
    try {
      const aw = screen.availWidth || screen.width;
      const ah = screen.availHeight || screen.height;
      const al = screen.availLeft || 0;
      const at = screen.availTop || 0;
      if (window.outerWidth > 0 && window.outerHeight > 0 && window.outerWidth < aw && window.outerHeight < ah) {
        const targetX = Math.round(al + (aw - window.outerWidth) / 2);
        const targetY = Math.round(at + (ah - window.outerHeight) / 2);
        if (Math.abs((window.screenX || 0) - targetX) > 8 || Math.abs((window.screenY || 0) - targetY) > 8) {
          window.moveTo(targetX, targetY);
        }
      }
    } catch {
      // Ignore if running inside a regular browser tab
    }
  }

  async function init() {
    centerAppWindow();
    bindEvents();
    try {
      const initial = await api("GET", "/api/state?strings=1");
      applyState(initial, true);
    } catch {
      toast("Failed to connect to local backend", true);
    }
    schedulePoll();
  }

  init();
})();
