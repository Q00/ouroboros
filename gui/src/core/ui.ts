import { createStore, readLocal, writeLocal } from "./store";

// Small pieces of interface state several components share.

const SIDEBAR_KEY = "ouroboros.sidebar";

export const sidebarCollapsed = createStore<boolean>(readLocal(SIDEBAR_KEY) === "collapsed");

export function toggleSidebar(): void {
  sidebarCollapsed.set((value) => {
    writeLocal(SIDEBAR_KEY, value ? "open" : "collapsed");
    return !value;
  });
}

export const paletteOpen = createStore<boolean>(false);

export interface NewChatDraft {
  readonly goal: string;
  readonly cwd: string | null;
}

// A null cwd follows the console default until the user edits the folder.
const emptyNewChatDraft: NewChatDraft = { goal: "", cwd: null };
export const newChatDraft = createStore(emptyNewChatDraft);
export const pendingNewChatDrafts = createStore<ReadonlySet<NewChatDraft>>(new Set());

/** Claim this version of the draft until its request settles. */
export function claimNewChatDraft(submitted: NewChatDraft): boolean {
  const pending = pendingNewChatDrafts.get();
  if (pending.has(submitted)) return false;
  pendingNewChatDrafts.set(new Set([...pending, submitted]));
  return true;
}

export function releaseNewChatDraft(submitted: NewChatDraft): void {
  const pending = new Set(pendingNewChatDrafts.get());
  if (pending.delete(submitted)) pendingNewChatDrafts.set(pending);
}

export function clearNewChatDraft(submitted: NewChatDraft): boolean {
  // A response only owns the draft that went with its request.
  if (newChatDraft.get() !== submitted) return false;
  newChatDraft.set(emptyNewChatDraft);
  return true;
}
