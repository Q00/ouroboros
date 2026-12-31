// Run with `bun test src` in gui/. Render the same session snapshot the console restores.
import { TooltipProvider } from "@radix-ui/react-tooltip";
import { beforeAll, describe, expect, spyOn, test } from "bun:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { ResourceHub } from "../core/hub";
import type { ChatMessage, ChatSession } from "../core/types";

const scope = globalThis as unknown as Record<string, unknown>;
scope.window ??= { location: { search: "", hash: "" }, addEventListener() {}, setTimeout, clearTimeout };
scope.document ??= { documentElement: {}, querySelector: () => null };
Object.defineProperty(globalThis, "navigator", { value: { languages: ["en"], language: "en", platform: "" }, configurable: true });

let ChatPage: typeof import("./Chat").ChatPage;
beforeAll(async () => {
  ({ ChatPage } = await import("./Chat"));
});

function card(job_id: string, run_status: string): ChatMessage {
  return { id: job_id + run_status, kind: "run", role: "assistant", text: "", ts: 0, job_id, run_status };
}

function render(status: ChatSession["status"], messages: ChatMessage[]) {
  const session: ChatSession = {
    id: "c1", mode: "interview", title: "Recovered", goal: "test", seed_yaml: "goal: test",
    cwd: "/tmp/project", backend: null, model: null, created_at: 0, updated_at: 0, version: 1,
    status, messages, run_job_id: "current",
  };
  const peek = spyOn(ResourceHub.prototype, "peek").mockImplementation((path) => ({
    data: path === "/api/chat/sessions/c1" ? session : undefined, at: 0, failure: undefined,
  }));
  try {
    return renderToStaticMarkup(createElement(TooltipProvider, null, createElement(ChatPage, { rest: session.id })));
  } finally {
    peek.mockRestore();
  }
}

describe("Run again after restoring an Interview chat", () => {
  test("a paused job cannot be retried even though the chat is interrupted", () => {
    const page = render("interrupted", [card("current", "paused")]);
    expect(page).toContain("Paused");
    expect(page).not.toContain("Run again");
  });

  test("a paused card from an earlier job does not block a real retry", () => {
    expect(render("failed", [card("old", "paused")])).toContain("Run again");
    expect(render("failed", [card("old", "paused"), card("current", "failed")])).toContain("Run again");
  });

  test("only the last run card for the current job controls the offer", () => {
    expect(render("interrupted", [card("current", "paused"), card("current", "interrupted")])).toContain("Run again");
    const messages = [card("current", "running"), card("current", "paused"), card("old", "failed")];
    expect(render("interrupted", messages)).not.toContain("Run again");
  });

  test("completed jobs still have no retry", () => {
    expect(render("done", [card("current", "completed")])).not.toContain("Run again");
  });
});
