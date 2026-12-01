# JiuwenSwarm Electron desktop shell

This package is the Electron replacement for the current pywebview desktop
window. It keeps the existing Python backend and Web frontend server, and adds
an isolated browser `WebContentsView` on the right side of the application.

## Local files and downloads

App Market HTML entries use one WebContentsView per stable app ID, normally
hosted in a separate BaseWindow. Windows have WorkSwarm branding and skip taskbar buttons. Minimizing hides
them; the market's Open / restore action restores the existing page without reload.
Edit creates an empty conversation in the source conversation’s project, with
the app source path as an unsent draft and an app tab in the
right sidebar. Electron moves the same native page into the main window; Open /
restore moves it back without reloading or changing the app's storage partition.
Returning to an edit session ensures its native page exists; after manually
closing the standalone window, the page is recreated using the running app's
entry and persistent partition. The editor's Reload app preview action reloads
only the page, without restarting its service or clearing browser storage.
The regular Web client reuses its sandboxed iframe in both market and editor
panels, with expand, hide and close actions; it does not use Electron viewport APIs. Apps must allow embedding.
Manual closing does not stop the service. Successful market stop/delete closes
only that app's page; storage is not cleared. The main window owns cleanup on exit.
App windows retain persist:app-market-<appId>, sandbox isolation and no preload or
Node integration. Permissions are denied by default. They do not depend on chat
sessions or the browser headless setting. Saves and NPC checkpoints belong to the
application. Browser storage follows URL origins and is not merged across Web and
Electron; changing service ports does not migrate localStorage automatically.
Regression check: node --test tests/electron/app_market_windows.test.cjs.

Native file drops use the preload's `webUtils.getPathForFile` bridge and the
shared local-file consumer for chat attachments and connector package imports.
Directories and virtual files without disk paths remain unsupported.
Switching chat sessions discards pending file-drop results from the previous
session, including when switching back before the file read finishes.
Downloads through the desktop save API offer a save dialog; cancelling does not
start a request. Data streams into a unique temporary file beside the chosen
destination and replaces it only after success; failures remove the temporary
file and preserve any existing destination.
At startup, installer download fragments (`*.exe.part`, `*.dmg.part`, and
`*.tar.gz.part`) older than 24 hours are removed from the configured data
directory's `.updates` folder. Recent files, complete installers, directories,
and update helper scripts are retained.

Regression checks: `node --test tests/electron/file_transfer.test.cjs` from the
repository root and `npm run test:desktop-file-drop` from the frontend directory.

## Development

From this directory:

```bash
npm install
npm run dev
```

`npm run dev` starts the Vite dev server first and navigates as soon as it
answers (HMR included). Electron then starts the Python services the same way
the pywebview desktop shell does: workspace preparation runs once in the
launcher, and AgentServer plus Gateway are spawned directly in parallel —
there is no `jiuwenswarm.app` supervisor process on this path. The frontend
reconnects its API/WebSocket traffic once the gateway is ready.

The following loopback ports must be available:

- `127.0.0.1:19000` — JiuwenSwarm backend
- `127.0.0.1:5173` — built frontend and API/WebSocket proxy

## Process model

- The trusted Electron renderer loads `http://127.0.0.1:5173`.
- The remote browser uses a separate persistent Electron session named
  `persist:jiuwenswarm-browser`.
- Remote browser pages have Node integration disabled, context isolation and
  Chromium sandboxing enabled, and no preload script.
- The preload exposes a narrow `window.jiuwenDesktop` API to the trusted
  renderer. It also provides the existing `window.pywebview.api` names while
  the two desktop shells coexist.

## Packaged backend contract

In development, services are launched through `uv`. In a packaged Electron
application, `main.cjs` expects the existing PyInstaller directory to be copied
to Electron's resources as:

```text
resources/backend/jiuwenswarm       # macOS/Linux
resources/backend/jiuwenswarm.exe   # Windows
```

The executable must retain the existing `--desktop-run-app` and
`--desktop-run-web` dispatch flags. The Electron build scripts are independent
from the current pywebview build scripts. On macOS,
`NOSIGN=1 bash scripts/build-electron-exe.sh` produces a local-only DMG, while
`NOTARIZE=1 bash scripts/build-electron-exe.sh` signs and notarizes both the app
and DMG, staples the tickets, and requires the final Gatekeeper assessment to
pass. Install Node >=22.12.0 through `NODE_DIR` or let the build download it;
the same runtime builds the frontend/Electron dependencies and is bundled for
backend skills. Electron DMGs are named
`<DisplayName>-<version>-macos.dmg`, matching the canonical `build_config.py`
name used by the Python desktop package. Test artifacts retain the distinct
`electron-test` or `electron-frontend-test` names.

