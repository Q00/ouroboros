/** What a path last answered: its data, or why it could not be read. */
export type Reply = { data: unknown } | { failure: unknown };

/**
 * The page's shared copy of each server resource. Several parts of the page
 * read the same one (the sidebar, the top bar and Home all show the overview),
 * so one request answers every reader, whoever asked and whenever they mounted.
 */
export class ResourceHub {
  private readonly saved = new Map<string, { data: unknown; at: number }>();
  private readonly pending = new Map<string, Promise<void>>();
  private readonly askedAt = new Map<string, number>();
  private readonly published = new Map<string, number>();
  private readonly readers = new Map<string, Set<(reply: Reply) => void>>();
  private readonly failed = new Map<string, unknown>();
  /** Requests sent before a change: their replies are shown but not kept. */
  private readonly outdated = new Set<Promise<void>>();
  private asks = 0;

  constructor(
    private readonly fetch: (path: string) => Promise<unknown>,
    private readonly now: () => number = Date.now,
  ) {}

  /**
   * What a reader shows before anything new arrives: the last good data, when
   * it came (0 when never), and the failure since then, if the last request failed.
   */
  peek(path: string): { data: unknown; at: number; failure: unknown } {
    const { data, at } = this.saved.get(path) ?? { data: undefined, at: 0 };
    return { data, at, failure: this.failed.get(path) };
  }

  /** Keep a local change for readers that mount later. */
  keep(path: string, data: unknown): void {
    this.saved.set(path, { data, at: this.peek(path).at });
  }

  subscribe(path: string, reader: (reply: Reply) => void): () => void {
    const readers = this.readers.get(path) ?? new Set();
    this.readers.set(path, readers.add(reader));
    return () => {
      readers.delete(reader);
      if (!readers.size && this.readers.get(path) === readers) this.readers.delete(path);
    };
  }

  /** Join the request already running for `path`, or start one. Never rejects. */
  join(path: string): Promise<void> {
    return this.pending.get(path) ?? this.start(path);
  }

  /** Always start a request: what is running may predate the caller's change. */
  start(path: string): Promise<void> {
    const ask = ++this.asks;
    this.askedAt.set(path, this.now());
    const request = this.fetch(path)
      .then(
        (data): Reply => ({ data }),
        (failure: unknown): Reply => ({ failure }),
      )
      .then((reply) => {
        if (this.pending.get(path) === request) this.pending.delete(path);
        const outdated = this.outdated.delete(request);
        // A slow, older reply must not replace a newer one.
        if (ask < (this.published.get(path) ?? 0)) return;
        this.published.set(path, ask);
        if (outdated) {
          // The next reader or poll asks again; this only ends someone's first wait.
        } else if ("data" in reply) {
          this.saved.set(path, { data: reply.data, at: this.now() });
          this.failed.delete(path);
        } else {
          this.failed.set(path, reply.failure);
        }
        for (const reader of [...(this.readers.get(path) ?? [])]) reader(reply);
      });
    this.pending.set(path, request);
    return request;
  }

  /**
   * A reader's timer fired. Ask again only if nobody has within the interval:
   * readers that mounted at different times would otherwise each ask in turn.
   * The slack keeps timer jitter from skipping a whole round.
   */
  poll(path: string, interval: number): void {
    if (this.due(path, interval)) void this.join(path);
  }

  /**
   * A reader appeared. Saved data is enough while it is younger than the
   * reader's own interval. A reader that does not poll always asks, and so does
   * one that would otherwise miss that the last request failed.
   */
  open(path: string, interval?: number): Promise<void> {
    const running = this.pending.get(path);
    if (running) return running;
    const fresh = interval !== undefined && this.saved.has(path) && !this.failed.has(path) && !this.due(path, interval);
    return fresh ? Promise.resolve() : this.start(path);
  }

  private due(path: string, interval: number): boolean {
    const slack = Math.min(1000, interval / 10);
    return this.now() - (this.askedAt.get(path) ?? -Infinity) >= interval - slack;
  }

  /** Drop saved replies, and stop handing out requests that predate a change. */
  forget(matches: (path: string) => boolean): void {
    for (const [path, request] of this.pending) if (matches(path)) this.outdated.add(request);
    for (const map of [this.saved, this.pending, this.failed, this.askedAt]) {
      for (const path of [...map.keys()]) if (matches(path)) map.delete(path);
    }
  }
}
