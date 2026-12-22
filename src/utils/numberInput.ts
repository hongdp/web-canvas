/**
 * The value of an optional whole-number setting typed into a number input:
 * `undefined` (use the default) for an empty, unreadable or negative entry,
 * otherwise the number rounded down. `allowZero` says whether 0 is a value of
 * its own (e.g. "no step limit") or also means "use the default".
 */
export function optionalInt(raw: string, allowZero: boolean): number | undefined {
  const n = Number(raw)
  if (raw === '' || !Number.isFinite(n) || n < 0 || (!allowZero && n === 0)) return undefined
  return Math.floor(n)
}