Current macOS packages are ARM64 Electron DMGs only; Intel (x86_64) Mac packages and Universal binaries are not supported. Build and validate packages in a native arm64 environment on an Apple Silicon Mac. The existing
backend installer selection is unchanged, so it does not block pywebview clients
from selecting the first Electron release. The Electron macOS install helper
verifies the native architecture and stages a signed, Gatekeeper-approved app before
quitting, waits for Electron and its backend children/ports, replaces the app,
and relaunches it. A failed swap restores the previous app. Logs are written to
`<data-dir>/logs/electron-update.log`. Updates from a mounted DMG or test build
are rejected; first copy the app into a writable installation directory.
The old pywebview macOS helper replaces the entire app bundle, independently
of its UI framework. Validate that migration separately from Electron-to-Electron
updates, using the supported old client and the signed release artifact.
Private information-collection agreements and daily-activity integration are
not included in this public packaging path.

## Application plugin pages

An application plugin's iframe page can open native pages beside itself in the
main window. The plugin's manifest names the origins it may show in
`desktop_pages` (`scheme://host` for any port, or `scheme://host:port`). The
page speaks the closed postMessage protocol `workswarm.pages`, version 1, in the
shape of the presentation window's protocol (`src/applicationPlugins/pluginPages.ts`
of the web front end):

- the page posts `{protocol, version, type: "ready"}`; the host answers `ready`
  once it takes the frame's requests;
- a request is `{protocol, version, type: "request", id, action, params}` with
  `action` one of `open {pageId, url}`, `place {pageId, x, y, width, height}`,
  `show`, `hide`, `navigate {pageId, move: back|forward|reload}`, `capture` and
  `close`, each `{pageId}` otherwise; the host answers
  `{type: "result", id, ok, value | error}`;
- the host reports `{type: "state", pageId, url, title, loading, canGoBack,
  canGoForward}` after each navigation and `{type: "closed", pageId, reason}`.

The renderer that drew the frame accepts a message only from that frame, maps a
`place` rectangle from the frame's coordinates into the window's and clips it to
the part of the frame in view. It places the pages again when the frame moves,
scrolls with an ancestor, changes size, or leaves or comes back into view; out of
view a page has no size. It calls `application_pages.cjs` through `jiuwenDesktop.pages`. The
main process accepts those calls only from the main window's main frame. Each
page is a sandboxed `WebContentsView` in the plugin's own persistent partition
`persist:jiuwenswarm-plugin-<id>`, apart from the browser panels' profile, with
permission requests refused; it shows only addresses within the declared origins
and navigates only within them. Several pages show at once, the last shown on
top. A frame's pages close when the frame leaves the page, when a new document
loads in the frame, when the main window navigates and when its renderer exits.
The protocol passes nothing of `jiuwenDesktop` to the plugin page.

Regression checks: `npm run test:application-pages` from this directory and
`npm run test:plugin-pages` from the frontend directory.

## Application plugin desktop actions

An application plugin's iframe page can ask the desktop app for actions a person
starts in the page. The page speaks the closed postMessage protocol
`workswarm.desktop`, version 1 (`src/applicationPlugins/pluginDesktop.ts` of the
web front end):

- the page posts `{protocol, version, type: "ready"}`; the host answers
  `{type: "ready", actions}` with the actions the plugin's manifest grants;
- a request is `{protocol, version, type: "request", id, action, params}`; the
  host answers `{type: "result", id, ok, value | error}`.

