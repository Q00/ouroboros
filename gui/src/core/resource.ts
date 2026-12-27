import { useCallback, useEffect, useRef, useState } from "react";

import { ApiFailure, get } from "./api";
import { ResourceHub } from "./hub";

// Keeps the last good response per path, so returning to a page paints at once
// and refreshes underneath, and answers every reader of a path with one request.
const hub = new ResourceHub((path) => get(path));

export interface Resource<T> {
  data: T | undefined;
  error: ApiFailure | null;
  /** First load, nothing to show yet. */
  loading: boolean;
  /** A reload is in flight while older data stays on screen. */
  refreshing: boolean;
  /** Epoch ms of the last successful reply, or 0. */
  updatedAt: number;
  reload: () => Promise<void>;
  /** Replace the data locally (optimistic updates, or a fresher server reply). */
  mutate: (next: T | ((prev: T | undefined) => T | undefined)) => void;
}

interface Options {
  /** Poll every N ms while the tab is visible. */
  interval?: number;
  enabled?: boolean;
}

function asFailure(failure: unknown): ApiFailure | null {
  if (failure === undefined) return null;
  return failure instanceof ApiFailure ? failure : new ApiFailure(0, "error", String(failure));
}

export function useResource<T>(path: string, options: Options = {}): Resource<T> {
  const { interval, enabled = true } = options;
  const [data, setData] = useState<T | undefined>(() => hub.peek(path).data as T | undefined);
  const [error, setError] = useState<ApiFailure | null>(() => asFailure(hub.peek(path).failure));
  const [refreshing, setRefreshing] = useState(false);
  const [updatedAt, setUpdatedAt] = useState(() => hub.peek(path).at);
  const pathRef = useRef(path);
  pathRef.current = path;

  const settle = useCallback(async (request: Promise<void>) => {
    setRefreshing(true);
    await request;
    if (pathRef.current === path) setRefreshing(false);
  }, [path]);
  // An explicit reload follows a change, so it always asks again.
  const reload = useCallback(() => settle(hub.start(path)), [path, settle]);

  // Listens even while disabled, so an explicit reload still lands.
  useEffect(
    () =>
      hub.subscribe(path, (reply) => {
        if ("data" in reply) {
          setData(reply.data as T);
          setUpdatedAt(hub.peek(path).at);
          setError(null);
        } else {
          setError(asFailure(reply.failure));
        }
      }),
    [path],
  );

  useEffect(() => {
    if (!enabled) return;
    const known = hub.peek(path);
    setData(known.data as T | undefined);
    setUpdatedAt(known.at);
    setError(asFailure(known.failure));
    void settle(hub.open(path, interval));
    if (!interval) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") hub.poll(path, interval);
    }, interval);
    return () => window.clearInterval(timer);
  }, [path, enabled, interval, settle]);

  const mutate = useCallback<Resource<T>["mutate"]>(
    (next) => {
      setData((prev) => {
        const resolved = typeof next === "function" ? (next as (p: T | undefined) => T | undefined)(prev) : next;
        if (resolved !== undefined) hub.keep(path, resolved);
        return resolved;
      });
    },
    [path],
  );

  return { data, error, loading: data === undefined && !error, refreshing, updatedAt, reload, mutate };
}

/** Drop cached replies whose path starts with any of the prefixes. */
export function invalidate(...prefixes: string[]): void {
  hub.forget((path) => prefixes.some((prefix) => path.startsWith(prefix)));
}
