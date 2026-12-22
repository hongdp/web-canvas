/**
 * The two timestamps the chat and the version list print on every row.
 *
 * Problem: each row called `toLocaleTimeString` / `toLocaleString` with an
 *   options bag on every render. That builds a new Intl.DateTimeFormat per
 *   call (measured on V8: ~55 µs against ~3 µs for a reused one), and both
 *   lists re-render on every store update — tens of times a second while a
 *   turn streams.
 * Fix: one formatter per shape, built on first use and reused. The text is
 *   the same: with the fields named explicitly, toLocale*String adds no
 *   default components, so it is this very formatter. The locale and time
 *   zone are therefore the ones in effect at first use.
 */
const lazyFormatter = (options: Intl.DateTimeFormatOptions) => {
  let formatter: Intl.DateTimeFormat | null = null
  return (timestamp: number | string | Date): string => {
    const date = new Date(timestamp)
    // toLocale*String prints this for an unreadable date; format() throws.
    if (Number.isNaN(date.getTime())) return 'Invalid Date'
    formatter ??= new Intl.DateTimeFormat([], options)
    return formatter.format(date)
  }
}

/** A chat message's time of day, e.g. "09:41". */
export const formatClockTime = lazyFormatter({ hour: '2-digit', minute: '2-digit' })

/** A version snapshot's date and time, to the second. */
export const formatSnapshotTime = lazyFormatter({
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit'
})
