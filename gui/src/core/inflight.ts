/**
 * One request per key at a time. Several parts of the page read the same
 * resource (the sidebar, the top bar and Home all show the overview), and they
 * mount and poll together; those readers share a single request.
 */
export class Inflight {
  private readonly pending = new Map<string, Promise<unknown>>();

  /** Join the request already running for `key`, or start one. */
  join<T>(key: string, load: () => Promise<T>): Promise<T> {
    const running = this.pending.get(key) as Promise<T> | undefined;
    return running ?? this.start(key, load);
  }

  /** Always start a request: what is running may predate the caller's change. */
  start<T>(key: string, load: () => Promise<T>): Promise<T> {
    const request = load().finally(() => {
      if (this.pending.get(key) === request) this.pending.delete(key);
    });
    this.pending.set(key, request);
    return request;
  }

  /** Stop handing out requests that started before a change. */
  forget(matches: (key: string) => boolean): void {
    for (const key of [...this.pending.keys()]) if (matches(key)) this.pending.delete(key);
  }
}
