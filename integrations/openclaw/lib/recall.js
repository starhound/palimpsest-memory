/**
 * Bounded per-session ledger so the same memory revision is not injected into
 * the same conversation twice. Entries expire and the oldest are pruned first.
 */
export class RecallLedger {
  constructor({ maxEntries = 200, ttlMs = 30 * 60 * 1000, now = () => Date.now() } = {}) {
    this.maxEntries = maxEntries;
    this.ttlMs = ttlMs;
    this.now = now;
    this.entries = new Map();
  }

  get size() {
    this._prune();
    return this.entries.size;
  }

  _prune() {
    const cutoff = this.now() - this.ttlMs;
    for (const [key, seenAt] of this.entries) {
      if (seenAt <= cutoff) this.entries.delete(key);
    }
    while (this.entries.size > this.maxEntries) {
      const oldest = this.entries.keys().next().value;
      this.entries.delete(oldest);
    }
  }

  /** Admit this revision once per session; true means inject it now. */
  admit(sessionKey, id, revision) {
    this._prune();
    const key = `${sessionKey ?? "unscoped"}\u0000${id}\u0000${revision}`;
    if (this.entries.has(key)) {
      this.entries.delete(key);
      this.entries.set(key, this.now());
      return false;
    }
    this.entries.set(key, this.now());
    while (this.entries.size > this.maxEntries) {
      const oldest = this.entries.keys().next().value;
      this.entries.delete(oldest);
    }
    return true;
  }

  /** Whether this session already received this revision. */
  has(sessionKey, id, revision) {
    this._prune();
    return this.entries.has(`${sessionKey ?? "unscoped"}\u0000${id}\u0000${revision}`);
  }

  reset() {
    this.entries.clear();
  }
}