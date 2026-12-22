/**
 * start.sh's host flags and storage directory, end to end as far as a test can
 * go without starting a server: which command the script runs, what address
 * the dev server resolves to for the host that command names, and which
 * environment scripts/start-server.js hands the dev server and the API.
 *
 * Each script is run from a COPY in a temporary directory, and its PATH holds
 * NOTHING but stubs for the commands it calls: nothing is started, nothing is
 * stopped, and a command without a stub fails the test instead of running.
 * The env files they read are written there, with invented keys and values.
 */
import { spawnSync } from 'node:child_process'
import { chmodSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { resolveConfig } from 'vite'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '../..')

/** Writes `files` ({name: text}) into `dir`. */
const writeFiles = (dir: string, files: Record<string, string>) => {
  for (const [name, text] of Object.entries(files)) writeFileSync(join(dir, name), text)
}

describe.skipIf(process.platform === 'win32')('start.sh host flags', () => {
  let dir = ''
  let bin = ''

  const stub = (name: string, body: string) => {
    const file = join(bin, name)
    writeFileSync(file, `#!/bin/sh\n${body}\n`)
    chmodSync(file, 0o755)
  }

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'start-script-'))
    bin = join(dir, 'bin')
    mkdirSync(bin)
    copyFileSync(join(repoRoot, 'start.sh'), join(dir, 'start.sh'))
    // The storage directory is read with the project's own Vite, as start-server.js reads it.
    symlinkSync(join(repoRoot, 'node_modules'), join(dir, 'node_modules'))
    // One argument per line, so an argument holding a space stays one line.
    stub('npm', `printf '%s\\n' "$@" > "${dir}/npm.args"`)
    stub('node', `exec "${process.execPath}" "$@"`)
    stub('pkill', `echo "$@" >> "${dir}/pkill.calls"`)
    stub('pgrep', 'exit 1')
    stub('sleep', 'exit 0')
    stub('nohup', 'exec "$@"')
    stub('dirname', 'echo "${1%/*}"')
  })

  afterEach(() => {
    unlinkSync(join(dir, 'node_modules'))   // the link only, never what it points to
    rmSync(dir, { recursive: true, force: true })
  })

  /** Runs the copy (with `env` beside the stubs' PATH) and returns what it printed and the arguments `npm` was started with. */
  const runWith = async (env: Record<string, string>, ...flags: string[]) => {
    const argsFile = join(dir, 'npm.args')
    rmSync(argsFile, { force: true })
    const result = spawnSync('/bin/bash', [join(dir, 'start.sh'), ...flags], {
      env: { ...env, PATH: bin },
      encoding: 'utf-8',
      timeout: 10_000,
    })
    // --daemon starts npm in the background: give the stub a moment to write.
    for (let i = 0; i < 100 && !existsSync(argsFile); i++) await new Promise(r => setTimeout(r, 20))
    return {
      status: result.status,
      stdout: result.stdout,
      npmArgs: readFileSync(argsFile, 'utf-8').trimEnd().split('\n'),
      stopped: readFileSync(join(dir, 'pkill.calls'), 'utf-8'),
    }
  }
  const run = (...flags: string[]) => runWith({}, ...flags)
  /** The storage directory start.sh hands `npm run dev`. */
  const storageDir = async (env: Record<string, string>, ...flags: string[]) => {
    const { npmArgs } = await runWith(env, ...flags)
    return npmArgs[npmArgs.indexOf('--storage-dir') + 1]
  }

  const exposed = ['run', 'dev', '--', '--storage-dir', 'storage', '--host']
  const loopback = [...exposed, '127.0.0.1']

  it('exposes the server to the network by default and with --host', async () => {
    const bare = await run()
    expect(bare.status).toBe(0)
    expect(bare.npmArgs).toEqual(exposed)
    expect(bare.stdout).toContain('Exposing server to local network: Yes')
    // The stop commands went to the stub, not to the real pkill.
    expect(bare.stopped).toContain('scripts/start-server.js')

    const named = await run('--host')
    expect(named.npmArgs).toEqual(exposed)
    expect(named.stdout).toContain('Exposing server to local network: Yes')
  })

  it('names the loopback address with --no-host', async () => {
    const local = await run('--no-host')
    expect(local.status).toBe(0)
    expect(local.npmArgs).toEqual(loopback)
    expect(local.stdout).toContain('Exposing server to local network: No (localhost only)')
  })

  it('lets the later of --host and --no-host decide', async () => {
    expect((await run('--no-host', '--host')).npmArgs).toEqual(exposed)
    expect((await run('--host', '--no-host')).npmArgs).toEqual(loopback)
  })

  it('passes the same host arguments in the background', async () => {
    expect((await run('--daemon')).npmArgs).toEqual(exposed)
    expect((await run('--no-host', '--daemon')).npmArgs).toEqual(loopback)
  })

  it('keeps a storage directory with a space as one argument', async () => {
    const result = await run('--storage-dir', 'my books', '--no-host')
    expect(result.npmArgs).toEqual(['run', 'dev', '--', '--storage-dir', 'my books', '--host', '127.0.0.1'])
  })

  it('takes the storage directory from a single .env as written', async () => {
    writeFiles(dir, { '.env': 'VITE_PROBE_SOURCE=from-env\nVITE_STORAGE_DIR=books\n' })
    expect(await storageDir({})).toBe('books')
  })

  it('reads the storage directory as start-server.js does: .env.local over .env, quotes removed', async () => {
    writeFiles(dir, { '.env': 'VITE_STORAGE_DIR=books\n', '.env.local': 'VITE_STORAGE_DIR="local books"\n' })
    expect(await storageDir({})).toBe('local books')
    writeFiles(dir, { '.env.local': "VITE_STORAGE_DIR='quoted books'  # a note\n" })
    expect(await storageDir({})).toBe('quoted books')
    writeFiles(dir, { '.env.development': 'VITE_STORAGE_DIR=dev-books\n' })
    expect(await storageDir({})).toBe('dev-books')
  })

  it('lets the shell, then an explicit --storage-dir, outrank the files', async () => {
    writeFiles(dir, { '.env': 'VITE_STORAGE_DIR=books\n', '.env.local': 'VITE_STORAGE_DIR=local-books\n' })
    expect(await storageDir({ VITE_STORAGE_DIR: 'shell-books' })).toBe('shell-books')
    expect(await storageDir({ VITE_STORAGE_DIR: 'shell-books' }, '--storage-dir', 'my books')).toBe('my books')
    expect(await storageDir({}, '--storage-dir', 'my books')).toBe('my books')
  })
})