| Action | Params | Manifest grant | What the host does |
| --- | --- | --- | --- |
| `openExternal` | `{url}` | `external_links`: `https://host[:port]` origins | hands an `https` address to the system browser once the person agrees in the desktop's dialog, which names the exact address and the plugin. For a declared origin the dialog offers "Don't ask again for <origin> from this plugin", kept per plugin and origin in `application-plugin-links.json` of the app's data folder; an undeclared origin is asked every time. Answers `{opened}`; a frame that went away while the person answered gets `FRAME_NOT_ATTACHED`, and nothing is recorded or opened |
| `openFile` | `{sessionId, path, line, reveal}` | `session_files: true` | opens nothing of a session until the person allows this plugin in the desktop's dialog, which names the plugin, the session's title (its ID when it has none) and its folder, with Cancel as the default. Allow is kept per plugin and session, with the folder, in `application-plugin-sessions.json` of the app's data folder, and covers opening files and folders and showing them in the file manager; a request for that session in another folder asks again. Cancel keeps nothing and answers `{opened: false}`. The frame and the session are checked again after the person answers and after the path is resolved, just before the editor or the file manager is called: a frame that went away gets `FRAME_NOT_ATTACHED`, a session Swarm deleted meanwhile gets `SESSION_DELETED`, and nothing is recorded or opened. The renderer gives the same `SESSION_DELETED` to an open whose read of the session's record a deletion overtook, before it reaches the desktop app. A session's consents are forgotten when Swarm reports it deleted (`session.deleted`). Opens a file of the session's folder in the person's code editor at the line (Cursor, VS Code or Zed, through its address), or shows it in the file manager; opens a folder of it, `.` for the session's folder itself, in the same editor (with no line), or shows it in the file manager; a path that leads outside the folder, links resolved, is refused. The renderer reads the folder and the title (`title`) from Swarm's session record: the folder is `worktree_dir` when the session works in its own worktree of its project, else `project_dir`; a session whose record has `worktree_invalid: true` (with `worktree_error`) is refused with `WORKTREE_INVALID`, with no fallback to the project |
| `chooseFolder` | `{}` | `commands: true` | asks the person for a folder in the system dialog, titled with the plugin's name; answers `{folder}` (`null` when cancelled) and keeps the folder as one this plugin's commands may run in while the app runs |
| `runCommand` | `{folder, command}` | `commands: true` | asks the person first, every time, in the desktop's dialog that shows the exact command line, the folder and the plugin, with Cancel as the default and no "don't ask again"; answers `{commandId: null}` when the person cancels, and refuses with `FRAME_NOT_ATTACHED` when the frame went away meanwhile. Once approved, runs the command line in the platform shell (`$SHELL -lc`, or `cmd.exe /d /s /c`) in a folder the person chose for this plugin, with the app's environment less its own and secret-looking variables; answers `{commandId}` and reports `{type: "command", commandId, event}` messages: `started`, `output` (`stream`, `chunk`, at most 2 MiB in all), `exited` (`exitCode`, `signal`), `cancelled`, `error` |
| `cancelCommand` | `{commandId}` | `commands: true` | stops a running command and its process group; answers `{cancelled}` |

The renderer that drew the frame accepts a message only from that frame, only
for a granted action, and, for `openFile`, `chooseFolder` and `runCommand`, only
while the person's own input in the frame is active (transient user activation),
which keeps a page from asking unprompted; the desktop's own dialogs authorize.
It calls `application_desktop.cjs` through
`jiuwenDesktop.pluginDesktop`. The main process accepts those calls only from the
main window's main frame and checks each request again. A frame's commands stop
when the frame leaves the page, when a new document loads in it, when the main
window navigates and when its renderer exits. The protocol passes nothing of
`jiuwenDesktop` to the plugin page.

Regression checks: `npm run test:application-desktop` from this directory and
`npm run test:plugin-desktop` from the frontend directory.

## Links to session files in the chat

In the desktop app, a Markdown link of Swarm's chat whose target is a path opens
that file of the session's folder in the person's code editor
(`src/features/chatFileLinks.ts` of the web front end). The target is relative to
the folder (`src/calc.py`, `./README.md`) or absolute inside it, a Windows path
with its drive (`C:\proj\src\calc.py`) too, with an optional line as `path:12`
or `path#L12`. The chat keeps such a Windows target for this handler; the
Markdown renderer's URL check would read its drive as a scheme. The renderer reads the folder from Swarm's
session record, as for `openFile` (the worktree, else the project), and calls
`jiuwenDesktop.openChatFile(folder, path, line)`. The main process accepts the
call (`desktop:chat:open-file`) only from the main window's main frame, opens only
a path inside the folder, links resolved, and calls the same editor address as
`openFile`. The person's click is the request: no dialog shows and nothing is
kept. A refused open shows its reason in a toast. Any other link of the chat
opens in a new window. On the web the chat's links work as the Markdown renderer
handles them.

## Browser-agent boundary

Electron enables a loopback-only CDP endpoint on a launcher-selected ephemeral
port before `app.ready`. Python services receive the endpoint and authenticated
target resolver. When each MCP process starts, the resolver creates or reuses
its panel's `WebContentsView` and returns its exact DevTools TargetID.
BrowserAgent runs in `remote` mode against the persistent Electron session
used by the visible panes.

