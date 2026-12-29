import type { DeclaredOrder } from "@/types/index";

/** Match Python's sorted(), including code points outside the BMP. */
export function compareNames(left: string, right: string): number {
  const other = right[Symbol.iterator]();
  for (const char of left) {
    const next = other.next();
    if (next.done) return 1;
    if (char !== next.value) return char.codePointAt(0)! - next.value.codePointAt(0)!;
  }
  return other.next().done ? 0 : -1;
}

/** Match is_reordered in composer/state_comparison.py. Added rows are shown in name order. */
export function isReordered(before: readonly string[], after: readonly string[]): boolean {
  const oldNames = new Set(before);
  const newNames = new Set(after);
  const kept = [...oldNames].filter((name) => newNames.has(name));
  const added = [...newNames].filter((name) => !oldNames.has(name)).sort(compareNames);
  const expected = [...kept, ...added];
  return [...newNames].some((name, index) => name !== expected[index]);
}

export interface OrderChange {
  before: readonly string[];
  after: readonly string[];
}

export function branchChange(
  before: DeclaredOrder, after: DeclaredOrder, id: string, nodeType: unknown,
): OrderChange | null {
  if (nodeType !== "coalesce" && nodeType !== "row_union") return null;
  const earlier = before.branches[id];
  const later = after.branches[id];
  if (!Array.isArray(earlier) || !earlier.length || !Array.isArray(later) || !isReordered(earlier, later)) return null;
  return { before: earlier, after: later };
}
