import { describe, expect, it } from "vitest";
import { unfence } from "./untrusted";

describe("unfence", () => {
  it("takes the text out of its block, and leaves other text alone", () => {
    expect(unfence("```untrusted-repo-data\nA title\n```")).toBe("A title");
    expect(unfence("````untrusted-repo-data\nA ``` in it\n````")).toBe("A ``` in it");
    expect(unfence("plain")).toBe("plain");
    expect(unfence("")).toBe("");
  });
  it("undoes the escapes the API put on fence lines, and no others", () => {
    expect(unfence("```untrusted-repo-data\nsay:\n  \\```sh\nx\n\\~~~\n\\n stays\n```")).toBe("say:\n  ```sh\nx\n~~~\n\\n stays");
    expect(unfence("\\``` not wrapped")).toBe("\\``` not wrapped");
  });
});