Packaged builds allocate a non-zero CDP port before Chromium starts. A short
Node worker selects an available loopback port without relaunching Electron.
`--remote-debugging-port=0` enables Chromium's automation marker in human-operated
OAuth windows as well as browser-agent pages, and can interfere with sign-in.
`JIUWENSWARM_ELECTRON_CDP_PORT` still accepts an explicit non-zero port. If automatic
allocation fails, the embedded agent browser is disabled; the app does not fall
back to port zero. OAuth continues to use the existing embedded login window.
The temporary reservation is released before Chromium binds, as in the development
launcher; another process can still claim that port in the intervening window.
A configured port is not treated as ready: after creating the main window, the
shell waits up to five seconds for its own DevTools TargetID to appear at that
endpoint. HTTP requests have absolute timeouts, including unresponsive listeners.
Only then does it enable the Agent browser, start the target resolver and publish
or pass the endpoint to backend processes. A missing or foreign endpoint disables
the Agent browser for this launch without falling back to port zero or restarting
the app. This check applies to automatically allocated and manually selected ports.

打包版会在 Chromium 启动前自动选择非零的本机 CDP 端口，使用短生命周期的 Node
工作线程完成端口分配，避免再次启动 Electron。端口 `0` 会使人工 OAuth 登录窗口
也带上 Chromium 自动化标记，可能干扰登录。仍支持通过
`JIUWENSWARM_ELECTRON_CDP_PORT` 指定非零端口；分配失败时禁用内置 Agent 浏览器，
不回退到端口 `0`。OAuth 继续使用现有内置登录窗口。临时预留会在 Chromium 绑定前
释放，与开发启动器相同，因此仍存在被其他进程抢占端口的短暂窗口。选定端口并不
代表 CDP 已就绪：创建主窗口后，应用最多等待 5 秒，确认该端点包含本窗口的
DevTools TargetID；HTTP 请求具有绝对超时，防止占用端口的服务不响应。确认后才
启用 Agent 浏览器、启动 target resolver、发布发现文件并向后端传递端点。端点
不可用或属于其他实例时，本次启动禁用 Agent 浏览器，不回退端口 0，也不自动重启
应用。自动分配和手动指定的端口均执行该检查。

Regression check / 回归验证（repository root / 仓库根目录）:
`node --test tests/electron/cdp_port.test.cjs`.

With the development Electron runtime installed, validate the real Chromium
endpoint and window signals using an isolated profile / 安装开发版 Electron
运行时后，可使用独立目录验证实际 Chromium 端口及窗口标识：

```bash
SWARM_TEST_CDP_PROFILE="$(mktemp -d)" \
SWARM_TEST_CDP_RESULT=/tmp/workswarm-cdp-result.json \
jiuwenswarm/channels/desktop/electron/node_modules/.bin/electron \
  tests/electron/cdp_port.integration.cjs
```

The target-aware Playwright MCP adapter routes normal page operations to one
TargetID. Every conversation/member pair gets an independent page and MCP
registration, including single-agent conversations. The browser pane has member
tabs; switching or hiding a tab does not stop background automation. Popups are
still redirected into their owning page; this is not a full Chrome tab manager.

Browser settings' `browser.headless` also controls embedded page presentation.
Headed mode keeps the normal browser tab and automatic single-agent expansion;
headless mode hides the browser tab and all native views, while MCP operations
continue on the same pages. Switching display modes does not itself close or
navigate those views, change their TargetIDs, or clear their login state. Electron
implements this as background WebContentsViews, not a separate headless Chrome
process. The default is headless, including while the saved setting is loading.
After a successful settings save the presentation updates without restarting
Electron. Failed saves leave the effective mode unchanged. HTML/Markdown file
links use the normal artifact preview in headless mode rather than navigating a
background task's page.

All browser panels use `persist:jiuwenswarm-browser`, separate from the trusted
UI's session. Cookies and origin-scoped local storage are shared across members
and conversations and survive restarts. Page navigation and sessionStorage are
independent. Signing out or switching accounts therefore affects other panels
on that site. Existing per-conversation profile directories are preserved but
not merged automatically: log in once in the new shared profile. External
Chrome profiles are not imported.

### Swarm external Chrome fallback

In Electron, a non-empty `browser.chrome_path` saved in Browser settings selects
the SDK's managed external Chrome for Swarm members only. It honors the same
`browser.headless` setting as CLI/pywebview. Each conversation/member owns its
MCP connection, debugging port and persistent profile under the user workspace's
`.browser-profiles/swarm_<identity>` directory. External tasks do not open an
empty embedded panel. An invalid path produces the managed Chrome launch error;
it does not silently switch to another browser.

Leave Chrome's path empty to use independent Electron member panels with shared
login state. Single-agent conversations always retain Electron panels regardless
of the saved Chrome path. CLI/pywebview and explicit launch-environment driver
overrides keep their previous behavior.

