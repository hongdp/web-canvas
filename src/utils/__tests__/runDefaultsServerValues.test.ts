/**
 * The Settings form shows a provider's default step count from
 * utils/runDefaults, a hand-kept copy of the value the server applies
 * (scripts/wc_text/policy.py). The server's value is recorded in its own
 * golden file, scripts/parity/fixtures/policy.json; this reads that file and
 * checks the form's copy against it, so a changed server default fails here
 * until the form is updated.
 *
 * Read-only: the fixture belongs to the Python suite (test_parity.py).
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'
import { defaultMaxSteps } from '../runDefaults'

const POLICY_FIXTURE = resolve(dirname(fileURLToPath(import.meta.url)), '../../../scripts/parity/fixtures/policy.json')

interface Case { input: unknown[]; output: unknown }

describe('defaultMaxSteps', () => {
  it("equals the server's default for every provider its fixture records", () => {
    const fixture = JSON.parse(readFileSync(POLICY_FIXTURE, 'utf8')) as { cases?: Record<string, Case[]> }
    const cases = fixture.cases?.default_max_steps
    if (!Array.isArray(cases) || cases.length === 0) {
      throw new Error(`No default_max_steps cases in ${POLICY_FIXTURE}: the server default this test pins has moved.`)
    }
    for (const { input, output } of cases) {
      const provider = String(input[0])
      expect({ provider, steps: defaultMaxSteps(provider) }).toEqual({ provider, steps: output })
    }
  })
})
