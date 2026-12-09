// 2026-12-09: "parents only" sidebar mode. The tree is computed from the
// loaded rows, so these tests pin the three rules the UI depends on: a child
// folds under a loaded parent, an unloaded parent leaves the child on top,
// and a filter opens only the branches that lead to a match.
import { describe, expect, it } from "vitest";

import {
  buildSessionTreeRows,
  filterSessionTree,
  SESSION_TREE_MAX_INDENT,
  sessionBranchExpanded,
  sessionTreeDescendantIds,
  sessionTreeIndentStyle,
  type SessionTreeNode,
} from "./sessionTree";

interface Row extends SessionTreeNode {
  name: string;
}

function row(name: string, parent?: string): Row {
  return {
    session_id: name,
    name,
    parent_session: parent ? { session_id: parent, kind: "branch" } : null,
  };
}

const ids = (rows: ReturnType<typeof buildSessionTreeRows<Row>>) =>
  rows.map((r) => r.session.session_id);

describe("buildSessionTreeRows", () => {
  it("keeps everything flat while no parent is expanded", () => {
    const rows = buildSessionTreeRows(
      [row("parent"), row("child", "parent")],
      () => false,
    );

    expect(ids(rows)).toEqual(["parent"]);
    expect(rows[0].childCount).toBe(1);
    expect(rows[0].expanded).toBe(false);
  });

  it("puts a child right after its parent with depth 1", () => {
    const rows = buildSessionTreeRows(
      [row("other"), row("parent"), row("child", "parent")],
      (id) => id === "parent",
    );

    expect(ids(rows)).toEqual(["other", "parent", "child"]);
    expect(rows.find((r) => r.session.session_id === "child")?.depth).toBe(1);
  });

  it("nests a grandchild and stops indenting after the cap", () => {
    const rows = buildSessionTreeRows(
      [
        row("root"),
        row("child", "root"),
        row("grandchild", "child"),
        row("great", "grandchild"),
      ],
      () => true,
    );

    expect(ids(rows)).toEqual(["root", "child", "grandchild", "great"]);
    expect(sessionTreeIndentStyle(0)).toBeUndefined();
    expect(sessionTreeIndentStyle(1)?.paddingLeft).toBe("18px");
    expect(sessionTreeIndentStyle(SESSION_TREE_MAX_INDENT)?.paddingLeft).toBe("30px");
    expect(sessionTreeIndentStyle(9)?.paddingLeft).toBe("30px");
  });

  it("keeps a child on top while its parent is not loaded", () => {
    const rows = buildSessionTreeRows(
      [row("child", "missing"), row("other")],
      () => true,
    );

    expect(ids(rows)).toEqual(["child", "other"]);
    expect(rows[0].depth).toBe(0);
  });

  it("collapses the subtree again when the parent closes", () => {
    const sessions = [row("root"), row("child", "root"), row("grandchild", "child")];

    expect(ids(buildSessionTreeRows(sessions, () => true))).toEqual([
      "root",
      "child",
      "grandchild",
    ]);
    expect(ids(buildSessionTreeRows(sessions, (id) => id === "root"))).toEqual([
      "root",
      "child",
    ]);
  });

  it("does not drop a session trapped in a parent cycle", () => {
    const rows = buildSessionTreeRows(
      [row("a", "b"), row("b", "a")],
      () => false,
    );

    expect(ids(rows).sort()).toEqual(["a", "b"]);
  });
});

describe("sessionTreeDescendantIds", () => {
  it("lists every descendant, folded away or not", () => {
    const descendants = sessionTreeDescendantIds([
      row("root"),
      row("child", "root"),
      row("grandchild", "child"),
      row("leaf"),
    ]);

    expect(descendants.get("root")).toEqual(["child", "grandchild"]);
    expect(descendants.get("child")).toEqual(["grandchild"]);
    expect(descendants.has("leaf")).toBe(false);
  });
});

describe("filterSessionTree", () => {
  it("keeps the ancestors of a match and opens them", () => {
    const sessions = [
      row("root"),
      row("child", "root"),
      row("grandchild", "child"),
      row("unrelated"),
    ];

    const filtered = filterSessionTree(
      sessions,
      (session) => session.session_id === "grandchild",
    );

    expect(filtered.sessions.map((s) => s.session_id)).toEqual([
      "root",
      "child",
      "grandchild",
    ]);
    expect([...filtered.autoExpanded].sort()).toEqual(["child", "root"]);
  });

  it("returns nothing when the filter matches nothing", () => {
    const filtered = filterSessionTree([row("a")], () => false);

    expect(filtered.sessions).toEqual([]);
    expect(filtered.autoExpanded.size).toBe(0);
  });
});

describe("sessionBranchExpanded", () => {
  it("lets the filter open a branch the user had closed", () => {
    const expanded = sessionBranchExpanded(
      new Set(["forced"]),
      new Set<string>(),
      () => false,
    );

    expect(expanded("forced")).toBe(true);
    expect(expanded("other")).toBe(false);
  });

  it("lets a manual collapse win over the filter", () => {
    const expanded = sessionBranchExpanded(
      new Set(["forced"]),
      new Set(["forced"]),
      () => true,
    );

    expect(expanded("forced")).toBe(false);
  });
});
