import { beforeEach, describe, expect, test } from "bun:test";

import { claimNewChatDraft, clearNewChatDraft, newChatDraft, pendingNewChatDrafts, releaseNewChatDraft } from "./ui";

describe("New Chat draft", () => {
  beforeEach(() => {
    newChatDraft.set({ goal: "", cwd: null });
    pendingNewChatDrafts.set(new Set());
  });

  test("retains an unsent goal and folder across page subscriptions", () => {
    const unmount = newChatDraft.subscribe(() => {});
    const draft = { goal: "Synthetic goal", cwd: "/synthetic/project" };
    newChatDraft.set(draft);
    unmount();
    const remount = newChatDraft.subscribe(() => {});
    expect(newChatDraft.get()).toBe(draft);
    remount();
  });

  test("clears only an accepted matching draft and restores the default folder", () => {
    const submitted = { goal: "Synthetic goal", cwd: "/synthetic/project" };
    newChatDraft.set(submitted);
    expect(clearNewChatDraft(submitted)).toBe(true);
    expect(newChatDraft.get()).toEqual({ goal: "", cwd: null });
    expect(clearNewChatDraft(submitted)).toBe(false);
  });

  test("a pending accepted request preserves a newer goal", async () => {
    const submitted = { goal: "First goal", cwd: "/synthetic/project" };
    newChatDraft.set(submitted);
    let accept!: () => void;
    const response = new Promise<void>((resolve) => { accept = resolve; });
    const completion = response.then(() => clearNewChatDraft(submitted));
    const newer = { ...submitted, goal: "Second goal" };
    newChatDraft.set(newer);
    accept();
    expect(await completion).toBe(false);
    expect(newChatDraft.get()).toBe(newer);
  });

  test("a newer folder edit including an empty folder survives an old response", () => {
    const submitted = { goal: "Synthetic goal", cwd: "/synthetic/project" };
    newChatDraft.set(submitted);
    newChatDraft.set((current) => ({ ...current, cwd: "" }));
    expect(clearNewChatDraft(submitted)).toBe(false);
    expect(newChatDraft.get()).toEqual({ goal: submitted.goal, cwd: "" });
  });

  test("editing away and back still belongs to a newer draft", () => {
    const submitted = { goal: "First goal", cwd: "/synthetic/project" };
    newChatDraft.set(submitted);
    newChatDraft.set({ ...submitted, goal: "Second goal" });
    newChatDraft.set({ ...submitted });
    expect(clearNewChatDraft(submitted)).toBe(false);
    expect(newChatDraft.get()).toEqual(submitted);
  });

  test("a failed submit leaves its draft available for retry", async () => {
    const submitted = { goal: "Retry synthetic goal", cwd: "" };
    newChatDraft.set(submitted);
    const failure = Promise.reject(new Error("Synthetic rejection"));
    await expect(failure.then(() => clearNewChatDraft(submitted))).rejects.toThrow("Synthetic rejection");
    expect(newChatDraft.get()).toBe(submitted);
    expect(clearNewChatDraft(submitted)).toBe(true);
  });

  test("a remount cannot submit the same pending draft twice", async () => {
    const draft = { goal: "Synthetic goal", cwd: "/synthetic" };
    newChatDraft.set(draft);
    let resolve!: () => void;
    const response = new Promise<void>((done) => { resolve = done; });
    let calls = 0;
    const submit = async () => {
      const submitted = newChatDraft.get();
      if (!claimNewChatDraft(submitted)) return;
      try {
        calls++;
        await response;
        clearNewChatDraft(submitted);
      } finally {
        releaseNewChatDraft(submitted);
      }
    };
    const first = submit();
    const unsubscribe = pendingNewChatDrafts.subscribe(() => {});
    expect(pendingNewChatDrafts.get().has(draft)).toBe(true);
    await submit();
    expect(calls).toBe(1);
    unsubscribe();
    resolve();
    await first;
    expect(pendingNewChatDrafts.get().has(draft)).toBe(false);
    expect(newChatDraft.get()).toEqual({ goal: "", cwd: null });
  });

  test("a newer draft can run independently of an earlier pending request", () => {
    const first = { goal: "First", cwd: null };
    const newer = { goal: "Next", cwd: null };
    expect(claimNewChatDraft(first)).toBe(true);
    expect(claimNewChatDraft(first)).toBe(false);
    expect(claimNewChatDraft(newer)).toBe(true);
    releaseNewChatDraft(first);
    expect(pendingNewChatDrafts.get().has(newer)).toBe(true);
    expect(claimNewChatDraft(first)).toBe(true);
    releaseNewChatDraft(first);
    releaseNewChatDraft(newer);
    expect(pendingNewChatDrafts.get().size).toBe(0);
  });

  test("a rejected request releases its draft for retry", async () => {
    const draft = { goal: "Retry", cwd: null };
    const submit = async () => {
      if (!claimNewChatDraft(draft)) throw new Error("already pending");
      try {
        await Promise.reject(new Error("offline"));
      } finally {
        releaseNewChatDraft(draft);
      }
    };
    await expect(submit()).rejects.toThrow("offline");
    expect(claimNewChatDraft(draft)).toBe(true);
    releaseNewChatDraft(draft);
  });
});
