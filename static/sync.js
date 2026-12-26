(function (global) {
  const MAX_ATTEMPTS = 5;
  const BASE_DELAY_MS = 2000;
  const MAX_DELAY_MS = 60000;

  function computeBackoffMs(attempts, jitterRatio = Math.random()) {
    const exp = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * Math.pow(2, Math.max(0, attempts - 1)));
    const jitter = Math.floor(exp * 0.25 * Math.max(0, Math.min(1, jitterRatio)));
    return Math.min(MAX_DELAY_MS, exp + jitter);
  }

  function classifyError(status, isNetworkError = false) {
    if (isNetworkError || status === 0 || status === 429 || status >= 500) return "retry";
    if (status === 401) return "auth_paused";
    if (status === 409) return "conflict";
    if (status >= 400 && status < 500) return "dead_letter";
    return "retry";
  }

  function makeIdempotencyKey() {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    return `idem-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
  }

  function isOnline() {
    if (typeof navigator === "undefined") return true;
    return navigator.onLine !== false;
  }

  function createSyncQueue({ db, sendRequest, onChange, onAuthRequired, onSynced }) {
    let inFlight = null;
    let timer = null;
    let items = [];

    async function load() {
      items = (await db.listOutbox()).sort((a, b) => a.createdAt - b.createdAt);
      emit();
      return items;
    }

    function emit() {
      if (typeof onChange === "function") onChange([...items]);
    }

    function scheduleNext() {
      clearTimeout(timer);
      const pending = items.filter((i) => i.status === "pending");
      if (!pending.length) return;
      const earliest = Math.min(...pending.map((i) => i.nextRetryAt || Date.now()));
      const wait = Math.max(500, earliest - Date.now());
      timer = setTimeout(() => flush(), wait);
    }

    async function enqueue({ label, path, payload, method = "POST", idempotencyKey, autoFlush = true }) {
      const item = {
        id: makeIdempotencyKey(),
        idempotencyKey: idempotencyKey || makeIdempotencyKey(),
        label: label || path,
        path,
        method,
        payload,
        status: "pending",
        attempts: 0,
        lastError: "",
        createdAt: Date.now(),
        nextRetryAt: Date.now()
      };
      items.push(item);
      await db.putOutbox(item);
      emit();
      if (autoFlush && isOnline()) {
        flush();
      }
      return item;
    }

    async function retryItem(id) {
      const item = items.find((i) => i.id === id);
      if (!item) return;
      item.status = "pending";
      item.attempts = 0;
      item.lastError = "";
      item.nextRetryAt = Date.now();
      await db.putOutbox(item);
      emit();
      await flush();
    }

    async function discardItem(id) {
      items = items.filter((i) => i.id !== id);
      await db.deleteOutbox(id);
      emit();
    }

    async function runFlush(force = false) {
      let syncedAny = false;
      try {
        const now = Date.now();
        for (const item of [...items]) {
          if (item.status !== "pending") continue;
          if (!force && item.nextRetryAt > now) continue;

          item.status = "syncing";
          item.attempts += 1;
          await db.putOutbox(item);
          emit();

          try {
            await sendRequest(item.path, item.payload, {
              method: item.method,
              idempotencyKey: item.idempotencyKey
            });
            items = items.filter((i) => i.id !== item.id);
            await db.deleteOutbox(item.id);
            syncedAny = true;
            emit();
          } catch (err) {
            const status = Number(err?.status || 0);
            const kind = classifyError(status, !status);
            item.lastError = err?.message || "Sync failed.";

            if (kind === "auth_paused") {
              item.status = "pending";
              item.attempts = Math.max(0, item.attempts - 1);
              item.nextRetryAt = Date.now() + 10000;
              await db.putOutbox(item);
              emit();
              if (typeof onAuthRequired === "function") onAuthRequired();
              break;
            }
            if (kind === "conflict") {
              item.status = "conflict";
            } else if (kind === "dead_letter" || item.attempts >= MAX_ATTEMPTS) {
              item.status = "failed";
            } else {
              item.status = "pending";
              item.nextRetryAt = Date.now() + computeBackoffMs(item.attempts);
            }
            await db.putOutbox(item);
            emit();
          }
        }
      } finally {
        scheduleNext();
        if (syncedAny && typeof onSynced === "function") onSynced();
      }
    }

    async function flush(force = false) {
      if (!isOnline()) return;
      if (inFlight) {
        await inFlight;
        if (!items.some((i) => i.status === "pending" && (force || i.nextRetryAt <= Date.now()))) {
          return;
        }
      }
      inFlight = runFlush(force);
      try {
        await inFlight;
      } finally {
        inFlight = null;
      }
    }

    function summary() {
      return {
        total: items.length,
        pending: items.filter((i) => i.status === "pending" || i.status === "syncing").length,
        conflicts: items.filter((i) => i.status === "conflict").length,
        failed: items.filter((i) => i.status === "failed").length,
        items: [...items]
      };
    }

    function dispose() {
      clearTimeout(timer);
      timer = null;
    }

    return { load, enqueue, flush, retryItem, discardItem, summary, dispose };
  }

  const api = { MAX_ATTEMPTS, computeBackoffMs, classifyError, makeIdempotencyKey, createSyncQueue };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (global) global.RecallSync = api;
})(typeof window !== "undefined" ? window : globalThis);