External Chrome profiles are separate from each other and from Electron's shared
cookie store. They are reused for the same conversation/member, not migrated or
merged. Apply browser settings before creating a team; existing running teams
are not migrated between backends mid-task. Recreate the team after a backend
change. The external fallback uses the normal bundled MCP/Node resolver, so
packaged builds must retain their backend Node runtime (or provide Node >=20).

`browser_run_code_unsafe` is available as in the upstream SDK, and
`browser_run_code` is a compatibility alias with the same unsafe semantics.
This restores SDK metadata/probe/batch RPCs. Both execute arbitrary JavaScript
in the MCP process and are RCE-equivalent: the page proxy is routing protection,
not a sandbox for malicious code. Do not use this mode for untrusted agents or
scripts. Shell-owned close/install/tab-list tools remain unavailable.

The MCP wrapper acquires a page lease on startup and releases it on exit.
Hidden pages with live MCP owners, and pages still being created, cannot be
evicted. Eight pages is a soft cache limit; concurrent owners may exceed it.
Dead-process leases are pruned during eviction. Reconnecting resolves a fresh
TargetID instead of reusing a stale ID cached in an agent spec.

Ordinary CLI/pywebview backends do not auto-attach to a discovered Electron.
For an externally started backend used with a frontend-only Electron build,
explicitly set `JIUWENSWARM_ELECTRON_BROWSER=1` and `BROWSER_DRIVER=remote` in
that backend's launch environment. An explicit managed/extension driver wins.
On the next browser configuration refresh, discovery restores only its own
overrides if the heartbeat expired or the shell exited, without overwriting
later user configuration.
Set `JIUWENSWARM_BROWSER_FORCE_MANAGED=1` in the Electron launch environment to
keep BrowserAgent on external managed Chrome instead of the built-in panels.

The CDP endpoint is loopback-only but unauthenticated: any local process could
connect to it and drive any exposed WebContents, including the trusted
renderer. This is an accepted risk of the current design — the Playwright
adapter needs an HTTP endpoint. The resolver requires a per-launch bearer token,
but neither it nor the page proxy isolates arbitrary unsafe code. Revisit if a
per-session authenticated transport becomes available.

Packaged builds bundle the pinned `@playwright/mcp` runtime (and its
`playwright` dependencies) under `resources/app/node_modules`. The backend
launches the wrapper with the app executable itself in Node mode
(`ELECTRON_RUN_AS_NODE=1`, forwarded through the openjiuwen env allowlist), so
the browser agent does not require a user-installed Node.js, an `npx` shim, or
a first-run npm download. Development mode still resolves `@playwright/mcp`
through `npx` on demand.

## Browser-agent validation matrix

Before release, validate these flows against a development build:

- Navigate manually, then continue from BrowserAgent; repeat in the opposite
  direction and verify the toolbar state follows agent navigation.
- Sign in manually, restart BrowserAgent tasks, and confirm cookies/storage
  remain in `persist:jiuwenswarm-browser` without appearing in managed Chrome.
- Run simultaneous tasks from different members and conversations; verify
  independent pages, shared login, and member-tab switching without interference.
- Configure a Chrome path and test headed/headless Swarm tasks alongside a
  single-agent task: Swarm uses separate external Chrome instances while the
  single agent remains embedded. Clear the path and create a new team to verify
  embedded member panels are restored.
- Exercise `window.open`, target-blank links, downloads, and file save flows;
  no detached page may appear and downloads must complete through Electron.
- Crash the sideview renderer and the MCP subprocess independently; the view
  must reload/reconnect without exposing or navigating the trusted Jiuwen UI.
- Restart the whole app and verify authentication persistence plus a fresh CDP
  port/TargetID binding.
- Quit during an active task and confirm MCP, Python service trees, and the CDP
  listener all terminate while the Electron-owned view is never closed by MCP.

Automated browser checks: `npm run test:browser`. For the real Electron/MCP
integration test, set `SWARM_TEST_MODULES` to a `node_modules` directory containing
the pinned `@playwright/mcp@0.0.78`, then run `npm run test:browser:integration`.
Install frontend dependencies and the repository `.venv` first. The test uses a
temporary Electron profile, synthetic cookies and local pages only; it covers
the actual SDK probe scripts, IPC tabs, busy-page eviction and restart persistence.
Set `SWARM_TEST_CHROME` to a Chrome executable to additionally exercise two
external Swarm members in both headed and headless modes alongside Electron,
including managed port cleanup. This check uses temporary profiles only.
