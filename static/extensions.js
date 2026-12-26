window.RecallExtensions = (() => {
  let tutorHistory = [];
  let tutorAudioUrl = null;
  let dictateRecorder = null;
  let dictateChunks = [];
  let tutorRecorder = null;
  let tutorChunks = [];

  function populateModels(el, prefs, models) {
    const sel = el("model-select");
    if (!sel || !Array.isArray(models) || !models.length) return;
    const current = prefs.model || "sarvam-105b";
    sel.innerHTML = "";
    for (const m of models) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.label || m.id;
      if (m.id === current) opt.selected = true;
      sel.appendChild(opt);
    }
    if (![...sel.options].some((o) => o.value === current)) {
      sel.value = models[0].id;
    }
  }

  function renderTutorThread(el, escapeHtml) {
    const box = el("tutor-thread");
    if (!box) return;
    if (!tutorHistory.length) {
      box.innerHTML = `<div class="muted tiny">Ask a question or click Speak Question to begin.</div>`;
      return;
    }
    box.innerHTML = tutorHistory
      .map((m) => `<div class="tutor-msg ${m.role === "user" ? "user" : "assistant"}">${escapeHtml(m.content)}</div>`)
      .join("");
    box.scrollTop = box.scrollHeight;
  }

  function playBase64Audio(audioEl, b64, mimeType, currentUrlSetter) {
    const binary = atob(b64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    const blob = new Blob([bytes], { type: mimeType || "audio/wav" });
    const url = URL.createObjectURL(blob);
    currentUrlSetter(url);
    audioEl.hidden = false;
    audioEl.src = url;
    audioEl.play().catch(() => {});
  }

  let cachedEl = null;
  let cachedEscape = null;

  function reset() {
    tutorHistory = [];
    if (tutorAudioUrl) {
      try { URL.revokeObjectURL(tutorAudioUrl); } catch {}
      tutorAudioUrl = null;
    }
    if (cachedEl) {
      renderTutorThread(cachedEl, cachedEscape || ((s) => String(s ?? "")));
      const ta = cachedEl("tutor-audio");
      if (ta) { ta.pause(); ta.removeAttribute("src"); ta.hidden = true; }
      const sel = cachedEl("studio-dict-select");
      if (sel) sel.innerHTML = `<option value="">None (default Bulbul pronunciation)</option>`;
      const prOut = cachedEl("prism-pr-output");
      if (prOut) { prOut.hidden = true; prOut.innerHTML = ""; }
      const hint = cachedEl("prism-note-hint");
      if (hint) { hint.hidden = true; hint.textContent = ""; }
      const badge = cachedEl("prism-triage-badge");
      if (badge) { badge.hidden = true; badge.textContent = ""; }
    }
  }

  function init(ctx) {
    const { el, getPrefs, prefs, savePrefs, apiGet, apiPost, authHeaders, activeChapterFull, getActivePrId, onApiError, showToast, escapeHtml } = ctx;
    const readPrefs = () => (typeof getPrefs === "function" ? getPrefs() : prefs);
    cachedEl = el;
    cachedEscape = escapeHtml;

    const modelSel = el("model-select");
    if (modelSel) {
      modelSel.onchange = (e) => {
        const p = readPrefs();
        p.model = e.target.value;
        savePrefs();
        el("model-name").textContent = p.model;
      };
    }

    const refreshModelsBtn = el("refresh-models-btn");
    if (refreshModelsBtn) {
      refreshModelsBtn.onclick = async () => {
        refreshModelsBtn.disabled = true;
        refreshModelsBtn.textContent = "...";
        try {
          const data = await apiGet("/api/ai/models?refresh=1");
          populateModels(el, readPrefs(), data.models || []);
          showToast(`Loaded ${(data.models || []).length} models (${data.source}).`, "success");
        } catch (err) {
          showToast(err.message, "error");
        } finally {
          refreshModelsBtn.disabled = false;
          refreshModelsBtn.textContent = "Refresh";
        }
      };
    }

    const triageBtn = el("prism-triage-btn");
    if (triageBtn) {
      triageBtn.onclick = async () => {
        const ch = activeChapterFull();
        if (!ch) return;
        triageBtn.disabled = true;
        triageBtn.textContent = "Triaging...";
        try {
          const r = await apiPost("/api/ai/prism/triage-chapter", { chapter_id: ch.id });
          const badge = el("prism-triage-badge");
          badge.hidden = false;
          badge.textContent = `Prism: ${r.difficulty_label} (${r.difficulty_score}/4) · ${r.study_mode} · ${r.latency_ms}ms`;
          showToast(`Study mode: ${r.study_mode} (${Math.round(r.study_mode_confidence * 100)}% conf)`, "success");
        } catch (err) {
          showToast(err.message, "error");
        } finally {
          triageBtn.disabled = false;
          triageBtn.textContent = "Prism Triage";
        }
      };
    }

    const prismTagBtn = el("prism-tag-btn");
    if (prismTagBtn) {
      prismTagBtn.onclick = async () => {
        const text = el("note-input").value.trim();
        if (!text) { showToast("Write or dictate a note first.", "error"); return; }
        prismTagBtn.disabled = true;
        prismTagBtn.textContent = "...";
        try {
          const r = await apiPost("/api/ai/prism/classify-note", { text });
          el("note-tag-select").value = r.tag;
          const hint = el("prism-note-hint");
          hint.hidden = false;
          hint.textContent = `Prism: ${r.tag} (${Math.round(r.confidence * 100)}% conf) · revisit ${Math.round(r.needs_review_prob * 100)}% · ${r.latency_ms}ms`;
          showToast(`Auto-tagged as ${r.tag}.`, "success");
        } catch (err) {
          showToast(err.message, "error");
        } finally {
          prismTagBtn.disabled = false;
          prismTagBtn.textContent = "Auto-tag (Prism)";
        }
      };
    }

    const prismPrBtn = el("prism-pr-btn");
    if (prismPrBtn) {
      prismPrBtn.onclick = async () => {
        const pid = getActivePrId();
        if (!pid) return;
        prismPrBtn.disabled = true;
        prismPrBtn.textContent = "Checking...";
        try {
          const r = await apiPost("/api/ai/prism/review-pr", { proposal_id: pid });
          const out = el("prism-pr-output");
          out.hidden = false;
          out.innerHTML = `<strong>Sarvam Prism (${r.latency_ms}ms):</strong> Risk <strong>${escapeHtml(r.risk_label)}</strong> (${r.risk_score}/4) · Scope: <strong>${escapeHtml(r.scope)}</strong> · Safe to merge: <strong>${Math.round(r.safe_to_merge_prob * 100)}%</strong>`;
        } catch (err) {
          showToast(err.message, "error");
        } finally {
          prismPrBtn.disabled = false;
          prismPrBtn.textContent = "Prism Check";
        }
      };
    }

    const dictateBtn = el("dictate-note-btn");
    if (dictateBtn) {
      dictateBtn.onclick = async () => {
        if (dictateRecorder && dictateRecorder.state === "recording") {
          dictateRecorder.stop();
          dictateBtn.classList.remove("recording");
          return;
        }
        try {
          const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
          dictateChunks = [];
          dictateRecorder = new MediaRecorder(stream);
          dictateRecorder.ondataavailable = (e) => { if (e.data.size > 0) dictateChunks.push(e.data); };
          dictateRecorder.onstop = async () => {
            stream.getTracks().forEach((t) => t.stop());
            const blob = new Blob(dictateChunks, { type: dictateRecorder.mimeType || "audio/webm" });
            dictateBtn.disabled = true;
            dictateBtn.textContent = "Dictating...";
            try {
              const ch = activeChapterFull();
              const res = await fetch("/api/ai/dictate", {
                method: "POST",
                credentials: "same-origin",
                headers: authHeaders({
                  "Content-Type": blob.type || "audio/webm",
                  "X-Filename": encodeURIComponent("note_dictate.webm"),
                  "X-Language": encodeURIComponent(readPrefs().language),
                  "X-Preset": "clean",
                  "X-Chapter-Id": encodeURIComponent(ch?.id || "")
                }),
                body: await blob.arrayBuffer()
              });
              const data = await res.json().catch(() => ({}));
              if (!res.ok) {
                if (typeof onApiError === "function") onApiError(data, res.status);
                throw new Error(data.error || "Sarvam Dictate failed.");
              }
              const box = el("note-input");
              box.value = box.value ? `${box.value}\n${data.text}` : data.text;
              const fixCount = (data.corrections || []).length;
              const hint = el("prism-note-hint");
              hint.hidden = false;
              hint.textContent = fixCount
                ? `Dictate applied ${fixCount} vocab fix(es): ${data.corrections.map((c) => `${c.heard}→${c.wrote}`).join(", ")}`
                : `Dictate cleaned (${data.vocabulary_count || 0} chapter terms active).`;
              showToast("Clean note dictated via Sarvam Dictate.", "success");
            } catch (err) {
              showToast(err.message, "error");
            } finally {
              dictateBtn.disabled = false;
              dictateBtn.textContent = "Dictate (Clean)";
            }
          };
          dictateRecorder.start();
          dictateBtn.classList.add("recording");
          dictateBtn.textContent = "Stop Dictate";
        } catch {
          showToast("Microphone unavailable.", "error");
        }
      };
    }

    async function sendTutorTurn() {
      const ch = activeChapterFull();
      if (!ch) { showToast("Open a chapter first.", "error"); return; }
      const input = el("tutor-input");
      const text = input.value.trim();
      if (!text) return;
      const sendBtn = el("tutor-send-btn");
      sendBtn.disabled = true;
      sendBtn.textContent = "Thinking...";
      try {
        const p = readPrefs();
        const res = await apiPost("/api/ai/voice-tutor", {
          chapter_id: ch.id,
          user_text: text,
          history: tutorHistory,
          language: p.language,
          speaker: p.speaker,
          pace: Number(p.pace || 1.0),
          model: p.model || "sarvam-105b-conversations",
          synthesize: el("tutor-speak-toggle").checked,
          dict_id: p.dictId || ""
        });
        input.value = "";
        tutorHistory = res.history || [];
        renderTutorThread(el, escapeHtml);
        if (res.audio_base64) {
          playBase64Audio(el("tutor-audio"), res.audio_base64, res.mime_type, (u) => {
            if (tutorAudioUrl) URL.revokeObjectURL(tutorAudioUrl);
            tutorAudioUrl = u;
          });
        }
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        sendBtn.disabled = false;
        sendBtn.textContent = "Send Turn";
      }
    }

    if (el("tutor-send-btn")) el("tutor-send-btn").onclick = sendTutorTurn;
    if (el("tutor-clear-btn")) {
      el("tutor-clear-btn").onclick = () => {
        tutorHistory = [];
        renderTutorThread(el, escapeHtml);
        el("tutor-audio").hidden = true;
      };
    }
    if (el("tutor-mic-btn")) {
      const micBtn = el("tutor-mic-btn");
      micBtn.onclick = async () => {
        if (tutorRecorder && tutorRecorder.state === "recording") {
          tutorRecorder.stop();
          micBtn.classList.remove("recording");
          return;
        }
        try {
          const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
          tutorChunks = [];
          tutorRecorder = new MediaRecorder(stream);
          tutorRecorder.ondataavailable = (e) => { if (e.data.size > 0) tutorChunks.push(e.data); };
          tutorRecorder.onstop = async () => {
            stream.getTracks().forEach((t) => t.stop());
            const blob = new Blob(tutorChunks, { type: tutorRecorder.mimeType || "audio/webm" });
            micBtn.disabled = true;
            micBtn.textContent = "Listening...";
            try {
              const res = await fetch("/api/ai/stt", {
                method: "POST",
                credentials: "same-origin",
                headers: authHeaders({
                  "Content-Type": blob.type || "audio/webm",
                  "X-Filename": encodeURIComponent("tutor_q.webm"),
                  "X-Language": encodeURIComponent(readPrefs().language),
                  "X-Mode": "transcribe"
                }),
                body: await blob.arrayBuffer()
              });
              const data = await res.json().catch(() => ({}));
              if (!res.ok) {
                if (typeof onApiError === "function") onApiError(data, res.status);
                throw new Error(data.error || "STT failed.");
              }
              el("tutor-input").value = data.transcript;
              await sendTutorTurn();
            } catch (err) {
              showToast(err.message, "error");
            } finally {
              micBtn.disabled = false;
              micBtn.textContent = "Speak Question";
            }
          };
          tutorRecorder.start();
          micBtn.classList.add("recording");
          micBtn.textContent = "Stop";
        } catch {
          showToast("Microphone unavailable.", "error");
        }
      };
    }

    if (el("studio-load-dicts-btn")) {
      el("studio-load-dicts-btn").onclick = async () => {
        try {
          const data = await apiGet("/api/ai/studio/pronunciations");
          const sel = el("studio-dict-select");
          sel.innerHTML = `<option value="">None (default Bulbul pronunciation)</option>`;
          for (const d of data.dictionaries || []) {
            const id = d.dictionary_id || d.id || "";
            if (!id) continue;
            const opt = document.createElement("option");
            opt.value = id;
            opt.textContent = `Dictionary ${id.slice(0, 12)}`;
            if (id === readPrefs().dictId) opt.selected = true;
            sel.appendChild(opt);
          }
          showToast(`Found ${data.dictionary_count || 0} pronunciation dict(s).`, "success");
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }

    if (el("studio-dict-select")) {
      el("studio-dict-select").onchange = (e) => {
        readPrefs().dictId = e.target.value;
        savePrefs();
      };
    }

    if (el("studio-create-dict-btn")) {
      el("studio-create-dict-btn").onclick = async () => {
        const lines = el("studio-dict-input").value.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
        const pronunciations = {};
        for (const line of lines) {
          const idx = line.indexOf("=");
          if (idx > 0) pronunciations[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
        }
        if (!Object.keys(pronunciations).length) {
          showToast("Enter term=spoken pairs, one per line.", "error");
          return;
        }
        try {
          const created = await apiPost("/api/ai/studio/pronunciations", {
            language_code: readPrefs().language,
            pronunciations
          });
          readPrefs().dictId = created.dictionary_id || "";
          savePrefs();
          if (el("studio-load-dicts-btn")) el("studio-load-dicts-btn").click();
          showToast(`Saved pronunciation dictionary (${created.word_count} terms).`, "success");
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }
  }

  return { init, populateModels, reset };
})();
