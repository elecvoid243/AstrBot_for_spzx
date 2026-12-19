// Regression test for the narrow code block in user message bubbles.
//
// The user bubble is a shrink-to-fit flex item. markstream-vue's
// .code-block-container declares container-type: inline-size, whose
// inline-size containment zeroes the block's intrinsic inline-size
// contribution and collapses the bubble to its widest text line.
// Chat CSS must cancel that containment.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

describe("chat markdown code block width", () => {
  it("cancels markstream's inline-size containment on code blocks", () => {
    const css = readFileSync(
      resolve("src/components/chat/chatMarkdown.css"),
      "utf8",
    );
    const rule =
      css.match(
        /\.chat-markdown\s+\.code-block-container\s*\{([^}]*)\}/,
      )?.[1] ?? "";

    expect(rule).toMatch(/container-type:\s*normal\s*;/);
  });
});
