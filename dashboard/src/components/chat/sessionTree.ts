/**
 * 2026-12-09: "parents only" sidebar mode.
 *
 * The server tags every sidebar row with the session it was derived from
 * (`parent_session`). Two edges qualify: a branch fork and a session the
 * agent created. The reverse direction is derived from the loaded rows, so
 * the tree is
 * rebuilt from the loaded rows on every render, which is exactly what makes a
 * child that arrived before its parent snap under the parent once the parent
 * page loads.
 */
export interface SessionTreeNode {
  session_id: string;
  parent_session?: { session_id: string; kind?: string } | null;
}

export interface SessionTreeRow<T extends SessionTreeNode> {
  session: T;
  /** Nesting level for indentation; 0 for a top-level row. */
  depth: number;
  /** Direct children that are present in the loaded set. */
  childCount: number;
  expanded: boolean;
}

/** Indentation stops growing after this level so a long chain keeps its title. */
export const SESSION_TREE_MAX_INDENT = 2;
export const SESSION_TREE_INDENT_PX = 12;

/** Children of `parentId` that are loaded, keyed by parent session id. */
function childrenByParent<T extends SessionTreeNode>(
  sessions: T[],
): Map<string, T[]> {
  const byId = new Map(sessions.map((session) => [session.session_id, session]));
  const result = new Map<string, T[]>();
  for (const session of sessions) {
    const parentId = session.parent_session?.session_id;
    // A parent that is not loaded leaves the session at the top level.
    if (!parentId || !byId.has(parentId)) continue;
    const siblings = result.get(parentId);
    if (siblings) siblings.push(session);
    else result.set(parentId, [session]);
  }
  return result;
}

/**
 * Flatten sessions into the ordered rows a collapsed/expanded tree renders.
 *
 * Args:
 *   sessions: Loaded rows in sidebar order.
 *   isExpanded: Whether a parent session currently shows its children.
 *
 * Returns:
 *   Rows in render order, each carrying its depth and child count.
 */
export function buildSessionTreeRows<T extends SessionTreeNode>(
  sessions: T[],
  isExpanded: (sessionId: string) => boolean,
): SessionTreeRow<T>[] {
  const byId = new Map(sessions.map((session) => [session.session_id, session]));
  const children = childrenByParent(sessions);
  const rows: SessionTreeRow<T>[] = [];
  const placed = new Set<string>();

  const visit = (session: T, depth: number) => {
    // Guards against a duplicated row and against a parent cycle.
    if (placed.has(session.session_id)) return;
    placed.add(session.session_id);
    const kids = children.get(session.session_id) ?? [];
    const expanded = kids.length > 0 && isExpanded(session.session_id);
    rows.push({ session, depth, childCount: kids.length, expanded });
    if (!expanded) return;
    for (const child of kids) visit(child, depth + 1);
  };

  const isRoot = (session: T) => {
    const parentId = session.parent_session?.session_id;
    return !parentId || !byId.has(parentId);
  };

  for (const session of sessions) {
    if (isRoot(session)) visit(session, 0);
  }

  // A child of a collapsed parent is intentionally absent from `rows`, so the
  // rescue pass below must key off reachability, not on what was rendered:
  // only a parent cycle leaves a session with no root above it.
  const reachable = new Set<string>();
  const markReachable = (session: T) => {
    if (reachable.has(session.session_id)) return;
    reachable.add(session.session_id);
    for (const child of children.get(session.session_id) ?? []) {
      markReachable(child);
    }
  };
  for (const session of sessions) {
    if (isRoot(session)) markReachable(session);
  }
  for (const session of sessions) {
    if (!reachable.has(session.session_id)) visit(session, 0);
  }
  return rows;
}

/**
 * Every descendant of each session, visible or folded away.
 *
 * Args:
 *   sessions: Loaded rows in sidebar order.
 *
 * Returns:
 *   Descendant ids keyed by the ancestor session id (absent when leaf).
 */
export function sessionTreeDescendantIds<T extends SessionTreeNode>(
  sessions: T[],
): Map<string, string[]> {
  const children = childrenByParent(sessions);
  const result = new Map<string, string[]>();

  const collect = (sessionId: string, seen: Set<string>): string[] => {
    const collected: string[] = [];
    for (const child of children.get(sessionId) ?? []) {
      if (seen.has(child.session_id)) continue;
      seen.add(child.session_id);
      collected.push(child.session_id, ...collect(child.session_id, seen));
    }
    return collected;
  };

  for (const session of sessions) {
    const descendants = collect(
      session.session_id,
      new Set([session.session_id]),
    );
    if (descendants.length) result.set(session.session_id, descendants);
  }
  return result;
}

/**
 * Keep the sessions a filter matches plus their loaded ancestors.
 *
 * The ancestors are returned separately so the caller can open only the
 * branches that lead to a match, without overwriting the remembered fold state.
 *
 * Args:
 *   sessions: Loaded rows in sidebar order.
 *   matches: Predicate deciding which sessions the filter accepts.
 *
 * Returns:
 *   The kept sessions and the ancestor ids that must be open for them.
 */
export function filterSessionTree<T extends SessionTreeNode>(
  sessions: T[],
  matches: (session: T) => boolean,
): { sessions: T[]; autoExpanded: Set<string> } {
  const byId = new Map(sessions.map((session) => [session.session_id, session]));
  const kept = new Set<string>();
  const autoExpanded = new Set<string>();

  for (const session of sessions) {
    if (!matches(session)) continue;
    kept.add(session.session_id);
    let parentId = session.parent_session?.session_id;
    // Walking up by hand keeps the guard local: a corrupt edge cannot loop.
    const walked = new Set<string>([session.session_id]);
    while (parentId && byId.has(parentId) && !walked.has(parentId)) {
      walked.add(parentId);
      kept.add(parentId);
      autoExpanded.add(parentId);
      parentId = byId.get(parentId)?.parent_session?.session_id;
    }
  }

  return {
    sessions: sessions.filter((session) => kept.has(session.session_id)),
    autoExpanded,
  };
}

/**
 * Decide whether a parent shows its children.
 *
 * Two inputs combine: what the user last chose (`isRemembered`) and what the
 * active filter forces open (`autoExpanded`). A per-filter manual collapse
 * (`filterCollapsed`) overrides both for the current view.
 *
 * Args:
 *   autoExpanded: Ancestors the filter has to open to reveal a match.
 *   filterCollapsed: Branches the user collapsed while the filter was on.
 *   isRemembered: Remembered fold state of a session.
 *
 * Returns:
 *   A predicate for `buildSessionTreeRows`.
 */
export function sessionBranchExpanded(
  autoExpanded: Set<string>,
  filterCollapsed: Set<string>,
  isRemembered: (sessionId: string) => boolean,
): (sessionId: string) => boolean {
  return (sessionId) =>
    !filterCollapsed.has(sessionId) &&
    (isRemembered(sessionId) || autoExpanded.has(sessionId));
}

/**
 * Inline indentation for a tree row.
 *
 * Args:
 *   depth: Nesting level of the row.
 *
 * Returns:
 *   A style object, or undefined for a top-level row.
 */
export function sessionTreeIndentStyle(
  depth: number,
): Record<string, string> | undefined {
  if (depth <= 0) return undefined;
  const levels = Math.min(depth, SESSION_TREE_MAX_INDENT);
  return { paddingLeft: `${levels * SESSION_TREE_INDENT_PX + 6}px` };
}
