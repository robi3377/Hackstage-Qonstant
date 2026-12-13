// Afterglow resumable uploader.
//
// - Sends a video in chunks (2 MB, the size the server asks for) with PUT ?offset=N.
// - Before sending, and after every failure, it asks the server how many bytes it
//   has (GET /api/uploads/{id}) and continues from exactly that byte. The server
//   keeps the bytes of a chunk that was cut off, so nothing that arrived is re-sent.
// - Offline (or during a simulated signal drop) it waits and continues when the
//   connection is back. A connection that goes silent is detected and restarted.
// - The queue and the files are kept in IndexedDB, so a reload or a closed tab
//   resumes too. If the browser refuses to store the file, the fan is asked to
//   pick the same video again and the upload continues where it stopped.
(function (global) {
  "use strict";

  const STALL_MS = 20000;              // no upload progress for this long = dead connection
  const REQUEST_TIMEOUT_MS = 20000;    // JSON requests
  const BACKOFF_S = [1, 2, 4, 8, 15];

  // ---------------------------------------------------------------- IndexedDB
  let dbPromise = null;

  function openDb() {
    return new Promise((resolve, reject) => {
      if (!global.indexedDB) return reject(new Error("IndexedDB is not available"));
      const req = indexedDB.open("afterglow", 1);
      req.onupgradeneeded = () => {
        req.result.createObjectStore("uploads", { keyPath: "key" });
        req.result.createObjectStore("files");
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
      req.onblocked = () => reject(new Error("IndexedDB is blocked"));
    });
  }

  function idb(storeName, mode, fn) {
    dbPromise = dbPromise || openDb();
    return dbPromise.then((db) => new Promise((resolve, reject) => {
      const tx = db.transaction(storeName, mode);
      const req = fn(tx.objectStore(storeName));
      let result;
      if (req) req.onsuccess = () => { result = req.result; };
      tx.oncomplete = () => resolve(result);
      tx.onerror = tx.onabort = () => reject(tx.error || new Error("IndexedDB error"));
    }));
  }

  // ------------------------------------------------------------------- errors
  class HttpError extends Error {
    constructor(status, body) {
      const detail = body && body.detail;
      super(typeof detail === "string" ? detail : status >= 500 ? "The server ran into a problem. Tap Retry in a moment."
        : "The server did not accept this upload. Tap Retry, or Remove and upload the clip again.");
      this.status = status;
      this.body = body || {};
    }
  }
  class NetworkError extends Error {}

  function parse(text) {
    try { return JSON.parse(text || "{}"); } catch (_) { return {}; }
  }

  // ----------------------------------------------------------------- uploader
  class Uploader {
    constructor({ owner, getToken, onChange, onClip, onAuthError }) {
      this.owner = owner;
      this.getToken = getToken;
      this.onChange = onChange || (() => {});
      this.onClip = onClip || (() => {});
      this.onAuthError = onAuthError || (() => {});
      this.items = [];
      this.running = false;
      this.stopped = false;
      this.forcedOfflineUntil = 0;
      this.xhr = null;
      this.fetchCtl = null;
      this.sleepers = [];
      this.frame = 0;
      this._online = () => this.wake();
      this._offline = () => { this.abortCurrent(); this.emit(); };
      global.addEventListener("online", this._online);
      global.addEventListener("offline", this._offline);
    }

    get online() { return navigator.onLine && Date.now() >= this.forcedOfflineUntil; }
    get simulatedDrop() { return Date.now() < this.forcedOfflineUntil; }

    offlineMessage() {
      return this.simulatedDrop
        ? "Simulated signal drop. Will continue automatically."
        : "You're offline. Will continue automatically when you're back.";
    }

    emit() { this.onChange(this.items); }

    emitSoon() {
      if (this.frame) return;
      this.frame = requestAnimationFrame(() => { this.frame = 0; this.emit(); });
    }

    destroy() {
      this.stopped = true;
      this.abortCurrent();
      this.wake();
      global.removeEventListener("online", this._online);
      global.removeEventListener("offline", this._offline);
    }

    // Wait until wake() (back online, new file, ...) or `ms` milliseconds.
    sleep(ms) {
      return new Promise((resolve) => {
        const done = () => { clearTimeout(timer); resolve(); };
        const timer = ms ? setTimeout(done, ms) : null;
        this.sleepers.push(done);
      });
    }

    wake() {
      const sleepers = this.sleepers;
      this.sleepers = [];
      sleepers.forEach((done) => done());
    }

    abortCurrent() {
      if (this.xhr) this.xhr.abort();
      if (this.fetchCtl) this.fetchCtl.abort();
    }

    // Demo: cut the connection in the middle of a chunk, stay offline for `ms`.
    simulateDrop(ms) {
      this.forcedOfflineUntil = Date.now() + ms;
      this.abortCurrent();
      this.emit();
      setTimeout(() => { this.wake(); this.emit(); }, ms + 50);
    }

    // --------------------------------------------------------------- queue
    async restore() {
      let records = [];
      try { records = (await idb("uploads", "readonly", (s) => s.getAll())) || []; } catch (_) { return; }
      for (const rec of records) {
        if (rec.owner !== this.owner || this.items.some((i) => i.key === rec.key)) continue;
        let file = null;
        try { file = (await idb("files", "readonly", (s) => s.get(rec.key))) || null; } catch (_) { /* none */ }
        this.items.push(Object.assign({}, rec, {
          file, received: 0, inflight: 0, retries: 0, resumes: [],
          status: file ? "queued" : "needs-file",
          message: file ? "" : "Pick this video again to continue where it stopped.",
          persisted: !!file, reloaded: true,
        }));
      }
      this.emit();
      this.pump();
    }

    async add(file, meta) {
      const fingerprint = `${file.name}|${file.size}|${file.lastModified}`;
      const waiting = this.items.find((i) => i.fingerprint === fingerprint && i.status === "needs-file");
      if (waiting) {                        // the same video, picked again after a reload
        waiting.file = file;
        waiting.status = "queued";
        waiting.message = "";
        this.emit();
        this.wake();
        this.pump();
        return waiting;
      }
      const item = {
        key: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        owner: this.owner, fingerprint, file,
        name: file.name || "clip.mp4", size: file.size, type: file.type || "video/mp4",
        lastModified: file.lastModified || Date.now(), meta: meta || {},
        uploadId: null, chunkSize: 0, received: 0, inflight: 0, retries: 0, resumes: [],
        status: "queued", message: "", persisted: false, createdAt: new Date().toISOString(),
      };
      this.items.push(item);
      this.emit();
      try {
        await idb("files", "readwrite", (s) => s.put(file, item.key));
        item.persisted = true;
      } catch (_) {
        item.persisted = false;             // still uploads; only a reload would need a re-pick
        item.persistFailed = true;
      }
      await this.saveMeta(item);
      this.emit();
      this.wake();
      this.pump();
      return item;
    }

    async saveMeta(item) {
      const rec = {
        key: item.key, owner: item.owner, fingerprint: item.fingerprint, name: item.name, size: item.size,
        type: item.type, lastModified: item.lastModified, meta: item.meta, uploadId: item.uploadId,
        createdAt: item.createdAt,
      };
      try { await idb("uploads", "readwrite", (s) => s.put(rec)); } catch (_) { /* memory only */ }
    }

    async forget(item) {
      try { await idb("uploads", "readwrite", (s) => s.delete(item.key)); } catch (_) { /* ignore */ }
      try { await idb("files", "readwrite", (s) => s.delete(item.key)); } catch (_) { /* ignore */ }
    }

    async remove(item) {
      if (this.current === item) this.abortCurrent();
      this.items = this.items.filter((i) => i !== item);
      await this.forget(item);
      if (item.uploadId && item.status !== "done" && navigator.onLine) {
        this.api("DELETE", `/api/uploads/${item.uploadId}`).catch(() => {});
      }
      this.emit();
    }

    retry(item) {
      item.status = "queued";
      item.message = "";
      item.retries = 0;
      this.emit();
      this.wake();
      this.pump();
    }

    // ---------------------------------------------------------------- loop
    async pump() {
      if (this.running || this.stopped) return;
      this.running = true;
      try {
        while (!this.stopped) {
          const item = this.items.find((i) => ["queued", "waiting", "uploading", "checking"].includes(i.status));
          if (!item) break;
          if (!this.online) {
            item.status = "waiting";
            item.message = this.offlineMessage();
            this.emit();
            // Woken by the "online" event; the timeout is a safety net for browsers that miss it.
            await this.sleep(this.simulatedDrop ? this.forcedOfflineUntil - Date.now() + 50 : 15000);
            continue;
          }
          this.current = item;
          try {
            await this.process(item);
          } catch (err) {
            if (this.stopped || !this.items.includes(item)) break;
            if (err instanceof NetworkError) {
              const wait = BACKOFF_S[Math.min(item.retries, BACKOFF_S.length - 1)];
              item.retries += 1;
              item.status = "waiting";
              item.message = this.online ? `Connection lost. Trying again in ${wait} s.` : this.offlineMessage();
              this.emit();
              if (this.online) await this.sleep(wait * 1000);   // offline: the loop above waits
            } else if (err.status === 401) {
              item.status = "waiting";
              item.message = "Log in again to continue.";
              this.emit();
              this.onAuthError();
              break;
            } else {
              item.status = "failed";
              item.message = err.message || "Upload failed.";
              item.permanent = err.status === 422 || err.status === 415 || err.status === 413;
              this.emit();
              if (item.permanent) await this.forget(item);
            }
          } finally {
            this.current = null;
          }
        }
      } finally {
        this.running = false;
      }
    }

    async process(item) {
      item.status = "uploading";
      item.syncing = true;                  // until the server says where to continue
      item.message = "";
      this.emit();
      if (!item.uploadId) {
        const up = await this.api("POST", "/api/uploads", Object.assign({
          filename: item.name, total_bytes: item.size, mime_type: item.type,
        }, item.meta));
        item.uploadId = up.id;
        item.chunkSize = up.chunk_size;
        await this.saveMeta(item);
      }
      // The server is the source of truth for where to continue.
      const state = await this.api("GET", `/api/uploads/${item.uploadId}`);
      if (state.status === "cancelled" || state.status === "failed") {
        throw new HttpError(422, { detail: `This upload was ${state.status} on the server. Remove it and try again.` });
      }
      item.chunkSize = state.chunk_size;
      if ((item.sentAny || item.reloaded) && state.received_bytes > 0) {
        item.resumes.push({ at: state.received_bytes, after: item.sentAny ? "drop" : "reload" });
      }
      item.reloaded = false;
      item.received = state.received_bytes;
      item.syncing = false;
      this.emit();

      for (;;) {
        if (state.status !== "complete") {
          while (item.received < item.size) {
            if (!this.online) throw new NetworkError("offline");
            const end = Math.min(item.received + item.chunkSize, item.size);
            item.sentAny = true;
            const res = await this.sendChunk(item, item.received, item.file.slice(item.received, end));
            item.received = res.received_bytes;
            item.retries = 0;
            this.emit();
          }
        }
        item.status = "checking";
        item.message = "Checking the video…";
        this.emit();
        try {
          item.clip = await this.api("POST", `/api/uploads/${item.uploadId}/complete`);
          break;
        } catch (err) {
          if (err.status === 409 && typeof err.body.received_bytes === "number") {
            item.received = err.body.received_bytes;   // server is missing bytes: send them
            item.status = "uploading";
            continue;
          }
          throw err;
        }
      }
      item.status = "done";
      item.message = "";
      item.file = null;
      this.emit();
      await this.forget(item);
      this.onClip(item.clip);
    }

    sendChunk(item, offset, blob) {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        this.xhr = xhr;
        let last = Date.now();
        const stall = setInterval(() => { if (Date.now() - last > STALL_MS) xhr.abort(); }, 1000);
        const finish = () => { clearInterval(stall); if (this.xhr === xhr) this.xhr = null; item.inflight = 0; };
        xhr.open("PUT", `/api/uploads/${encodeURIComponent(item.uploadId)}?offset=${offset}`);
        xhr.setRequestHeader("Authorization", `Bearer ${this.getToken()}`);
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        xhr.upload.onprogress = (e) => { last = Date.now(); item.inflight = e.loaded; this.emitSoon(); };
        xhr.onload = () => {
          finish();
          const body = parse(xhr.responseText);
          if (xhr.status === 200) resolve(body);
          else if (xhr.status === 409 && typeof body.received_bytes === "number") resolve(body); // resync
          else if (xhr.status >= 500 || xhr.status === 408 || xhr.status === 429) reject(new NetworkError(`HTTP ${xhr.status}`));
          else reject(new HttpError(xhr.status, body));
        };
        xhr.onerror = () => { finish(); reject(new NetworkError("network error")); };
        xhr.onabort = () => { finish(); reject(new NetworkError("connection dropped")); };
        xhr.send(blob);
      });
    }

    async api(method, url, body) {
      const ctl = new AbortController();
      this.fetchCtl = ctl;
      const timer = setTimeout(() => ctl.abort(), REQUEST_TIMEOUT_MS);
      let res;
      try {
        res = await fetch(url, {
          method, signal: ctl.signal,
          headers: Object.assign({ Authorization: `Bearer ${this.getToken()}`, Accept: "application/json" },
            body ? { "Content-Type": "application/json" } : {}),
          body: body ? JSON.stringify(body) : undefined,
        });
      } catch (_) {
        throw new NetworkError("network error");
      } finally {
        clearTimeout(timer);
        if (this.fetchCtl === ctl) this.fetchCtl = null;
      }
      const data = parse(await res.text().catch(() => ""));
      if (res.ok) return data;
      if (res.status >= 500 || res.status === 408 || res.status === 429) throw new NetworkError(`HTTP ${res.status}`);
      throw new HttpError(res.status, data);
    }
  }

  global.AfterglowUploader = Uploader;
})(window);
