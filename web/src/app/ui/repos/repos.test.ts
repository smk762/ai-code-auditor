import { expect, it } from "vitest";
import summary from "../../../../fixtures/review/repos.json";
import type { Repo } from "./RepoDetail";
import { shown } from "./sort";

const repos = summary.repos as unknown as Repo[];
const names = (q: string, sort: string) => shown(repos, q, sort).map((r) => r.name);

it("sorts by what matters, equal repos by name, and an unknown sort by name", () => {
  expect(names("", "open_high").slice(0, 3)).toEqual(["forge", "lantern", "harbour"]);
  expect(names("", "new").slice(0, 2)).toEqual(["forge", "lantern"]);
  expect(names("", "tip").slice(-2)).toEqual(["orchard", "quill"]); // no commit time sorts last
  expect(names("", "bogus")).toEqual([...names("", "name")]);
  expect(names(" HARB ", "name")).toEqual(["harbour"]);
});
