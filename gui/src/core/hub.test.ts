import { expect, test } from "bun:test";

import { type Reply, ResourceHub } from "./hub";

/** A hub whose requests are answered by hand and whose clock is set by hand. */
function setup() {
  const sent: { path: string; ok: (data: unknown) => void; fail: (why: unknown) => void }[] = [];
  const clock = { now: 0 };
  const hub = new ResourceHub(
    (path) => new Promise((ok, fail) => sent.push({ path, ok, fail })),
    () => clock.now,
  );
  const heard = (path: string) => {
    const replies: Reply[] = [];
    hub.subscribe(path, (reply) => replies.push(reply));
    return replies;
  };
  return { hub, sent, clock, heard };
}

test("one request answers every reader of a path", async () => {
  const { hub, sent, heard } = setup();
  const [a, b] = [heard("/a"), heard("/a")];
  const both = Promise.all([hub.join("/a"), hub.join("/a")]);
  expect(sent.length).toBe(1);
  sent[0].ok(7);
  await both;
  expect(a).toEqual([{ data: 7 }]);
  expect(b).toEqual([{ data: 7 }]);
  expect(hub.peek("/a").data).toBe(7);
});

test("readers with timers at different phases ask once per interval, and all hear it", async () => {
  const { hub, sent, clock, heard } = setup();
  const [early, late] = [heard("/a"), heard("/a")];
  // One reader polls at 12, 24, 36…; the other mounted 7 seconds later.
  for (let second = 1; second <= 60; second += 1) {
    clock.now = second * 1000;
    const before = sent.length;
    if (second % 12 === 0) hub.poll("/a", 12_000);
    if (second % 12 === 7 && second > 12) hub.poll("/a", 12_000);
    if (sent.length > before) {
      sent[before].ok(second);
      await hub.join("/a");
    }
  }
  expect(sent.length).toBe(5);
  expect(early.length).toBe(5);
  expect(late).toEqual(early);
});

test("a failure reaches every reader and keeps the last good data", async () => {
  const { hub, sent, heard } = setup();
  const replies = heard("/a");
  const first = hub.join("/a");
  sent[0].ok("good");
  await first;
  const second = hub.join("/a");
  sent[1].fail("down");
  await second;
  expect(replies).toEqual([{ data: "good" }, { failure: "down" }]);
  // A reader that appears now starts from both, not from the old data alone.
  expect(hub.peek("/a")).toEqual({ data: "good", at: 0, failure: "down" });
  const third = hub.join("/a");
  sent[2].ok("back");
  await third;
  expect(hub.peek("/a")).toEqual({ data: "back", at: 0, failure: undefined });
});

test("a reload never reuses an older request, and the older reply cannot replace the newer", async () => {
  const { hub, sent, heard } = setup();
  const replies = heard("/a");
  const old = hub.join("/a");
  const fresh = hub.start("/a");
  sent[1].ok("fresh");
  await fresh;
  sent[0].ok("old");
  await old;
  expect(replies).toEqual([{ data: "fresh" }]);
  expect(hub.peek("/a").data).toBe("fresh");
});

test("forgetting a path drops its data and asks again", async () => {
  const { hub, sent } = setup();
  const first = hub.join("/api/x");
  sent[0].ok(1);
  await first;
  void hub.join("/api/x");
  hub.forget((path) => path.startsWith("/api/"));
  expect(hub.peek("/api/x").data).toBeUndefined();
  void hub.join("/api/x");
  expect(sent.length).toBe(3);
});

test("a reader that left hears nothing", async () => {
  const { hub, sent } = setup();
  const replies: Reply[] = [];
  hub.subscribe("/a", (reply) => replies.push(reply))();
  const request = hub.join("/a");
  sent[0].ok(1);
  await request;
  expect(replies).toEqual([]);
});

test("a polling reader that appears between polls uses the reply that just arrived", async () => {
  const { hub, sent, clock } = setup();
  const first = hub.open("/a", 12_000);
  sent[0].ok("at 0 s");
  await first;
  clock.now = 5000;
  await hub.open("/a", 12_000);
  expect(sent.length).toBe(1);
  // One that does not poll would keep that reply for good, so it asks.
  void hub.open("/a");
  expect(sent.length).toBe(2);
});

test("a reader that appears after a failure, a change or a long pause asks again", async () => {
  const { hub, sent, clock } = setup();
  const answer = async (request: Promise<void>, how: "ok" | "fail") => {
    sent[sent.length - 1][how]("reply");
    await request;
  };
  await answer(hub.open("/a", 12_000), "ok");
  await answer(hub.start("/a"), "fail");
  await answer(hub.open("/a", 12_000), "ok");
  expect(sent.length).toBe(3);
  hub.forget((path) => path === "/a");
  await answer(hub.open("/a", 12_000), "ok");
  expect(sent.length).toBe(4);
  clock.now = 12_000;
  await answer(hub.open("/a", 12_000), "ok");
  expect(sent.length).toBe(5);
});

test("a reply that was on its way during a change is not kept as fresh", async () => {
  const { hub, sent, heard } = setup();
  const replies = heard("/a");
  const before = hub.open("/a", 12_000);
  hub.forget((path) => path === "/a");
  sent[0].ok("before the change");
  await before;
  expect(replies).toEqual([{ data: "before the change" }]);
  expect(hub.peek("/a").data).toBeUndefined();
  const after = hub.open("/a", 12_000);
  sent[1].ok("after the change");
  await after;
  expect(hub.peek("/a").data).toBe("after the change");
});
