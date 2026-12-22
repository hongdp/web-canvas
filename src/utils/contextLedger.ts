/**
 * The context ledger's chapter fingerprint (docs/features/cache_first_context.md).
 *
 * The ledger itself — what has already been sent to the model, in the order
 * it was sent — is planned on the server (scripts/wc_text/context_ledger.py,
 * which also holds its rationale). The tab only fingerprints chapter bytes the
 * same way, so both sides agree on when a chapter changed; the Python
 * `hash_content` mirrors this function (parity fixture context_ledger.json).
 */

/**
 * Fingerprint chapter bytes. FNV-1a over the string: cheap, allocation-free,
 * and collisions only cost a missed invalidation of one chapter — this is not
 * a security boundary.
 */
export function hashContent(text: string): string {
  let h = 0x811c9dc5
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i)
    h = Math.imul(h, 0x01000193)
  }
  return `${(h >>> 0).toString(36)}-${text.length}`
}
