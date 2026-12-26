(function (global) {
  const DB_NAME = "recall_db";
  let currentDbName = DB_NAME;
  const DB_VERSION = 1;
  const STORES = ["meta", "chapters", "ai_cache", "outbox"];

  const memory = {
    meta: new Map(),
    chapters: new Map(),
    ai_cache: new Map(),
    outbox: new Map()
  };

  let dbPromise = null;
  let dbInstance = null;
  let useMemoryOnly = false;

  function setUserScope(userId) {
    const safe = String(userId || "").replace(/[^a-zA-Z0-9_-]/g, "");
    const nextName = safe ? `${DB_NAME}_${safe}` : DB_NAME;
    if (nextName === currentDbName) return;
    if (dbInstance) {
      try { dbInstance.close(); } catch {}
      dbInstance = null;
    }
    dbPromise = null;
    currentDbName = nextName;
    STORES.forEach((s) => memory[s].clear());
  }

  async function clearCurrentUserData() {
    STORES.forEach((s) => memory[s].clear());
    const db = await openDb();
    if (!db) return;
    for (const storeName of STORES) {
      await new Promise((resolve) => {
        try {
          const tx = db.transaction(storeName, "readwrite");
          tx.objectStore(storeName).clear();
          tx.oncomplete = () => resolve();
          tx.onerror = () => resolve();
        } catch {
          resolve();
        }
      });
    }
  }

  function openDb() {
    if (useMemoryOnly) return Promise.resolve(null);
    if (dbPromise) return dbPromise;
    if (typeof indexedDB === "undefined") {
      useMemoryOnly = true;
      return Promise.resolve(null);
    }
    const targetName = currentDbName;
    dbPromise = new Promise((resolve) => {
      try {
        const req = indexedDB.open(targetName, DB_VERSION);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains("meta")) db.createObjectStore("meta");
          if (!db.objectStoreNames.contains("chapters")) db.createObjectStore("chapters", { keyPath: "id" });
          if (!db.objectStoreNames.contains("ai_cache")) db.createObjectStore("ai_cache", { keyPath: "key" });
          if (!db.objectStoreNames.contains("outbox")) db.createObjectStore("outbox", { keyPath: "id" });
        };
        req.onsuccess = () => {
          dbInstance = req.result;
          resolve(req.result);
        };
        req.onerror = () => {
          useMemoryOnly = true;
          resolve(null);
        };
      } catch {
        useMemoryOnly = true;
        resolve(null);
      }
    });
    return dbPromise;
  }

  async function idbGet(storeName, key) {
    const db = await openDb();
    if (!db) return memory[storeName]?.get(key) ?? null;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(storeName, "readonly");
        const req = tx.objectStore(storeName).get(key);
        req.onsuccess = () => resolve(req.result ?? null);
        req.onerror = () => resolve(null);
      } catch {
        resolve(null);
      }
    });
  }

  async function idbPut(storeName, value, key) {
    const db = await openDb();
    if (!db) {
      const k = key !== undefined ? key : (value.id ?? value.key);
      memory[storeName]?.set(k, value);
      return;
    }
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(storeName, "readwrite");
        const store = tx.objectStore(storeName);
        if (key !== undefined) store.put(value, key);
        else store.put(value);
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
      } catch {
        resolve();
      }
    });
  }

  async function idbDelete(storeName, key) {
    const db = await openDb();
    if (!db) {
      memory[storeName]?.delete(key);
      return;
    }
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(storeName, "readwrite");
        tx.objectStore(storeName).delete(key);
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
      } catch {
        resolve();
      }
    });
  }

  async function idbGetAll(storeName) {
    const db = await openDb();
    if (!db) return Array.from(memory[storeName]?.values() || []);
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(storeName, "readonly");
        const req = tx.objectStore(storeName).getAll();
        req.onsuccess = () => resolve(Array.isArray(req.result) ? req.result : []);
        req.onerror = () => resolve([]);
      } catch {
        resolve([]);
      }
    });
  }

  async function migrateFromLocalStorage() {
    if (typeof localStorage === "undefined") return;
    try {
      const rawBook = localStorage.getItem("recall_disk_cache_v2");
      if (rawBook) {
        const parsed = JSON.parse(rawBook);
        if (parsed && typeof parsed === "object") {
          const existing = await idbGet("meta", "book");
          if (!existing) await idbPut("meta", parsed, "book");
        }
        localStorage.removeItem("recall_disk_cache_v2");
      }

      const toRemove = [];
      for (let i = 0; i < localStorage.length; i += 1) {
        const key = localStorage.key(i);
        if (key && key.startsWith("recall_ch_")) {
          const raw = localStorage.getItem(key);
          try {
            const ch = JSON.parse(raw || "null");
            if (ch && ch.id) await idbPut("chapters", ch);
          } catch {}
          toRemove.push(key);
        }
      }
      toRemove.forEach((k) => localStorage.removeItem(k));

      const rawPrefs = localStorage.getItem("recall_prefs_v2");
      if (rawPrefs) {
        const prefs = JSON.parse(rawPrefs);
        let changed = false;
        if (prefs.translations && typeof prefs.translations === "object") {
          for (const [k, v] of Object.entries(prefs.translations)) {
            await idbPut("ai_cache", { key: `tr::${k}`, kind: "translation", ...v });
          }
          delete prefs.translations;
          changed = true;
        }
        if (prefs.explanations && typeof prefs.explanations === "object") {
          for (const [k, v] of Object.entries(prefs.explanations)) {
            await idbPut("ai_cache", { key: `exp::${k}`, kind: "explanation", ...v });
          }
          delete prefs.explanations;
          changed = true;
        }
        if (changed) localStorage.setItem("recall_prefs_v2", JSON.stringify(prefs));
      }
    } catch {}
  }

  function base64ToBlob(b64, mimeType = "audio/wav") {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
    return new Blob([bytes], { type: mimeType });
  }

  async function searchOffline(query, book, limit = 12) {
    const tokens = String(query || "").toLowerCase().split(/\s+/).filter(Boolean);
    if (!tokens.length) return { chapters: [], notes: [], quizzes: [], proposals: [], engine: "offline-idb" };

    const chapters = await idbGetAll("chapters");
    const chapHits = [];
    for (const ch of chapters) {
      const title = String(ch.title || "");
      const body = String(ch.content || "");
      const hay = `${title}\n${ch.sectionTitle || ""}\n${body}`.toLowerCase();
      if (tokens.every((t) => hay.includes(t))) {
        const idx = body.toLowerCase().indexOf(tokens[0]);
        const start = Math.max(0, idx - 50);
        const snippet = idx >= 0 ? body.slice(start, start + 160).replace(/\s+/g, " ") : "";
        chapHits.push({ id: ch.id, title, sectionTitle: ch.sectionTitle || "", snippet, score: title.toLowerCase().includes(tokens[0]) ? 10 : 1 });
      }
    }
    chapHits.sort((a, b) => b.score - a.score);

    const noteHits = (book?.notes || []).filter((n) => {
      const hay = `${n.text || ""} ${n.tag || ""} ${n.chapterTitle || ""}`.toLowerCase();
      return tokens.every((t) => hay.includes(t));
    });
    const quizHits = (book?.quizzes || []).filter((q) => {
      const qText = (q.questions || []).map((item) => `${item.question} ${(item.options || []).join(" ")} ${item.explanation}`).join(" ");
      const hay = `${q.title || ""} ${qText}`.toLowerCase();
      return tokens.every((t) => hay.includes(t));
    });
    const propHits = (book?.proposals || []).filter((p) => {
      const hay = `${p.summary || ""} ${p.rationale || ""}`.toLowerCase();
      return tokens.every((t) => hay.includes(t));
    });

    return {
      chapters: chapHits.slice(0, limit),
      notes: noteHits.slice(0, limit),
      quizzes: quizHits.slice(0, limit),
      proposals: propHits.slice(0, limit),
      engine: "offline-idb"
    };
  }

  const api = {
    STORES,
    setUserScope,
    clearCurrentUserData,
    openDb,
    migrateFromLocalStorage,
    getBook: () => idbGet("meta", "book"),
    saveBook: (book) => idbPut("meta", book, "book"),
    getChapter: (id) => idbGet("chapters", id),
    saveChapter: (chapter) => idbPut("chapters", chapter),
    deleteChapter: (id) => idbDelete("chapters", id),
    getAllChapters: () => idbGetAll("chapters"),
    getAiCache: (key) => idbGet("ai_cache", key),
    saveAiCache: (entry) => idbPut("ai_cache", entry),
    deleteAiCache: (key) => idbDelete("ai_cache", key),
    listOutbox: () => idbGetAll("outbox"),
    putOutbox: (item) => idbPut("outbox", item),
    deleteOutbox: (id) => idbDelete("outbox", id),
    base64ToBlob,
    searchOffline
  };

  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (global) global.RecallDB = api;
})(typeof window !== "undefined" ? window : globalThis);
