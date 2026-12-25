(() => {
  const CACHE_KEY = "recall_disk_cache_v2";
  const PREFS_KEY = "recall_prefs_v2";
  const THEMES = ["light", "sepia", "dark"];
  const DEFAULT_LANGUAGES = [
    { code: "en-IN", label: "English" },
    { code: "hi-IN", label: "Hindi (हिन्दी)" },
    { code: "hinglish", label: "Hinglish" },
    { code: "bn-IN", label: "Bengali (বাংলা)" },
    { code: "ta-IN", label: "Tamil (தமிழ்)" },
    { code: "te-IN", label: "Telugu (తెలుగు)" },
    { code: "mr-IN", label: "Marathi (मराठी)" },
    { code: "gu-IN", label: "Gujarati (ગુજરાતી)" },
    { code: "kn-IN", label: "Kannada (ಕನ್ನಡ)" },
    { code: "ml-IN", label: "Malayalam (മലയാളം)" },
    { code: "pa-IN", label: "Punjabi (ਪੰਜਾਬੀ)" },
    { code: "od-IN", label: "Odia (ଓଡ଼ିଆ)" }
  ];
  const TIMER_PRESETS = { focus: 25 * 60, short: 5 * 60, long: 15 * 60 };

  function loadPrefs() {
    try {
      return {
        theme: "light",
        language: "en-IN",
        activeChapterId: null,
        collapsedSections: {},
        explanations: {},
        translations: {},
        readerMode: "original",
        translateStyle: "code-mixed",
        speaker: "ritu_hi_edtech",
        pace: "1.0",
        ...JSON.parse(localStorage.getItem(PREFS_KEY) || "{}")
      };
    } catch {
      return {
        theme: "light",
        language: "en-IN",
        activeChapterId: null,
        collapsedSections: {},
        explanations: {},
        translations: {},
        readerMode: "original",
        translateStyle: "code-mixed",
        speaker: "ritu_hi_edtech",
        pace: "1.0"
      };
    }
  }

  function loadCache() {
    try {
      return JSON.parse(localStorage.getItem(CACHE_KEY) || "null");
    } catch {
      return null;
    }
  }

  let prefs = loadPrefs();
  let book = loadCache() || {
    sections: [],
    proposals: [],
    notes: [],
    pomodoro: { settings: { focusMin: 25, shortBreakMin: 5, longBreakMin: 15, soundEnabled: true }, sessions: [] },
    quizzes: []
  };
  let chapterCache = {};
  let languages = DEFAULT_LANGUAGES;
  let voices = [
    { id: "ritu_hi_edtech", label: "Ritu — Hindi Tutor", lang: "hi-IN" },
    { id: "ishita_hi_edtech", label: "Ishita — Hindi Tutor", lang: "hi-IN" },
    { id: "shruti_hi_edtech", label: "Shruti — Hindi Tutor", lang: "hi-IN" },
    { id: "simran_hi_narration", label: "Simran — Hindi Narration", lang: "hi-IN" },
    { id: "anand_hi_documentary", label: "Anand — Hindi Documentary", lang: "hi-IN" },
    { id: "shubh_enhi_companion", label: "Shubh — Hinglish Companion", lang: "en-IN" },
    { id: "aparna_en_edtech", label: "Aparna — English Tutor", lang: "en-IN" },
    { id: "kalpit_en_edtech", label: "Kalpit — English Tutor", lang: "en-IN" }
  ];
  let ttsChunks = [];
  let ttsChunkIndex = 0;
  let ttsActive = false;
  let ttsLanguage = "en-IN";
  let recallRecorder = null;
  let recallChunks = [];
  let searchQuery = "";
  let activeView = "reader";
  let activePrId = null;
  let activeQuizId = null;
  let quizAnswers = {};
  let quizSubmitted = false;
  let noteFilter = "chapter";
  let timerMode = "focus";
  let timerRemaining = TIMER_PRESETS.focus;
  let timerInterval = null;
  let toastTimer = null;
  let mediaRecorder = null;
  let recordedChunks = [];

  function savePrefs() {
    try { localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch {}
  }

  function saveCache() {
    try { localStorage.setItem(CACHE_KEY, JSON.stringify(book)); } catch {}
  }

  function el(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function slugify(text) {
    return String(text || "").toLowerCase().replace(/[^a-z0-9\s-]/g, "").trim().replace(/\s+/g, "-") || "section";
  }

  function renderInlineMarkdown(text) {
    let html = escapeHtml(text);
    html = html.replace(/`([^`]+)`/g, "<code>$1</code>");
    html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    return html;
  }

  function parseTableCells(line) {
    return line.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
  }

  function renderMarkdownWithToc(md) {
    const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    const toc = [];
    let inList = null;
    let inCode = false;
    let codeBuf = [];

    function closeList() {
      if (inList) { out.push(`</${inList}>`); inList = null; }
    }

    for (let i = 0; i < lines.length; i += 1) {
      const rawLine = lines[i];
      if (rawLine.trim().startsWith("```")) {
        closeList();
        if (inCode) {
          out.push(`<pre><code>${escapeHtml(codeBuf.join("\n"))}</code></pre>`);
          codeBuf = [];
          inCode = false;
        } else {
          inCode = true;
        }
        continue;
      }
      if (inCode) { codeBuf.push(rawLine); continue; }
      const line = rawLine.trim();
      if (!line) { closeList(); continue; }
      if (line.startsWith("|") && i + 1 < lines.length && /^\|?[\s:-]+(?:\|[\s:-]+)+\|?$/.test(lines[i + 1].trim())) {
        closeList();
        const headers = parseTableCells(line);
        const bodyRows = [];
        i += 2;
        while (i < lines.length && lines[i].trim().startsWith("|")) {
          bodyRows.push(parseTableCells(lines[i].trim()));
          i += 1;
        }
        i -= 1;
        out.push(`<div class="table-wrap"><table><thead><tr>${headers.map((h) => `<th>${renderInlineMarkdown(h)}</th>`).join("")}</tr></thead><tbody>${bodyRows.map((row) => `<tr>${row.map((c) => `<td>${renderInlineMarkdown(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
        continue;
      }
      if (/^---+$/.test(line)) { closeList(); out.push("<hr />"); continue; }
      const headingMatch = line.match(/^(#{1,3})\s+(.*)$/);
      if (headingMatch) {
        closeList();
        const level = headingMatch[1].length;
        const text = headingMatch[2].trim();
        const id = `h-${slugify(text)}-${toc.length}`;
        if (level >= 2) toc.push({ id, text, level });
        out.push(`<h${level} id="${id}">${renderInlineMarkdown(text)}</h${level}>`);
        continue;
      }
      if (line.startsWith("> ")) { closeList(); out.push(`<blockquote>${renderInlineMarkdown(line.slice(2))}</blockquote>`); continue; }
      const ulMatch = line.match(/^[-*]\s+(.*)$/);
      if (ulMatch) {
        if (inList !== "ul") { closeList(); out.push("<ul>"); inList = "ul"; }
        out.push(`<li>${renderInlineMarkdown(ulMatch[1])}</li>`);
        continue;
      }
      const olMatch = line.match(/^\d+[.)]\s+(.*)$/);
      if (olMatch) {
        if (inList !== "ol") { closeList(); out.push("<ol>"); inList = "ol"; }
        out.push(`<li>${renderInlineMarkdown(olMatch[1])}</li>`);
        continue;
      }
      closeList();
      out.push(`<p>${renderInlineMarkdown(line)}</p>`);
    }
    if (inCode) out.push(`<pre><code>${escapeHtml(codeBuf.join("\n"))}</code></pre>`);
    closeList();
    return { html: out.join("\n"), toc };
  }

  function showToast(message, kind = "") {
    const node = el("toast");
    node.textContent = message;
    node.className = `toast ${kind}`.trim();
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, 4500);
  }

  function formatTime(iso) {
    try { return new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }); }
    catch { return ""; }
  }

  function downloadFile(filename, content) {
    const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 500);
  }

  function playChime() {
    if (!book.pomodoro?.settings?.soundEnabled) return;
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = 660;
      gain.gain.setValueAtTime(0.08, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.6);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.62);
    } catch {}
  }

  function allChapters() {
    return (book.sections || []).flatMap((sec) => sec.chapters || []);
  }

  function activeChapterMeta() {
    const list = allChapters();
    return list.find((c) => c.id === prefs.activeChapterId) || list[0] || null;
  }

  function activeChapterFull() {
    const meta = activeChapterMeta();
    if (!meta) return null;
    return chapterCache[meta.id] || { ...meta, content: "" };
  }

  function applyTheme() {
    document.documentElement.setAttribute("data-theme", prefs.theme);
    el("theme-toggle").textContent = `Theme: ${prefs.theme.charAt(0).toUpperCase() + prefs.theme.slice(1)}`;
  }

  function populateLanguages() {
    const select = el("language-select");
    select.innerHTML = languages.map((l) => `<option value="${escapeHtml(l.code)}">${escapeHtml(l.label)}</option>`).join("");
    select.value = prefs.language;
    el("translate-style-select").value = prefs.translateStyle || "code-mixed";
    el("pace-select").value = prefs.pace || "1.0";
    populateVoices();
  }

  function populateVoices() {
    const select = el("voice-select");
    if (!select) return;
    const langMatch = prefs.language === "hinglish" ? "en-IN" : prefs.language;
    const ordered = [...voices].sort((a, b) => (a.lang === langMatch ? -1 : b.lang === langMatch ? 1 : 0));
    select.innerHTML = ordered.map((v) => `<option value="${escapeHtml(v.id)}">${escapeHtml(v.label)}</option>`).join("");
    if (ordered.some((v) => v.id === prefs.speaker)) {
      select.value = prefs.speaker;
    } else if (ordered[0]) {
      prefs.speaker = ordered[0].id;
      select.value = ordered[0].id;
    }
  }

  function translationKey(chapterId) {
    return `${chapterId}::${prefs.language}::${prefs.translateStyle || "code-mixed"}`;
  }

  function getCachedTranslation(chapterId) {
    return prefs.translations?.[translationKey(chapterId)] || null;
  }

  async function apiGet(path) {
    const res = await fetch(path, { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status}).`);
    return data;
  }

  async function apiPost(path, payload) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status}).`);
    return data;
  }

  async function checkHealth() {
    const pill = el("connection-status");
    const label = el("connection-label");
    if (!navigator.onLine) {
      pill.className = "status-pill offline";
      label.textContent = "Offline · cached data active";
      return;
    }
    try {
      const data = await apiGet("/api/health");
      if (Array.isArray(data.languages) && data.languages.length > 0) {
        languages = data.languages;
        populateLanguages();
      }
      if (Array.isArray(data.voices) && data.voices.length > 0) {
        voices = data.voices;
        populateVoices();
      }
      el("model-name").textContent = data.model || "sarvam-105b";
      if (Array.isArray(data.products)) el("products-count").textContent = `${data.products.length} APIs`;
      if (typeof data.mcp_tools === "number") el("mcp-count").textContent = `${data.mcp_tools} MCP`;
      if (data.api_key_configured) {
        pill.className = "status-pill online";
        label.textContent = "Online · Sarvam AI + MCP ready";
      } else {
        pill.className = "status-pill offline";
        label.textContent = "API key missing in .env";
      }
    } catch {
      pill.className = "status-pill offline";
      label.textContent = "Offline · local cache mode";
    }
  }

  async function loadChapter(chapterId) {
    if (!chapterId) return;
    try {
      const full = await apiGet(`/api/chapters/read?id=${encodeURIComponent(chapterId)}`);
      chapterCache[chapterId] = full;
      try { localStorage.setItem(`recall_ch_${chapterId}`, JSON.stringify(full)); } catch {}
    } catch {
      const cached = localStorage.getItem(`recall_ch_${chapterId}`);
      if (cached) chapterCache[chapterId] = JSON.parse(cached);
    }
  }

  async function syncBook(silent = true) {
    try {
      book = await apiGet("/api/book");
      saveCache();
      const meta = activeChapterMeta();
      if (meta) {
        prefs.activeChapterId = meta.id;
        savePrefs();
        await loadChapter(meta.id);
      }
      renderAll();
      if (!silent) showToast("Synced with disk store & MCP queue.", "success");
    } catch {
      if (!silent) showToast("Could not reach server; showing cached data.", "error");
      renderAll();
    }
  }

  function setView(view) {
    activeView = view;
    el("reader-view").hidden = view !== "reader";
    el("editor-view").hidden = view !== "editor";
    el("pr-view").hidden = view !== "pr";
    el("edit-toggle-btn").textContent = view === "editor" ? "Reading" : "Edit";
  }

  function renderSidebar() {
    const q = searchQuery.trim().toLowerCase();
    const totalChapters = allChapters().length;
    el("chapter-count").textContent = String(totalChapters);

    const list = el("chapter-list");
    list.innerHTML = "";
    const sections = book.sections || [];
    if (sections.length === 0) {
      list.innerHTML = `<div class="muted small">No chapters yet. Upload a PDF, click + New Chapter, or add via MCP.</div>`;
    } else {
      for (const sec of sections) {
        const chapters = q
          ? (sec.chapters || []).filter((c) => c.title.toLowerCase().includes(q) || sec.title.toLowerCase().includes(q))
          : (sec.chapters || []);
        if (q && chapters.length === 0) continue;

        const group = document.createElement("div");
        group.className = "section-group";
        const collapsed = !q && Boolean(prefs.collapsedSections[sec.id]);
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "section-toggle";
        toggle.innerHTML = `<span>${escapeHtml(sec.title)}</span><span>${collapsed ? "▸" : "▾"}</span>`;
        toggle.onclick = () => {
          prefs.collapsedSections[sec.id] = !collapsed;
          savePrefs();
          renderSidebar();
        };
        group.appendChild(toggle);

        if (!collapsed) {
          for (const ch of chapters) {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = `chapter-item ${ch.id === prefs.activeChapterId ? "active" : ""}`;
            btn.innerHTML = `
              <div class="chapter-item-top">
                <span class="chapter-item-title">${escapeHtml(ch.title)}</span>
                ${ch.pendingPrCount > 0 ? `<span class="badge badge-amber">${ch.pendingPrCount} PR</span>` : ""}
              </div>
              <div class="chapter-item-meta">${escapeHtml(ch.sourcePages || "Markdown")} · ${ch.readMinutes || 1} min</div>
            `;
            btn.onclick = async () => {
              prefs.activeChapterId = ch.id;
              savePrefs();
              await loadChapter(ch.id);
              setView("reader");
              el("sidebar").classList.remove("open");
              renderAll();
            };
            group.appendChild(btn);
          }
        }
        list.appendChild(group);
      }
    }

    const proposals = book.proposals || [];
    const totalPending = proposals.filter((p) => p.status === "pending").length;
    el("pr-pending-count").textContent = String(totalPending);
    const prList = el("pr-list");
    prList.innerHTML = "";
    if (proposals.length === 0) {
      prList.innerHTML = `<div class="muted small">No Pull Requests yet.</div>`;
    } else {
      for (const pr of proposals.slice(0, 12)) {
        const badgeClass = pr.status === "approved" ? "badge-approved" : (pr.status === "rejected" || pr.status === "reverted") ? "badge-rejected" : "badge-amber";
        const item = document.createElement("button");
        item.type = "button";
        item.className = "pr-item";
        item.innerHTML = `
          <div class="chapter-item-top">
            <span class="chapter-item-title">${escapeHtml(pr.summary)}</span>
            <span class="badge ${badgeClass}">${escapeHtml(pr.status)}</span>
          </div>
          <div class="chapter-item-meta">+${pr.diff?.additions || 0} / -${pr.diff?.deletions || 0} · ${escapeHtml(pr.source || "pr")}</div>
        `;
        item.onclick = async () => {
          activePrId = pr.id;
          setView("pr");
          el("sidebar").classList.remove("open");
          await renderPrView();
        };
        prList.appendChild(item);
      }
    }
  }

  function renderReader() {
    const ch = activeChapterFull();
    if (!ch) {
      el("topbar-title").textContent = "Empty Workspace";
      el("chapter-meta").textContent = "Shared disk store: chapters/ · reviews/ · notes/ · quizzes/";
      el("detected-lang-badge").hidden = true;
      el("chapter-heading").textContent = "Your Recall book is ready";
      el("bilingual-bar").hidden = true;
      document.querySelector(".chapter-article")?.classList.remove("wide-split");
      el("chapter-toc").hidden = true;
      el("pending-pr-banner").hidden = true;
      el("explain-output").hidden = true;
      el("chapter-body").innerHTML = `
        <div class="empty-state-card">
          <p><strong>No content preloaded</strong> — add your own study material via PDF, Markdown, or MCP:</p>
          <div class="empty-actions">
            <button class="btn btn-primary" id="empty-upload-btn" type="button">Upload PDF</button>
            <button class="btn btn-secondary" id="empty-new-btn" type="button">+ New Chapter</button>
          </div>
          <p class="muted small" style="margin-top:8px">Connect any MCP client to <code>mcp_server.py</code> (18 tools for reading, proposal-only edits, PDF import, and Sarvam AI):</p>
          <pre><code>{
  "mcpServers": {
    "recall": {
      "command": "python",
      "args": ["mcp_server.py"]
    }
  }
}</code></pre>
        </div>
      `;
      el("empty-upload-btn").onclick = () => el("pdf-input").click();
      el("empty-new-btn").onclick = () => el("new-chapter-btn").click();
      return;
    }

    el("topbar-title").textContent = ch.title;
    el("chapter-meta").textContent = `${ch.sectionTitle || "General"} · ${ch.sourcePages || "Markdown"} · ${ch.wordCount || 0} words · ${ch.readMinutes || 1} min read`;
    el("chapter-heading").textContent = ch.title;

    const langBadge = el("detected-lang-badge");
    if (ch.detectedLanguage) { langBadge.hidden = false; langBadge.textContent = `Detected: ${ch.detectedLanguage}`; }
    else { langBadge.hidden = true; }

    el("bilingual-bar").hidden = false;
    document.querySelectorAll("[data-reader-mode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.readerMode === (prefs.readerMode || "original"));
    });
    const article = document.querySelector(".chapter-article");
    const cachedTr = getCachedTranslation(ch.id);
    const mode = prefs.readerMode || "original";
    article?.classList.toggle("wide-split", mode === "split");

    const { html: origHtml, toc } = renderMarkdownWithToc(ch.content);
    const langLabel = languages.find((l) => l.code === prefs.language)?.label || prefs.language;

    if (mode === "original") {
      el("chapter-body").innerHTML = origHtml;
    } else if (mode === "translated") {
      if (cachedTr) {
        el("chapter-body").innerHTML = `<div class="muted tiny" style="margin-bottom:10px">Cached translation: ${escapeHtml(cachedTr.languageLabel)} · ${escapeHtml(cachedTr.styleLabel || "")} (${escapeHtml(cachedTr.model || "")})</div>${renderMarkdownWithToc(cachedTr.text).html}`;
      } else {
        el("chapter-body").innerHTML = `<div class="empty-state-card"><p>No cached <strong>${escapeHtml(langLabel)}</strong> translation yet (0 API calls made automatically).</p><div class="empty-actions"><button class="btn btn-primary" id="inline-translate-btn" type="button">Translate Now (${escapeHtml(langLabel)})</button></div></div>`;
        el("inline-translate-btn").onclick = () => runTranslateForView(ch);
      }
    } else {
      const rightPane = cachedTr
        ? `<div class="split-pane-label">${escapeHtml(cachedTr.languageLabel)} · ${escapeHtml(cachedTr.styleLabel || "")}</div>${renderMarkdownWithToc(cachedTr.text).html}`
        : `<div class="split-pane-label">${escapeHtml(langLabel)}</div><p class="muted small">Not translated yet. Click below only when you want to call Sarvam Translate.</p><button class="btn btn-primary btn-sm" id="inline-translate-btn" type="button">Translate Now</button>`;
      el("chapter-body").innerHTML = `<div class="split-grid"><div class="split-pane"><div class="split-pane-label">Original</div>${origHtml}</div><div class="split-pane">${rightPane}</div></div>`;
      if (el("inline-translate-btn")) el("inline-translate-btn").onclick = () => runTranslateForView(ch);
    }

    const tocEl = el("chapter-toc");
    if (toc.length >= 2) {
      tocEl.hidden = false;
      tocEl.innerHTML = `<div class="chapter-toc-title">On this page</div>` +
        toc.map((t) => `<button type="button" class="toc-link depth-${t.level}" data-target="${t.id}">${escapeHtml(t.text)}</button>`).join("");
      tocEl.querySelectorAll(".toc-link").forEach((btn) => {
        btn.onclick = () => { document.getElementById(btn.dataset.target)?.scrollIntoView({ behavior: "smooth", block: "start" }); };
      });
    } else {
      tocEl.hidden = true;
    }

    const pendingPr = (book.proposals || []).find((p) => p.chapterId === ch.id && p.status === "pending");
    if (pendingPr && activeView !== "pr") {
      el("pending-pr-banner").hidden = false;
      el("pending-pr-banner-text").textContent = pendingPr.summary;
      el("review-pending-btn").onclick = async () => { activePrId = pendingPr.id; setView("pr"); await renderPrView(); };
    } else {
      el("pending-pr-banner").hidden = true;
    }

    const cachedExplain = prefs.explanations[`${ch.id}::${prefs.language}`];
    const explainOut = el("explain-output");
    if (cachedExplain) {
      explainOut.hidden = false;
      explainOut.innerHTML = `<div class="muted tiny" style="margin-bottom:6px">Cached explanation (${escapeHtml(cachedExplain.languageLabel)})</div>${renderMarkdownWithToc(cachedExplain.text).html}`;
    } else {
      explainOut.hidden = true;
    }
  }

  async function renderPrView() {
    let pr = (book.proposals || []).find((p) => p.id === activePrId);
    try {
      pr = await apiGet(`/api/reviews/${encodeURIComponent(activePrId)}`);
    } catch {}
    if (!pr) { setView("reader"); renderReader(); return; }

    const badgeClass = pr.status === "approved" ? "badge-approved" : (pr.status === "rejected" || pr.status === "reverted") ? "badge-rejected" : "badge-amber";
    el("pr-status-badge").className = `badge ${badgeClass}`;
    el("pr-status-badge").textContent = pr.status;
    el("pr-diff-stats").innerHTML = `<span class="plus">+${pr.diff?.additions || 0}</span><span class="minus">-${pr.diff?.deletions || 0}</span>`;
    el("pr-timestamp").textContent = `${pr.kind || "edit"} · ${pr.source || "pr"} · ${formatTime(pr.createdAt)}`;
    el("pr-summary").textContent = pr.summary;
    el("pr-rationale").textContent = pr.rationale;
    el("pr-stale-warning").hidden = !pr.hasConflict;
    el("pr-draft-editor").hidden = true;

    el("diff-table").innerHTML = (pr.diff?.rows || []).map((row) => {
      const cls = row.type === "add" ? "add" : row.type === "delete" ? "delete" : "equal";
      const sig = row.type === "add" ? "+" : row.type === "delete" ? "-" : " ";
      return `<tr class="${cls}"><td class="ln">${row.old_line ?? ""}</td><td class="ln">${row.new_line ?? ""}</td><td class="sig">${sig}</td><td>${escapeHtml(row.text)}</td></tr>`;
    }).join("");

    el("pr-card-actions").hidden = pr.status !== "pending";
    el("pr-revert-actions").hidden = !pr.canRevert;
  }

  function renderQuizzes() {
    const activeContainer = el("active-quiz-container");
    const quizzes = book.quizzes || [];
    const quiz = quizzes.find((q) => q.id === activeQuizId);
    if (quiz) {
      const score = quizSubmitted ? quiz.questions.reduce((acc, q, idx) => acc + (quizAnswers[idx] === q.answer_index ? 1 : 0), 0) : 0;
      const cardsHtml = quiz.questions.map((q, qIdx) => {
        const picked = quizAnswers[qIdx];
        const opts = q.options.map((opt, oIdx) => {
          let cls = "quiz-option";
          if (quizSubmitted) { if (oIdx === q.answer_index) cls += " correct"; else if (picked === oIdx) cls += " wrong"; }
          else if (picked === oIdx) cls += " selected";
          return `<button type="button" class="${cls}" data-q="${qIdx}" data-o="${oIdx}" ${quizSubmitted ? "disabled" : ""}>${escapeHtml(opt)}</button>`;
        }).join("");
        return `<div class="quiz-question-card"><strong>${qIdx + 1}. ${escapeHtml(q.question)}</strong>${opts}${quizSubmitted ? `<div class="quiz-explanation"><strong>Explanation:</strong> ${escapeHtml(q.explanation)}</div>` : ""}</div>`;
      }).join("");

      activeContainer.innerHTML = `<div class="panel-card"><div class="panel-card-head"><h3>${escapeHtml(quiz.title)}</h3><button class="link-btn" id="close-quiz-btn" type="button">Close</button></div>${quizSubmitted ? `<div class="badge badge-approved">Score: ${score} / ${quiz.questions.length}</div>` : ""}${cardsHtml}${quizSubmitted ? `<button class="btn btn-secondary btn-block" id="retake-quiz-btn" type="button">Retake Quiz</button>` : `<button class="btn btn-primary btn-block" id="submit-quiz-btn" type="button">Submit Answers</button>`}</div>`;
      activeContainer.querySelectorAll(".quiz-option").forEach((btn) => { btn.onclick = () => { quizAnswers[Number(btn.dataset.q)] = Number(btn.dataset.o); renderQuizzes(); }; });
      if (el("close-quiz-btn")) el("close-quiz-btn").onclick = () => { activeQuizId = null; renderQuizzes(); };
      if (el("retake-quiz-btn")) el("retake-quiz-btn").onclick = () => { quizAnswers = {}; quizSubmitted = false; renderQuizzes(); };
      if (el("submit-quiz-btn")) {
        el("submit-quiz-btn").onclick = async () => {
          quizSubmitted = true;
          const finalScore = quiz.questions.reduce((acc, q, idx) => acc + (quizAnswers[idx] === q.answer_index ? 1 : 0), 0);
          try { await apiPost("/api/quizzes/score", { id: quiz.id, score: finalScore, total: quiz.questions.length }); await syncBook(); }
          catch { quiz.lastScore = `${finalScore}/${quiz.questions.length}`; saveCache(); renderQuizzes(); }
        };
      }
    } else {
      activeContainer.innerHTML = "";
    }

    const savedList = el("saved-quiz-list");
    if (quizzes.length === 0) { savedList.innerHTML = `<div class="muted small">No saved quizzes yet.</div>`; return; }
    savedList.innerHTML = "";
    for (const q of [...quizzes].reverse()) {
      const div = document.createElement("div");
      div.className = "saved-item";
      div.innerHTML = `<div class="saved-item-row"><strong class="chapter-item-title">${escapeHtml(q.title)}</strong>${q.lastScore ? `<span class="badge badge-approved">${escapeHtml(q.lastScore)}</span>` : ""}</div><div class="saved-item-row"><span class="muted tiny">${q.questions.length} Qs · ${escapeHtml(formatTime(q.createdAt))}</span><div style="display:flex;gap:6px"><button class="btn btn-secondary btn-sm" data-open type="button">Practice</button><button class="btn btn-ghost btn-sm danger-text" data-del type="button">×</button></div></div>`;
      div.querySelector("[data-open]").onclick = () => { activeQuizId = q.id; quizAnswers = {}; quizSubmitted = false; renderQuizzes(); };
      div.querySelector("[data-del]").onclick = async () => {
        try { await apiPost("/api/quizzes/delete", { id: q.id }); if (activeQuizId === q.id) activeQuizId = null; await syncBook(); }
        catch (err) { showToast(err.message, "error"); }
      };
      savedList.appendChild(div);
    }
  }

  function renderNotes() {
    const ch = activeChapterMeta();
    const q = searchQuery.trim().toLowerCase();
    let visible = noteFilter === "chapter" && ch ? (book.notes || []).filter((n) => n.chapterId === ch.id) : (book.notes || []);
    if (q) visible = visible.filter((n) => n.text.toLowerCase().includes(q) || (n.tag || "").toLowerCase().includes(q));
    visible = [...visible].sort((a, b) => (Boolean(a.pinned) !== Boolean(b.pinned) ? (a.pinned ? -1 : 1) : new Date(b.createdAt) - new Date(a.createdAt)));

    const list = el("notes-list");
    if (visible.length === 0) { list.innerHTML = `<div class="muted small">No notes yet. Auto-synced to notes/NOTES_LOG.md.</div>`; return; }
    list.innerHTML = "";
    for (const note of visible) {
      const tag = note.tag || "Note";
      const tagCls = tag === "Goal" ? "badge-goal" : tag === "Mistake" ? "badge-mistake" : "badge-offline";
      const card = document.createElement("div");
      card.className = `saved-item ${note.pinned ? "note-pinned" : ""}`;
      card.innerHTML = `<div class="saved-item-row"><span class="badge ${tagCls}">${escapeHtml(tag)}</span><div style="display:flex;gap:8px"><button class="link-btn" data-pin type="button">${note.pinned ? "Unpin" : "Pin"}</button><button class="link-btn danger-text" data-del type="button">Delete</button></div></div><div>${escapeHtml(note.text)}</div><div class="muted tiny">${escapeHtml(note.chapterTitle || "General")} · ${escapeHtml(formatTime(note.createdAt))}</div>`;
      card.querySelector("[data-pin]").onclick = async () => { try { await apiPost("/api/notes/pin", { id: note.id }); await syncBook(); } catch (err) { showToast(err.message, "error"); } };
      card.querySelector("[data-del]").onclick = async () => { try { await apiPost("/api/notes/delete", { id: note.id }); await syncBook(); } catch (err) { showToast(err.message, "error"); } };
      list.appendChild(card);
    }
  }

  function renderTimer() {
    const mm = String(Math.floor(Math.max(0, timerRemaining) / 60)).padStart(2, "0");
    const ss = String(Math.max(0, timerRemaining) % 60).padStart(2, "0");
    el("timer-display").textContent = `${mm}:${ss}`;
    const sessions = book.pomodoro?.sessions || [];
    el("timer-sessions").textContent = String(sessions.length);
    el("timer-sound-toggle").checked = Boolean(book.pomodoro?.settings?.soundEnabled ?? true);
    el("timer-start-btn").textContent = timerInterval ? "Pause" : "Start";
    document.querySelectorAll(".mode-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.mode === timerMode));

    const history = el("pomodoro-history");
    if (sessions.length === 0) {
      history.innerHTML = `<div class="muted small">Complete a focus session to log it to notes/POMODORO_LOG.md.</div>`;
    } else {
      history.innerHTML = [...sessions].reverse().slice(0, 8).map((s) => `<div class="saved-item"><div class="saved-item-row"><strong>${escapeHtml(s.chapterTitle || "Study Session")}</strong><span class="badge badge-offline">${s.minutes}m</span></div><div class="muted tiny">${escapeHtml(formatTime(s.completedAt))}</div></div>`).join("");
    }
  }

  function renderAll() {
    applyTheme();
    renderSidebar();
    if (activeView === "pr") renderPrView();
    else renderReader();
    renderQuizzes();
    renderNotes();
    renderTimer();
  }

  function switchTab(tabName) {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tabName));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
  }

  async function handlePdfUpload(file) {
    if (!file) return;
    const btn = el("upload-pdf-btn");
    btn.disabled = true; btn.textContent = "Parsing PDF...";
    try {
      const res = await fetch("/api/pdf/parse", {
        method: "POST",
        headers: { "Content-Type": "application/pdf", "X-Filename": encodeURIComponent(file.name), "X-Pages-Per-Chapter": "3" },
        body: await file.arrayBuffer()
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "PDF parsing failed.");
      if (data.chapters?.length) prefs.activeChapterId = data.chapters[0].id;
      savePrefs();
      await syncBook();
      setView("reader");
      showToast(`Imported ${data.chapter_count} chapter(s) into chapters/pdf-imports/.`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false; btn.textContent = "Upload PDF"; el("pdf-input").value = "";
    }
  }

  async function transcribeAudioBlob(blob, filename) {
    if (!navigator.onLine) { showToast("Voice transcription (Sarvam STT) requires internet.", "error"); return; }
    const btn = el("record-voice-btn");
    btn.disabled = true; btn.textContent = "Transcribing...";
    try {
      const res = await fetch("/api/ai/stt", {
        method: "POST",
        headers: { "Content-Type": blob.type || "audio/webm", "X-Filename": encodeURIComponent(filename), "X-Language": encodeURIComponent(prefs.language), "X-Mode": "transcribe" },
        body: await blob.arrayBuffer()
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "Transcription failed.");
      const existing = el("note-input").value.trim();
      el("note-input").value = existing ? `${existing} ${data.transcript}` : data.transcript;
      showToast(`Transcribed via Sarvam Saaras (${data.language_code || "auto"}).`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false; btn.textContent = "Voice Note (STT)";
    }
  }

  async function toggleRecording() {
    const btn = el("record-voice-btn");
    if (mediaRecorder && mediaRecorder.state === "recording") { mediaRecorder.stop(); btn.classList.remove("recording"); return; }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      recordedChunks = [];
      mediaRecorder = new MediaRecorder(stream);
      mediaRecorder.ondataavailable = (e) => { if (e.data.size > 0) recordedChunks.push(e.data); };
      mediaRecorder.onstop = () => { stream.getTracks().forEach((t) => t.stop()); transcribeAudioBlob(new Blob(recordedChunks, { type: mediaRecorder.mimeType || "audio/webm" }), "voice_note.webm"); };
      mediaRecorder.start();
      btn.classList.add("recording");
      btn.textContent = "Stop Recording";
    } catch {
      showToast("Microphone unavailable. You can upload an audio file instead.", "error");
    }
  }

  function wireEvents() {
    el("menu-toggle").onclick = () => el("sidebar").classList.toggle("open");
    el("sync-store-btn").onclick = () => syncBook(false);
    el("search-input").oninput = (e) => { searchQuery = e.target.value; renderSidebar(); renderNotes(); };
    window.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); el("search-input").focus(); } });
    window.addEventListener("focus", () => syncBook(true));

    el("upload-pdf-btn").onclick = () => el("pdf-input").click();
    el("pdf-input").onchange = (e) => handlePdfUpload(e.target.files[0]);

    el("doc-ai-pdf-btn").onclick = () => el("doc-ai-input").click();
    el("doc-ai-input").onchange = async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      const btn = el("doc-ai-pdf-btn");
      btn.disabled = true; btn.textContent = "Parsing via Doc AI...";
      try {
        const res = await fetch("/api/ai/doc-ai/parse", {
          method: "POST",
          headers: {
            "Content-Type": "application/pdf",
            "X-Filename": encodeURIComponent(file.name),
            "X-Language": encodeURIComponent(prefs.language),
            "X-Doc-Type": encodeURIComponent(el("doc-ai-type-select").value),
            "X-Mode": "review"
          },
          body: await file.arrayBuffer()
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || "Sarvam Doc AI failed.");
        await syncBook();
        if (data.proposals?.length) {
          activePrId = data.proposals[0].id;
          setView("pr");
          await renderPrView();
        }
        showToast(`Doc AI queued ${data.proposal_count || 0} chapter PR(s) for review.`, "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false; btn.textContent = "Smart PDF (Doc AI)"; el("doc-ai-input").value = "";
      }
    };

    el("new-chapter-btn").onclick = async () => {
      try {
        const created = await apiPost("/api/chapters", { title: "Untitled Chapter", content: "## Notes\n\nWrite your notes here...", section_id: "general", section_title: "General" });
        prefs.activeChapterId = created.id;
        savePrefs();
        chapterCache[created.id] = created;
        await syncBook();
        el("edit-title-input").value = created.title;
        el("edit-content-input").value = created.content;
        setView("editor");
      } catch (err) {
        showToast(err.message, "error");
      }
    };

    el("edit-toggle-btn").onclick = () => {
      const ch = activeChapterFull();
      if (!ch) return;
      if (activeView === "editor") { setView("reader"); renderReader(); }
      else { el("edit-title-input").value = ch.title; el("edit-content-input").value = ch.content; setView("editor"); }
    };

    el("save-edit-btn").onclick = async () => {
      const ch = activeChapterMeta();
      if (!ch) return;
      try {
        const updated = await apiPost("/api/chapters/update", { id: ch.id, title: el("edit-title-input").value.trim() || "Untitled Chapter", content: el("edit-content-input").value });
        chapterCache[ch.id] = updated;
        await syncBook();
        setView("reader");
        showToast("Saved chapter to disk.", "success");
      } catch (err) { showToast(err.message, "error"); }
    };

    el("cancel-edit-btn").onclick = () => { setView("reader"); renderReader(); };

    el("delete-chapter-btn").onclick = async () => {
      const ch = activeChapterMeta();
      if (!ch || !confirm(`Delete "${ch.title}" from chapters/?`)) return;
      try {
        await apiPost("/api/chapters/delete", { id: ch.id });
        delete chapterCache[ch.id];
        prefs.activeChapterId = null;
        savePrefs();
        await syncBook();
        setView("reader");
      } catch (err) { showToast(err.message, "error"); }
    };

    el("close-pr-view-btn").onclick = () => { setView("reader"); renderReader(); };
    el("edit-draft-btn").onclick = async () => {
      try {
        const pr = await apiGet(`/api/reviews/${encodeURIComponent(activePrId)}`);
        el("pr-draft-textarea").value = pr.proposedContent;
        el("pr-draft-editor").hidden = false;
      } catch (err) { showToast(err.message, "error"); }
    };
    el("cancel-draft-btn").onclick = () => { el("pr-draft-editor").hidden = true; };
    el("save-draft-btn").onclick = async () => {
      try {
        await apiPost("/api/reviews/update", { id: activePrId, proposed_content: el("pr-draft-textarea").value });
        await syncBook();
        await renderPrView();
        showToast("Draft updated and diff refreshed.", "success");
      } catch (err) { showToast(err.message, "error"); }
    };
    el("approve-pr-btn").onclick = async () => {
      try {
        const merged = await apiPost("/api/reviews/merge", { id: activePrId });
        prefs.activeChapterId = merged.chapterId;
        savePrefs();
        await syncBook();
        setView("reader");
        showToast("Pull request merged to chapters/ (backup saved).", "success");
      } catch (err) {
        if (String(err.message).includes("changed")) {
          if (confirm(`${err.message}\n\nForce merge anyway?`)) {
            const merged = await apiPost("/api/reviews/merge", { id: activePrId, force: true });
            prefs.activeChapterId = merged.chapterId;
            savePrefs();
            await syncBook();
            setView("reader");
            showToast("Force merged PR.", "success");
          }
        } else { showToast(err.message, "error"); }
      }
    };
    el("reject-pr-btn").onclick = async () => {
      try { await apiPost("/api/reviews/reject", { id: activePrId }); await syncBook(); setView("reader"); showToast("Proposal rejected."); }
      catch (err) { showToast(err.message, "error"); }
    };
    el("revert-pr-btn").onclick = async () => {
      try { await apiPost("/api/reviews/revert", { id: activePrId }); await syncBook(); setView("reader"); showToast("Reverted from backup.", "success"); }
      catch (err) { showToast(err.message, "error"); }
    };

    el("language-select").onchange = (e) => {
      prefs.language = e.target.value;
      savePrefs();
      populateVoices();
      renderReader();
    };
    el("translate-style-select").onchange = (e) => {
      prefs.translateStyle = e.target.value;
      savePrefs();
      renderReader();
    };
    el("voice-select").onchange = (e) => { prefs.speaker = e.target.value; savePrefs(); };
    el("pace-select").onchange = (e) => { prefs.pace = e.target.value; savePrefs(); };
    document.querySelectorAll("[data-reader-mode]").forEach((btn) => {
      btn.onclick = () => {
        prefs.readerMode = btn.dataset.readerMode;
        savePrefs();
        renderReader();
      };
    });
    el("theme-toggle").onclick = () => { prefs.theme = THEMES[(THEMES.indexOf(prefs.theme) + 1) % THEMES.length]; savePrefs(); applyTheme(); };

    async function runTranslateForView(ch) {
      if (!ch) return null;
      const btn = el("translate-view-btn");
      btn.disabled = true; btn.textContent = "Translating...";
      try {
        const data = await apiPost("/api/ai/translate", {
          chapter_id: ch.id,
          target_language: prefs.language,
          style: prefs.translateStyle || "code-mixed",
          create_pr: false
        });
        prefs.translations = prefs.translations || {};
        prefs.translations[translationKey(ch.id)] = {
          text: data.proposed_content,
          languageLabel: data.language_label,
          styleLabel: data.style_label,
          model: data.model,
          createdAt: new Date().toISOString()
        };
        if (prefs.readerMode === "original") prefs.readerMode = "split";
        savePrefs();
        renderReader();
        showToast(`Translated to ${data.language_label} (${data.style_label}) & cached offline.`, "success");
        return data.proposed_content;
      } catch (err) {
        showToast(err.message, "error");
        return null;
      } finally {
        btn.disabled = false; btn.textContent = "Translate";
      }
    }

    el("translate-view-btn").onclick = () => runTranslateForView(activeChapterFull());

    async function playTtsChunk(index) {
      if (!ttsChunks.length || index < 0 || index >= ttsChunks.length) return;
      ttsChunkIndex = index;
      ttsActive = true;
      el("audio-bar").hidden = false;
      el("tts-chunk-status").textContent = `${ttsChunkIndex + 1} / ${ttsChunks.length}`;
      el("tts-prev-btn").disabled = ttsChunkIndex === 0;
      el("tts-next-btn").disabled = ttsChunkIndex >= ttsChunks.length - 1;
      el("audio-label").textContent = `Synthesizing chunk ${ttsChunkIndex + 1}/${ttsChunks.length}...`;
      try {
        const data = await apiPost("/api/ai/tts", {
          text: ttsChunks[ttsChunkIndex],
          language: ttsLanguage,
          speaker: prefs.speaker,
          pace: Number(prefs.pace || 1.0)
        });
        if (!ttsActive) return;
        const audio = el("tts-audio");
        audio.src = `data:${data.mime_type};base64,${data.audio_base64}`;
        el("audio-label").textContent = `Bulbul TTS · ${data.speaker} · ${data.pace}x`;
        await audio.play().catch(() => {});
      } catch (err) {
        ttsActive = false;
        showToast(err.message, "error");
      }
    }

    el("tts-audio").onended = () => {
      if (ttsActive && ttsChunkIndex + 1 < ttsChunks.length) {
        playTtsChunk(ttsChunkIndex + 1);
      } else {
        ttsActive = false;
      }
    };
    el("tts-prev-btn").onclick = () => playTtsChunk(ttsChunkIndex - 1);
    el("tts-next-btn").onclick = () => playTtsChunk(ttsChunkIndex + 1);
    el("audio-close").onclick = () => {
      ttsActive = false;
      el("tts-audio").pause();
      el("audio-bar").hidden = true;
    };

    el("detect-lang-btn").onclick = async () => {
      const ch = activeChapterFull(); if (!ch) return;
      el("detect-lang-btn").disabled = true;
      try {
        const data = await apiPost("/api/ai/identify", { chapter_id: ch.id, text: ch.content });
        await syncBook();
        showToast(`Detected: ${data.language_label}`, "success");
      } catch (err) { showToast(err.message, "error"); }
      finally { el("detect-lang-btn").disabled = false; }
    };

    el("tts-btn").onclick = async () => {
      const ch = activeChapterFull(); if (!ch) return;
      const btn = el("tts-btn"); btn.disabled = true; btn.textContent = "Preparing...";
      try {
        let textToRead = ch.content;
        const cachedTr = getCachedTranslation(ch.id);
        const cachedExp = prefs.explanations[`${ch.id}::${prefs.language}`];
        if (prefs.language !== "en-IN") {
          if (cachedTr) {
            textToRead = cachedTr.text;
          } else if (cachedExp) {
            textToRead = cachedExp.text;
          } else {
            btn.textContent = "Translating...";
            const translated = await runTranslateForView(ch);
            if (!translated) return;
            textToRead = translated;
          }
        } else if (cachedTr && prefs.readerMode !== "original") {
          textToRead = cachedTr.text;
        }
        const split = await apiPost("/api/ai/tts-chunks", { text: textToRead });
        if (!split.chunks?.length) { showToast("Nothing to read aloud.", "error"); return; }
        ttsChunks = split.chunks;
        ttsLanguage = prefs.language;
        await playTtsChunk(0);
      } catch (err) { showToast(err.message, "error"); }
      finally { btn.disabled = false; btn.textContent = "Read Aloud"; }
    };

    el("generate-quiz-btn").onclick = async () => {
      const ch = activeChapterFull(); if (!ch) return;
      const btn = el("generate-quiz-btn"); btn.disabled = true; btn.textContent = "Generating...";
      try {
        const saved = await apiPost("/api/ai/quiz", { chapter_id: ch.id, num_questions: Number(el("quiz-count").value), language: prefs.language });
        activeQuizId = saved.id; quizAnswers = {}; quizSubmitted = false;
        await syncBook(); switchTab("quiz");
        showToast("Quiz saved to quizzes/quizzes.json for offline practice.", "success");
      } catch (err) { showToast(err.message, "error"); }
      finally { btn.disabled = false; btn.textContent = "Create Quiz from Chapter"; }
    };

    el("propose-edit-btn").onclick = async () => {
      const ch = activeChapterFull(); if (!ch) return;
      const btn = el("propose-edit-btn"); btn.disabled = true; btn.textContent = "Drafting PR...";
      try {
        const pr = await apiPost("/api/ai/propose-edit", { chapter_id: ch.id, instruction: el("pr-instruction-input").value.trim() });
        activePrId = pr.id;
        await syncBook(); setView("pr"); await renderPrView();
        showToast("PR saved to reviews/proposals/. Chapter untouched until approved.", "success");
      } catch (err) { showToast(err.message, "error"); }
      finally { btn.disabled = false; btn.textContent = "Generate Edit Proposal"; }
    };

    el("translate-pr-btn").onclick = async () => {
      const ch = activeChapterFull(); if (!ch) return;
      const btn = el("translate-pr-btn"); btn.disabled = true; btn.textContent = "Translating...";
      try {
        const pr = await apiPost("/api/ai/translate", {
          chapter_id: ch.id,
          target_language: prefs.language,
          style: prefs.translateStyle || "code-mixed",
          create_pr: true
        });
        activePrId = pr.id;
        await syncBook(); setView("pr"); await renderPrView();
        showToast("Translation PR queued in reviews/proposals/.", "success");
      } catch (err) { showToast(err.message, "error"); }
      finally { btn.disabled = false; btn.textContent = "Translate Chapter as PR"; }
    };

    el("explain-btn").onclick = async () => {
      const ch = activeChapterFull(); if (!ch) return;
      const btn = el("explain-btn"); btn.disabled = true; btn.textContent = "Explaining...";
      try {
        const data = await apiPost("/api/ai/explain", { chapter_id: ch.id, language: prefs.language, focus: el("explain-focus-input").value.trim() });
        prefs.explanations[`${ch.id}::${prefs.language}`] = { text: data.explanation, languageLabel: data.language_label, createdAt: new Date().toISOString() };
        savePrefs(); renderReader();
        showToast(`Explanation saved in ${data.language_label}.`, "success");
      } catch (err) { showToast(err.message, "error"); }
      finally { btn.disabled = false; btn.textContent = "Explain Chapter"; }
    };

    el("translit-btn").onclick = async () => {
      const text = el("translit-input").value.trim(); if (!text) return;
      el("translit-btn").disabled = true;
      try {
        const data = await apiPost("/api/ai/transliterate", { text, source_language: "auto", target_language: prefs.language });
        const out = el("translit-output"); out.hidden = false; out.textContent = data.transliterated_text;
      } catch (err) { showToast(err.message, "error"); }
      finally { el("translit-btn").disabled = false; }
    };

    document.querySelectorAll(".chip").forEach((chip) => { chip.onclick = () => { el("pr-instruction-input").value = chip.dataset.preset; }; });
    document.querySelectorAll(".tab").forEach((tab) => { tab.onclick = () => switchTab(tab.dataset.tab); });

    el("record-voice-btn").onclick = toggleRecording;
    el("upload-audio-btn").onclick = () => el("audio-input").click();
    el("audio-input").onchange = (e) => { const f = e.target.files[0]; if (f) transcribeAudioBlob(f, f.name); e.target.value = ""; };

    el("recall-record-btn").onclick = async () => {
      const btn = el("recall-record-btn");
      if (recallRecorder && recallRecorder.state === "recording") {
        recallRecorder.stop();
        btn.classList.remove("recording");
        return;
      }
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        recallChunks = [];
        recallRecorder = new MediaRecorder(stream);
        recallRecorder.ondataavailable = (e) => { if (e.data.size > 0) recallChunks.push(e.data); };
        recallRecorder.onstop = async () => {
          stream.getTracks().forEach((t) => t.stop());
          const blob = new Blob(recallChunks, { type: recallRecorder.mimeType || "audio/webm" });
          btn.disabled = true; btn.textContent = "Transcribing...";
          try {
            const res = await fetch("/api/ai/stt", {
              method: "POST",
              headers: {
                "Content-Type": blob.type || "audio/webm",
                "X-Filename": encodeURIComponent("recall_answer.webm"),
                "X-Language": encodeURIComponent(prefs.language),
                "X-Mode": "transcribe"
              },
              body: await blob.arrayBuffer()
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || "Transcription failed.");
            el("recall-answer-input").value = data.transcript;
            showToast("Spoken answer transcribed via Sarvam Saaras.", "success");
          } catch (err) {
            showToast(err.message, "error");
          } finally {
            btn.disabled = false; btn.textContent = "Record Answer";
          }
        };
        recallRecorder.start();
        btn.classList.add("recording");
        btn.textContent = "Stop Recording";
      } catch {
        showToast("Microphone unavailable. You can type your answer instead.", "error");
      }
    };

    el("recall-grade-btn").onclick = async () => {
      const ch = activeChapterFull(); if (!ch) return;
      const answer = el("recall-answer-input").value.trim();
      if (!answer) { showToast("Speak or type your answer first.", "error"); return; }
      const btn = el("recall-grade-btn"); btn.disabled = true; btn.textContent = "Grading...";
      try {
        const grade = await apiPost("/api/ai/grade-recall", {
          chapter_id: ch.id,
          question: el("recall-question-input").value.trim(),
          answer,
          language: prefs.language
        });
        const out = el("recall-grade-output");
        out.hidden = false;
        const badgeCls = grade.score >= 70 ? "badge-approved" : "badge-amber";
        const strengthsHtml = (grade.strengths || []).map((s) => `<li>${escapeHtml(s)}</li>`).join("");
        const missedHtml = (grade.missed_points || []).map((m) => `<li>${escapeHtml(m)}</li>`).join("");
        out.innerHTML = `
          <div class="saved-item-row">
            <span class="badge ${badgeCls}">Score: ${grade.score}/100</span>
            <span class="muted tiny">${escapeHtml(grade.language_label)}</span>
          </div>
          <p style="margin:6px 0"><strong>${escapeHtml(grade.verdict)}</strong></p>
          ${strengthsHtml ? `<div class="tiny muted"><strong>Strong:</strong></div><ul style="margin:4px 0 8px;padding-left:18px">${strengthsHtml}</ul>` : ""}
          ${missedHtml ? `<div class="tiny muted"><strong>Missed:</strong></div><ul style="margin:4px 0 8px;padding-left:18px">${missedHtml}</ul>` : ""}
          <p class="small"><strong>Ideal summary:</strong> ${escapeHtml(grade.improved_answer)}</p>
          ${grade.missed_points?.length ? `<button class="btn btn-secondary btn-sm btn-block" id="save-missed-note-btn" type="button">Save Missed Points as Mistake Note</button>` : ""}
        `;
        if (el("save-missed-note-btn")) {
          el("save-missed-note-btn").onclick = async () => {
            await apiPost("/api/notes", {
              tag: "Mistake",
              chapter_id: ch.id,
              chapter_title: ch.title,
              text: `Missed (${grade.score}/100): ${grade.missed_points.join("; ")}`
            });
            await syncBook();
            showToast("Saved missed points to notes/NOTES_LOG.md.", "success");
          };
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false; btn.textContent = "Grade Recall";
      }
    };

    el("add-note-btn").onclick = async () => {
      const ch = activeChapterMeta();
      const text = el("note-input").value.trim(); if (!text) return;
      try {
        await apiPost("/api/notes", { text, tag: el("note-tag-select").value, chapter_id: ch?.id || "", chapter_title: ch?.title || "General" });
        el("note-input").value = "";
        await syncBook();
      } catch (err) { showToast(err.message, "error"); }
    };

    el("export-notes-btn").onclick = () => {
      const lines = ["# Recall Notes Log", ""];
      for (const n of [...(book.notes || [])].reverse()) {
        lines.push(`- ${n.pinned ? "📌 " : ""}**[${n.tag || "Note"}]** (${n.chapterTitle || "General"}): ${n.text}`);
      }
      downloadFile("NOTES_LOG.md", lines.join("\n") + "\n");
    };

    el("export-pomodoro-btn").onclick = () => {
      const sessions = book.pomodoro?.sessions || [];
      const lines = ["# Recall Pomodoro Focus Log", "", `> Completed sessions: ${sessions.length}`, ""];
      for (const s of [...sessions].reverse()) lines.push(`- **${s.minutes}m** on *${s.chapterTitle || "Study Session"}* (${formatTime(s.completedAt)})`);
      downloadFile("POMODORO_LOG.md", lines.join("\n") + "\n");
    };

    document.querySelectorAll(".filter-btn").forEach((btn) => {
      btn.onclick = () => { noteFilter = btn.dataset.filter; document.querySelectorAll(".filter-btn").forEach((b) => b.classList.toggle("active", b === btn)); renderNotes(); };
    });

    el("timer-sound-toggle").onchange = async (e) => {
      try { await apiPost("/api/pomodoro/settings", { settings: { soundEnabled: e.target.checked } }); await syncBook(); } catch {}
    };

    document.querySelectorAll(".mode-btn").forEach((btn) => {
      btn.onclick = () => { clearInterval(timerInterval); timerInterval = null; timerMode = btn.dataset.mode; timerRemaining = TIMER_PRESETS[timerMode]; renderTimer(); };
    });

    el("timer-start-btn").onclick = () => {
      if (timerInterval) { clearInterval(timerInterval); timerInterval = null; renderTimer(); return; }
      timerInterval = setInterval(async () => {
        timerRemaining -= 1;
        if (timerRemaining <= 0) {
          clearInterval(timerInterval); timerInterval = null; playChime();
          if (timerMode === "focus") {
            const ch = activeChapterMeta();
            try { await apiPost("/api/pomodoro/log", { chapter_id: ch?.id || "", chapter_title: ch?.title || "Study Session", minutes: 25 }); await syncBook(); } catch {}
            showToast("Focus session logged to notes/POMODORO_LOG.md!", "success");
          } else { showToast("Break finished.", "success"); }
          timerRemaining = TIMER_PRESETS[timerMode];
        }
        renderTimer();
      }, 1000);
      renderTimer();
    };

    el("timer-reset-btn").onclick = () => { clearInterval(timerInterval); timerInterval = null; timerRemaining = TIMER_PRESETS[timerMode]; renderTimer(); };

    window.addEventListener("online", () => { checkHealth(); syncBook(true); });
    window.addEventListener("offline", checkHealth);
  }

  function registerServiceWorker() {
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").then((reg) => reg.update()).catch(() => {});
    }
  }

  populateLanguages();
  wireEvents();
  renderAll();
  checkHealth();
  syncBook(true);
  registerServiceWorker();
})();
