# Deployment

How to keep Web Canvas running on a machine you control. Installing it is in
the [README](../README.md); this covers running it as a service, upgrading,
HTTPS, logs and troubleshooting.

## Two ways to run it

| | Production (a release, or `npm run build`) | Development (`npm run dev`) |
|---|---|---|
| Processes | One: `api_server.py --serve-dist` | Two: the API on `127.0.0.1:3000`, Vite on `:5173` proxying `/api` |
| Needs | Python | Python and Node |
| Frontend changes | Rebuild (`npm run build`) | Hot reload |
| Backend changes | Restart the API | Restart the API (it does not reload itself) |

On Windows the installer (`WebCanvas-Setup-<version>.exe`, README "On
Windows") is the production shape: `WebCanvas.exe` is the frozen API server
(`packaging/windows/web_canvas_launcher.py`) serving the bundled app on
`127.0.0.1:3000` or the next free port, with its data in
`%LOCALAPPDATA%\WebCanvas` (`--storage-dir …\storage`, `WEB_CANVAS_DB_DIR=…\db`).
It is built and smoke-tested by `.github/workflows/windows-installer.yml` for
every published release and attached to it.

## As a systemd user service (production)

`~/.config/systemd/user/web-canvas.service`:

```ini
[Unit]
Description=Web Canvas
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/web_canvas
ExecStart=/opt/web_canvas/.venv/bin/python3 scripts/api_server.py --serve-dist --host 0.0.0.0 --port 8443 \
  --storage-dir /var/lib/web_canvas --ssl-certfile certs/server-cert.pem --ssl-keyfile certs/server-key.pem
Restart=always
RestartSec=2
StandardOutput=append:/opt/web_canvas/api-server.log
StandardError=append:/opt/web_canvas/api-server.log

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now web-canvas
loginctl enable-linger "$USER"       # keep it running when you are logged out
```

A development deployment uses two units instead: one running
`api_server.py --host 127.0.0.1 --port 3000`, one running `npm run dev`'s Vite
(`npx vite --host`) in the repository.

## Upgrading

Extract the new release next to the old one (or `git pull` and
`npm run build`), keep the same `--storage-dir` and `.local_db/` (copy
`.local_db/` into the new directory, or upgrade in place), reinstall
`requirements.txt`, and restart. Database migrations run at startup; back up
`.local_db/metadata.db` before upgrading.

Restart when no turn is running: a server-side turn survives a restart (it
resumes from its last step), but the step in flight is redone.

## HTTPS

Sessions use `Secure` cookies, which browsers keep only over HTTPS or on
`localhost`. For access from other devices either terminate TLS in a reverse
proxy (nginx, Caddy) in front of `--host 127.0.0.1`, or let the server do it
with `--ssl-certfile` / `--ssl-keyfile`.

A self-signed certificate must list, as `IP Address` entries (not `DNS`),
every IP you browse to: Chrome lets a mismatch through after a click, but
Firefox then fails same-origin requests with "NetworkError when attempting to
fetch resource". Edit `[alt]` in `certs/san.cnf`, then:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -keyout certs/server-key.pem \
  -out certs/server-cert.pem -days 825 -config certs/san.cnf
openssl x509 -in certs/server-cert.pem -noout -ext subjectAltName   # check
```

Each browser accepts the certificate once ("Advanced" → proceed), and again
after it is regenerated. The development server uses `certs/dev-cert.pem` /
`certs/dev-key.pem` the same way.

## Pasted images and the web proxy

Pasting part of a web page into a chapter has the API server fetch its
images (docs/features/attachments_and_web.md §2f). It fetches public
addresses only; an image server on your LAN needs its address named, in the
API process's environment (with the systemd unit, in the service's
`Environment=`, then restart the API — the API does not read `.env`):

```bash
PASTE_IMAGE_LAN_HOSTS=lanpics.example.lan:9100/pics/,[fd00::10]:9100
```

**A named host is open to every account.** Registration is open, so anyone
who can sign up can have the server fetch from what you name here. Name
only what is meant to be read, and narrow an entry with a path prefix
(`host:port/pics/` allows only paths under `/pics/`; `/pics` is read as
`/pics/`). The prefix is checked on the path actually sent, and a path
with a dot segment (`..`, `%2e%2e`) or an encoded slash is refused.

The server also refuses its own interface networks unless they are named:
its own addresses, the on-link prefixes that hold them, its default
gateway, and its global IPv6 networks widened to `PASTE_LOCAL_IPV6_PREFIX`
(default 64: on a hosting provider a wider prefix would refuse neighbouring
customers' sites; at home, with a delegated /56 whose other /64s are also
your LAN, set it to 56). A tunnel's (WireGuard, Tailscale, tun/PPP) own
address is refused, but its routes and prefix are not counted as the LAN. What the host cannot see from its own
interfaces is not refused: in particular the router's public (WAN) address,
which hairpin NAT may forward into the LAN — name nothing there, and if
your router forwards ports, keep those services behind their own login.

### LAN links in chat

The agent's browser refuses LAN addresses. To let it open a page on your
LAN when YOU write its link in a chat message, name your account (and, for
a service behind a Basic-auth login, its credentials) in the API's
environment:

```bash
WEB_LAN_LINK_USERS=alice
WEB_LAN_CREDENTIALS=reader:secret@nas.example.lan:8080
```

Only the host:port of a link in your own message opens, never one a page
or the model came up with; loopback and link-local addresses never do.
Credentials go only to their host:port, and only from the page you
linked. A link to the API server's own LAN address opens too, on the port
you wrote. Name only your own accounts: registration is open. With
`WEB_PROXY` set, LAN links are off, because the proxy would resolve the
name, and the credentials would go wherever it points.

`WEB_PROXY` (e.g. `socks5://127.0.0.1:9050` for a local Tor) also carries
the public images of a paste. The server sends the proxy the address it has
checked, never the name alone, so the proxy cannot be steered to a private
address by its own lookup. Only a SOCKS proxy is used for pastes, and it
needs `pip install 'httpx[socks]'` (without it public images are refused,
and the API logs a warning at startup). A proxy URL counts as SOCKS when it
starts with `socks5://` or `socks5h://` (httpx has no SOCKS4). Behind
nginx or Caddy, a paste request finishes within ~55 s, under their usual
60 s proxy timeout. With an
HTTP proxy, public pasted images are refused — its tunnel cannot carry the TLS name of a pinned
address — and the API logs that at startup too.

## Model lifecycle & control plugins (optional)

Web Canvas core executes **zero subprocesses** and knows nothing about local
scripts, systemd units, Docker, or vendor-specific inference server APIs. To
start/stop local models or expose runtime controls (such as VRAM unloading or
LoRA adapter toggles) in the Settings modal, run one or more
loopback HTTP plugin sidecars and point `api_server.py` at them via its
environment (for example, `Environment=` / `EnvironmentFile=` in
`web-canvas.service`, then restart the API):

```bash
WEB_CANVAS_PLUGIN_URLS=http://127.0.0.1:9101
WEB_CANVAS_PLUGIN_TOKEN=replace-with-a-long-random-token
```

- `WEB_CANVAS_PLUGIN_URLS`: comma-separated loopback URLs. Only `localhost`,
  `127.0.0.1`, and `::1` over `http`/`https` are accepted (SSRF protection;
  non-loopback entries are ignored with a warning). When unset or empty, the
  feature is completely off — zero UI and zero network calls.
- `WEB_CANVAS_PLUGIN_TOKEN`: optional shared Bearer token sent as
  `Authorization: Bearer <token>` to plugins. It is never logged or sent to the
  browser.

Core enforces authentication and CSRF on `/api/plugins/*`, sanitizes plugin
payloads and renders all strings as plain text, refuses to stop a model with
HTTP 409 while a generation job or agent run is active/queued for it, and
auto-wakes a stopped managed model on demand before dispatching a call.
Automatic stop/start on model changes runs **only** on explicit provider or
model switches in Settings or the top header — never on book switches.

Two zero-dependency (Python standard library only) reference plugins ship in
`contrib/plugins/`:

- `contrib/plugins/ollama_vram.py` — stock Ollama VRAM manager (`--port 9101`,
  `--ollama-url http://127.0.0.1:11434`, `--keep-alive 30m`,
  `--token-env WEB_CANVAS_PLUGIN_TOKEN`). Loads models on start, unloads VRAM
  with `keep_alive: 0` on stop, and adds an `Unload VRAM` Settings action.
- `contrib/plugins/shell_models.py` — config-driven manager for local servers
  (llama.cpp, vLLM, systemd, Docker) with optional `exclusiveGroup` single-GPU
  mutual exclusion, `contextWindowFromModelsEndpoint`, and declarative `http` or
  `exec` controls (`--config /path/to/plugins.json --port 9101`).

Minimal systemd user unit (`~/.config/systemd/user/web-canvas-plugin.service`):

```ini
[Unit]
Description=Web Canvas Model Plugin Sidecar
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/web_canvas
EnvironmentFile=%h/.config/web-canvas/plugin.env
ExecStart=/usr/bin/python3 contrib/plugins/ollama_vram.py --port 9101 \
  --ollama-url http://127.0.0.1:11434 --keep-alive 30m --token-env WEB_CANVAS_PLUGIN_TOKEN
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
```

See [contrib/plugins/README.md](../contrib/plugins/README.md) for the complete
Protocol v1 specification, `shell_models.py` configuration schema, and custom
plugin guide.

## Logs

- `api-server.log` (or wherever the unit sends it): the API's own lines —
  job starts, time to first token, per-job usage with prompt-cache hits, a
  `prefix:` line saying where a request departs from the conversation's
  previous one, and a warning when the provider ended a reply abnormally
  (its stop reason and how much had streamed — never the reply's text).
- `.local_db/step-journal/<date>.jsonl` (kept 7 days): every finished step's
  reasoning, visible text and tool calls — why a turn did what it did; a
  step the provider ended abnormally carries its `stopReason`.
- `app.log`: the development orchestrator and Vite.

## Troubleshooting

| Symptom | Check | Fix |
|---|---|---|
| Login works on the server's own browser but not from another device | Is it plain HTTP? | Serve HTTPS (above) |
| "NetworkError" in Firefox only | The certificate's SAN lacks the IP you browse to | Add it to `certs/san.cnf`, regenerate, re-accept |
| Every request fails | `systemctl --user status web-canvas`, the log's tail | Restart; check the Python dependencies and that the storage directory is mounted |
| Port in use | `fuser 8443/tcp` | Stop the other process |
| A backend fix "did not work" | `ps -o lstart= -p $(pgrep -f api_server.py)` | The process predates the change: restart it |
| `--serve-dist: no index.html` | | `npm run build`, or install a release |
| The model has no web tools | `python -c "import playwright"` | Install Playwright and Chromium (README) |
