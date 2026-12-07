import { ApiError, request } from "./api";

// The pronunciation hint plays at once. A durable, account-scoped outbox keeps
// the hint from being lost before the answer is graded: every review and next
// card request flushes it first, as with displayed meanings.
export class HintQueue {
  private pending = new Set<string>();
  private inFlight = new Map<string, Promise<void>>();
  private storageKey: string;

  constructor(accountId: number) {
    this.storageKey = `cvt.pronunciation-hint.v1.${accountId}`;
    try {
      const stored = JSON.parse(localStorage.getItem(this.storageKey) ?? "[]");
      if (Array.isArray(stored)) for (const item of stored) {
        if (typeof item === "string" && item.length > 0 && item.length <= 100) this.pending.add(item);
      }
    } catch { /* Private browsing may not provide local storage. */ }
  }

  private persist() {
    try {
      if (this.pending.size) localStorage.setItem(this.storageKey, JSON.stringify([...this.pending]));
      else localStorage.removeItem(this.storageKey);
      return true;
    } catch { return false; }
  }

  private send(attemptId: string): Promise<void> {
    const existing = this.inFlight.get(attemptId);
    if (existing) return existing;
    const task = request("/api/study/hint", {
      method: "POST", body: JSON.stringify({ attempt_id: attemptId, kind: "pronunciation" })
    }).then(() => undefined, (error) => {
      // A finished or missing round has no answer left to protect.
      if (!(error instanceof ApiError && (error.status === 409 || error.status === 404))) throw error;
    }).then(() => {
      this.pending.delete(attemptId);
      this.persist();
    }).finally(() => { this.inFlight.delete(attemptId); });
    this.inFlight.set(attemptId, task);
    return task;
  }

  record(attemptId: string) {
    this.pending.add(attemptId);
    const durable = this.persist();
    return { durable, response: this.send(attemptId) };
  }

  async flush(attemptId?: string): Promise<void> {
    for (const item of [...this.pending]) {
      if (attemptId === undefined || item === attemptId) await this.send(item);
    }
  }
}
