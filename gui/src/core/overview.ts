import { type Resource, useResource } from "./resource";
import type { Overview } from "./types";

/** Every reader of the overview goes through here, so they all share one poll. */
export function useOverview(): Resource<Overview> {
  return useResource<Overview>("/api/overview", { interval: 12_000 });
}
