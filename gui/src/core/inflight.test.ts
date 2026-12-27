import { expect, test } from "bun:test";

import { Inflight } from "./inflight";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

test("readers that ask together share one request, and the next ask starts another", async () => {
  const inflight = new Inflight();
  const first = deferred<number>();
  let calls = 0;
  const load = () => {
    calls += 1;
    return first.promise;
  };
  const both = [inflight.join("/a", load), inflight.join("/a", load)];
  expect(calls).toBe(1);
  first.resolve(7);
  expect(await Promise.all(both)).toEqual([7, 7]);
  await inflight.join("/a", load);
  expect(calls).toBe(2);
});

test("an explicit start never reuses an older request, and later readers join the new one", async () => {
  const inflight = new Inflight();
  const old = deferred<string>();
  const fresh = deferred<string>();
  const stale = inflight.join("/a", () => old.promise);
  const reload = inflight.start("/a", () => fresh.promise);
  old.resolve("old");
  expect(await stale).toBe("old");
  const joined = inflight.join("/a", () => Promise.resolve("unused"));
  fresh.resolve("fresh");
  expect(await reload).toBe("fresh");
  expect(await joined).toBe("fresh");
});

test("a failed request is not kept", async () => {
  const inflight = new Inflight();
  await expect(inflight.join("/a", () => Promise.reject(new Error("down")))).rejects.toThrow("down");
  expect(await inflight.join("/a", () => Promise.resolve(1))).toBe(1);
});

test("forgetting a key makes the next reader ask again", async () => {
  const inflight = new Inflight();
  void inflight.join("/api/x", () => new Promise(() => {}));
  inflight.forget((key) => key.startsWith("/api/"));
  expect(await inflight.join("/api/x", () => Promise.resolve(2))).toBe(2);
});