describe.skipIf(process.platform === 'win32')('start-server.js env files', () => {
  // The copy imports a stand-in `vite`: the real loadEnv, and a createServer
  // that records what the dev server would be started with, then exits before
  // anything listens. The API it spawns first is a `python3` stub.
  const realVite = pathToFileURL(createRequire(join(repoRoot, 'package.json')).resolve('vite')).href
  let dir = ''

  beforeEach(() => {
    dir = realpathSync(mkdtempSync(join(tmpdir(), 'start-server-')))
    mkdirSync(join(dir, 'scripts'))
    copyFileSync(join(repoRoot, 'scripts', 'start-server.js'), join(dir, 'scripts', 'start-server.js'))
    const vite = join(dir, 'node_modules', 'vite')
    mkdirSync(vite, { recursive: true })
    writeFiles(vite, {
      'package.json': JSON.stringify({ name: 'vite', type: 'module', exports: './index.js' }),
      'index.js': [
        "import { writeFileSync } from 'node:fs'",
        `export { loadEnv } from ${JSON.stringify(realVite)}`,
        'export async function createServer(config) {',
        '  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => /^(VITE_|PROBE_)/.test(k)))',
        `  writeFileSync(${JSON.stringify(join(dir, 'started.json'))}, JSON.stringify({ mode: config.mode ?? null, env }))`,
        '  process.exit(0)',
        '}',
      ].join('\n'),
    })
    mkdirSync(join(dir, 'bin'))
    writeFileSync(join(dir, 'bin', 'python3'), '#!/bin/sh\nexit 0\n')
    chmodSync(join(dir, 'bin', 'python3'), 0o755)
  })

  afterEach(() => {
    rmSync(dir, { recursive: true, force: true })
  })

  /** Runs the copy with `files` written beside it and `env` as the shell's; what the dev server got. */
  const start = (files: Record<string, string>, env: Record<string, string> = {}, ...flags: string[]) => {
    writeFiles(dir, files)
    const result = spawnSync(process.execPath, [join(dir, 'scripts', 'start-server.js'), ...flags], {
      cwd: dir,
      env: { ...env, PATH: join(dir, 'bin'), HOME: dir },
      encoding: 'utf-8',
      timeout: 10_000,
    })
    expect(result.status, result.stderr).toBe(0)
    return JSON.parse(readFileSync(join(dir, 'started.json'), 'utf-8')) as { mode: string | null, env: Record<string, string> }
  }

  it('reads a single .env with plain values as written', () => {
    const { mode, env } = start({ '.env': '# a comment\nVITE_PROBE_SOURCE=from-env\nVITE_STORAGE_DIR=books\nPROBE_SERVER_ONLY=kept\n' })
    expect(env).toEqual({ VITE_PROBE_SOURCE: 'from-env', VITE_STORAGE_DIR: join(dir, 'books'), PROBE_SERVER_ONLY: 'kept' })
    expect(mode).toBeNull()
  })

  it('lets .env.local outrank .env, as Vite does', () => {
    const { env } = start({
      '.env': 'VITE_PROBE_SOURCE=from-env\nVITE_PROBE_ONLY_ENV=kept\nVITE_STORAGE_DIR=books\n',
      '.env.local': 'VITE_PROBE_SOURCE=from-env-local\nVITE_STORAGE_DIR=local-books\n',
    })
    expect(env.VITE_PROBE_SOURCE).toBe('from-env-local')
    expect(env.VITE_PROBE_ONLY_ENV).toBe('kept')
    expect(env.VITE_STORAGE_DIR).toBe(join(dir, 'local-books'))
  })

  it('removes quotes and a trailing comment, as Vite does', () => {
    const { env } = start({ '.env': 'VITE_PROBE_DQ="two words"\nVITE_PROBE_SQ=\'single\'\nVITE_PROBE_NOTE=plain # a note\n' })
    expect(env).toMatchObject({ VITE_PROBE_DQ: 'two words', VITE_PROBE_SQ: 'single', VITE_PROBE_NOTE: 'plain' })
  })

  it('keeps a quoted # and only a backslash-escaped $', () => {
    // The API inherits these values. Quotes protect `#`, but loadEnv expands
    // `$name` inside single quotes too: only `\$` keeps a literal dollar.
    const { env } = start({ '.env': [
      'PROBE_ESCAPED=pa\\$word',
      "PROBE_ESCAPED_SQ='reader:pa\\$word'",
      "PROBE_HASH_SQ='plain # note'",
      "PROBE_DOLLAR_SQ='pa$word'",
      'PROBE_DOLLAR_DIGIT=pa$1',
    ].join('\n') + '\n' })
    expect(env).toMatchObject({
      PROBE_ESCAPED: 'pa$word',
      PROBE_ESCAPED_SQ: 'reader:pa$word',
      PROBE_HASH_SQ: 'plain # note',
      // The trap: `$word` names an unset variable and expands to nothing.
      PROBE_DOLLAR_SQ: 'pa',
      // A `$` before a character that cannot start a name is kept.
      PROBE_DOLLAR_DIGIT: 'pa$1',
    })
  })

  it('never overwrites a key the shell already set', () => {
    const { env } = start({ '.env': 'VITE_PROBE_SOURCE=from-env\n', '.env.local': 'VITE_PROBE_SOURCE=from-env-local\n' },
      { VITE_PROBE_SOURCE: 'from-shell' })
    expect(env.VITE_PROBE_SOURCE).toBe('from-shell')
  })

  it('reads the mode files of the mode it starts in', () => {
    const files = { '.env': 'VITE_PROBE_SOURCE=from-env\n', '.env.development': 'VITE_PROBE_SOURCE=from-development\n',
      '.env.staging': 'VITE_PROBE_SOURCE=from-staging\n' }
    expect(start(files).env.VITE_PROBE_SOURCE).toBe('from-development')
    const staged = start(files, {}, '--mode', 'staging')
    expect(staged.env.VITE_PROBE_SOURCE).toBe('from-staging')
    expect(staged.mode).toBe('staging')
  })

  it('lets --storage-dir outrank the files and the shell', () => {
    const { env } = start({ '.env': 'VITE_STORAGE_DIR=books\n', '.env.local': 'VITE_STORAGE_DIR=local-books\n' },
      { VITE_STORAGE_DIR: 'shell-books' }, '--storage-dir', 'my books')
    expect(env.VITE_STORAGE_DIR).toBe(join(dir, 'my books'))
  })
})

describe('the dev server address', () => {
  // scripts/start-server.js hands `--host <value>` to Vite as an inline
  // `server.host`; this is what the project's own config makes of it.
  const hostFor = async (host: string | boolean | undefined) => {
    const config = await resolveConfig({ root: repoRoot, server: { host } }, 'serve')
    return config.server.host
  }

  it('listens on every interface unless a host is named', async () => {
    expect(await hostFor(undefined)).toBe(true)
    expect(await hostFor(true)).toBe(true)
  })

  it('listens on the loopback address when start.sh --no-host names it', async () => {
    expect(await hostFor('127.0.0.1')).toBe('127.0.0.1')
  })
})
