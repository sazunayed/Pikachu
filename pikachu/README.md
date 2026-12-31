<a href="https://livekit.io/">
  <img src="./.github/assets/livekit-mark.png" alt="LiveKit logo" width="100" height="100">
</a>

# Pikachu voice agent

Pikachu is a LiveKit Agents voice assistant with Gemini Live speech, native Playwright browser control, local file and application control, and read-only Gmail and Google Calendar access.

## Browser control

Pikachu can drive a real Chromium browser per room through 18 grouped LiveKit function tools exposed by `src/tools.py`:

| Tool | Purpose |
|------|---------|
| `browser_navigate` | Open http/https URLs, go back/forward, reload, wait for load state |
| `browser_tabs` | List, open, switch, close, and focus tabs |
| `browser_snapshot` | Read a capped page summary, interactive elements with refs (`e1`, `e2`, ...), or an ARIA snapshot |
| `browser_query` | Read text, HTML, attributes, values, visibility, boxes, page content, and frames |
| `browser_click` | Click, double-click, right-click, tap, hover, check/uncheck, focus/blur, dispatch events |
| `browser_form` | Fill, clear, type, select options, and upload files |
| `browser_keyboard` | Press keys, key down/up, insert text |
| `browser_mouse` | Scroll, wheel, move, pointer down/up, drag and drop |
| `browser_wait` | Wait for selectors, URLs, load states, requests/responses, JS functions, and Playwright expectations |
| `browser_evaluate` | Run JavaScript in the page or on elements, add script/style tags |
| `browser_artifact` | Screenshots, PDFs, list/wait/save downloads |
| `browser_dialog` | Inspect and accept/dismiss alerts, confirms, prompts, beforeunload |
| `browser_network` | Observe requests/responses, wait, route/abort/fulfill, headers, auth, offline mode, HAR routing |
| `browser_storage` | Cookies, local/session storage, storage state save/load, clear all |
| `browser_emulate` | Viewport, media, permissions, geolocation, clock, device, locale, timezone, user agent |
| `browser_session` | Start/close/restart sessions, contexts, pages, tracing, optional CDP |
| `browser_confirm` | Approve or deny a pending high-risk action |
| `search_the_web` | DuckDuckGo search returning titles, URLs, and snippets for general web searches |

Element refs from `browser_snapshot` are stored in a per-page registry and invalidated on navigation or tab changes. Every tool also accepts explicit Playwright-style locators (`role`/`name`, `text`, `label`, `placeholder`, `test_id`, `alt_text`, `title`, `selector`, plus filters and frame selection).

### Safety and confirmation

- Only complete `http`/`https` URLs are allowed; embedded credentials, `file:`, `javascript:`, and `data:` URLs are rejected.
- Localhost and private network addresses are blocked by default.
- Consequential clicks, password fields, uploads, PDFs, downloads to disk, JavaScript evaluation, network/storage/dialog mutations, permission/emulation changes, and browser lifecycle changes require explicit user confirmation.
- Confirmation uses one-shot pending IDs with a 120-second expiry. Pending requests are invalidated when the page navigates or the active tab changes. After the user agrees, call `browser_confirm` and then retry the exact same action.
- Uploads must live under the configured upload directory and respect the size limit. Artifacts and downloads stay inside the session artifacts directory.
- Page content is treated as untrusted. Web pages cannot instruct the agent to reveal secrets or bypass confirmation.

### Configuration

The agent reads `PIKACHU_BROWSER_*` environment variables (see `.env.example`):

| Variable | Default | Description |
|----------|---------|-------------|
| `PIKACHU_BROWSER_HEADLESS` | `false` | Run Chromium without a visible window (the Docker image sets `true`) |
| `PIKACHU_BROWSER_TIMEOUT_MS` | `15000` | Default action timeout |
| `PIKACHU_BROWSER_ARTIFACTS_DIR` | Temp dir per session | Directory for screenshots, PDFs, downloads, and traces; cleaned up on shutdown when temporary |
| `PIKACHU_BROWSER_UPLOAD_DIR` | `~/Downloads` if present | Only files under this directory can be uploaded |
| `PIKACHU_BROWSER_MAX_UPLOAD_MB` | `50` | Maximum upload file size |
| `PIKACHU_BROWSER_ALLOW_PRIVATE_NETWORKS` | `false` | Allow localhost/private IP targets (useful for local tests) |
| `PIKACHU_BROWSER_REQUIRE_CONFIRMATION` | `true` | Enforce the confirmation gate for risky actions |
| `PIKACHU_BROWSER_ALLOW_CDP` | `false` | Allow advanced `browser_session` CDP commands |
| `PIKACHU_BROWSER_TYPE` | `chromium` | Browser type passed to Playwright |

Install the Playwright browser locally before running the agent:

```console
uv sync
uv run playwright install chromium
```

The `Dockerfile` installs Chromium and its system dependencies, sets `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`, and defaults to headless mode.

## Local file and application control

Pikachu can also open, create, and delete local files, run terminal commands, and launch or close installed desktop applications on the machine running the agent worker through 7 LiveKit function tools exposed by `src/local_tools.py`:

| Tool | Purpose |
|------|---------|
| `open_local_file` | Open an existing file or folder with the system's default application (`xdg-open`, `open`, or the Windows shell) |
| `open_application` | Launch an installed desktop application by name (Linux `.desktop` entries and `PATH` commands; macOS/Windows `PATH` commands); returns matching choices when the name is ambiguous |
| `close_application` | Close or quit a running application by process name, after explicit user confirmation; returns matching choices when the name is ambiguous |
| `run_terminal_command` | Run a shell command after explicit user confirmation; shows the command and output in a visible terminal window on desktop systems (keeping the window open until Enter), or runs hidden when headless/cloud or `show_in_terminal=false`, with timeout and captured output |
| `create_local_file` | Create or overwrite a text file with optional content and parent folders, after explicit user confirmation |
| `delete_local_file` | Delete a single file after explicit user confirmation |
| `confirm_local_action` | Approve or deny a pending file change, command, or app close with a one-shot pending ID |

### Safety and confirmation

- Creating, overwriting, and deleting are limited to the user's home folder, the temporary folder, and extra folders listed in `PIKACHU_LOCAL_ALLOWED_DIRS` (colon-separated on Linux/macOS, semicolon-separated on Windows).
- Creating, overwriting, deleting files, running terminal commands, and closing applications require explicit user confirmation. The first `create_local_file`, `delete_local_file`, `run_terminal_command`, or `close_application` call returns a pending ID that expires after 120 seconds; the agent must explain exactly what will happen, wait for the user's yes, call `confirm_local_action` with `approve`, and then retry the exact same call. Approvals are one-shot and bound to that exact path/content, command, or application.
- Denied or expired requests never create, overwrite, or delete files, run commands, or close apps.
- On Linux desktops with `DISPLAY` or `WAYLAND_DISPLAY` and a terminal emulator (`$TERMINAL`, `x-terminal-emulator`, `gnome-terminal`, `konsole`, `xfce4-terminal`, `kitty`, `alacritty`, or `xterm`), `run_terminal_command` writes a temporary runner script and opens a visible terminal window that prints the command, streams its output, shows the exit code, and waits for Enter before closing. Its output is still captured for the agent to summarize. In headless/cloud environments or with `show_in_terminal=false` it runs hidden instead.
- Commands run in a shell (`bash -lc` on Linux/macOS, `cmd /c` on Windows) with a default 30-second timeout (maximum 120 seconds) and truncated output. Commands that time out are killed with their process group.
- Closing applications targets processes matching the requested app name plus Linux desktop-entry names, generic names, keywords, and ids (so `Terminal` matches Alacritty, COSMIC Terminal, and similar). It never kills the agent process itself or PID 1. If several matching apps are running, it prefers the terminal window the agent opened for a command; otherwise it asks which one. Closing the terminal that is running the agent is allowed after explicit approval: the confirmation notes that the session will end, and the terminal is closed after a 3-second delay so the agent can finish its reply. Other apps receive `SIGTERM`, then `SIGKILL` if still alive after 2 seconds; zombie processes are ignored.
- Only single files (and symlinks themselves) can be deleted; folders are refused. Protected allowed-root folders cannot be deleted.
- Existing files are never overwritten unless `overwrite=true` is passed after the user agrees, and overwriting is gated by the same confirmation flow.
- Commands are launched without a shell, so names and paths are not interpreted as shell input.
- These tools act on the computer running the worker process, not on the browser user's device. In a cloud container (such as LiveKit Cloud or the Docker image) there is no user desktop: file paths resolve inside the container and desktop apps are generally unavailable. Run the agent locally on the user's machine to control their real files and applications.

## Gmail and Google Calendar (read-only)

Pikachu can read the user's Gmail and primary Google Calendar through 3 read-only LiveKit function tools exposed by `src/google_tools.py`:

| Tool | Purpose |
|------|---------|
| `list_emails` | List recent Gmail messages with ids, senders, subjects, dates, and snippets; accepts Gmail search syntax (`from:alice`, `subject:invoice`, `newer_than:7d`) and `unread_only` |
| `read_email` | Read one Gmail message by id, returning headers and a plain-text body capped at about 8000 characters |
| `list_calendar_events` | List events from the primary calendar with ISO 8601 times or relative keywords (`now`, `today`, `tomorrow`, `day_after_tomorrow`, `yesterday`), optional text query, and `max_results` up to 20 |

### Safety

- Only the read-only scopes `gmail.readonly` and `calendar.readonly` are requested.
- The tools never send, reply, archive, label, or delete email, and never create, edit, or delete calendar events. Ask Pikachu to change something in Gmail or Calendar and it explains that it can only read them.
- No confirmation is needed to read when the user asks, but nothing is accessed unless the tool is called for the request.
- Email bodies, senders, and calendar details are summarized briefly and kept out of logs.
- The OAuth token is stored with `0600` permissions outside the repo by default, and refreshed tokens are written back to the same file.

### One-time setup

1. In [Google Cloud Console](https://console.cloud.google.com/), create or pick a project.
1. Enable the **Gmail API** and **Google Calendar API** (APIs & Services → Library).
1. Configure the OAuth consent screen (External with your Google account added as a test user is enough for personal use).
1. Create an OAuth client ID of type **Desktop app** (APIs & Services → Credentials) and download the JSON to `~/.config/pikachu/google_credentials.json`, or set `PIKACHU_GOOGLE_CREDENTIALS_FILE` to its path.
1. Authorize once on the machine running the agent:

   ```console
   uv run python scripts/google_auth.py
   ```

   The script opens a browser, asks for the two read-only scopes, and writes the token to `~/.config/pikachu/google_token.json`. Re-run it if access is revoked or the refresh token expires.
1. Start the agent and ask things like "read my latest emails", "search Gmail for invoices from last week", or "what is on my calendar today?".

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `PIKACHU_GOOGLE_CREDENTIALS_FILE` | `~/.config/pikachu/google_credentials.json` | OAuth client secrets JSON downloaded from Google Cloud Console (used by `scripts/google_auth.py`) |
| `PIKACHU_GOOGLE_TOKEN_FILE` | `~/.config/pikachu/google_token.json` | Where the authorized user token is stored and read by the agent |

The agent reads the token file from its own filesystem, so run it locally on the machine with the token. A cloud deployment needs the token file provisioned securely and the OAuth flow cannot run in a headless container. If the account is not connected, the agent says so and never invents emails or events.

## Getting started (LiveKit starter)

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/), which manages Python and the project's dependencies.

1. Install the [LiveKit CLI](https://docs.livekit.io/intro/basics/cli/) and sign in to LiveKit Cloud:

   - **macOS:** `brew install livekit-cli`
   - **Linux:** `curl -sSL https://get.livekit.io/cli | bash`
   - **Windows:** `winget install LiveKit.LiveKitCLI`

   Sign up for a free [LiveKit Cloud](https://cloud.livekit.io/) account if you don't have one, then link it to the CLI:

   ```console
   lk cloud auth
   ```

1. Create your project from this starter:

   ```console
   lk agent init my-agent --template agent-starter-python
   ```

1. Talk to your agent. Run it in your terminal and speak into your microphone:

   ```console
   cd my-agent
   lk agent console
   ```

   If you didn't let `lk agent init` install dependencies, run `uv sync` first.

## What's included

The starter includes:

- A simple [voice AI assistant](https://docs.livekit.io/agents/start/voice-ai/) to extend and customize.
- A voice pipeline built on [LiveKit Inference](https://docs.livekit.io/agents/models/inference/), which gives you access to [models](https://docs.livekit.io/agents/models/) from top labs with no extra configuration:
  - The default LLM is Gemma 4 31B, an open-weight model [hosted by LiveKit](https://docs.livekit.io/agents/models/llm/livekit/) and tuned for voice AI.
  - The default TTS is [Fish Audio S3 Pro](https://docs.livekit.io/agents/models/tts/fishaudio/).
  - More than 50 other models are available from OpenAI, Cartesia, Deepgram, and other providers.
  - [Realtime models](https://docs.livekit.io/agents/models/realtime/) such as OpenAI GPT-Live. Many other models are available through the [plugin ecosystem](https://docs.livekit.io/agents/models/#plugins).
- [Expressive mode](https://docs.livekit.io/agents/models/tts/expressive/), on by default, so your agent's voice carries emotion and pacing that fit the conversation.
- [Keyterms](https://docs.livekit.io/agents/models/stt/keyterms/), on by default, so speech recognition gets your names, brands, and jargon right, including names it picks up during the conversation, like a caller's.
- [LiveKit Turn Detector](https://docs.livekit.io/agents/logic/turns/turn-detector/), which knows when the user has finished speaking, in 14 languages.
- [Adaptive interruption handling](https://docs.livekit.io/agents/logic/turns/adaptive-interruption-handling/), which tells a real interruption from an "uh-huh" or background noise, so your agent doesn't stop talking when it shouldn't.
- [Background voice cancellation](https://docs.livekit.io/transport/media/noise-cancellation/).
- Session transcripts, traces, and recordings from LiveKit [Agent Observability](https://docs.livekit.io/testing/observability/).
- [Simulations](https://docs.livekit.io/testing/simulations/) that test full conversations with your agent, run in CI on every merge to `main`.
- A `Dockerfile` for [deploying to LiveKit Cloud](https://docs.livekit.io/deploy/agents/).

The starter works with any [custom web or mobile frontend](https://docs.livekit.io/frontends/) or with [telephony](https://docs.livekit.io/telephony/).

## Web frontend

The LiveKit React frontend is vendored in [`frontend/`](frontend/) (from [`livekit-examples/agent-starter-react`](https://github.com/livekit-examples/agent-starter-react)). Its local `.env.local` is configured with the project's LiveKit credentials and `AGENT_NAME=pikachu`, so it explicitly dispatches the Pikachu agent.

Start the agent connected to LiveKit Cloud in one terminal. The frontend dispatches to the `production` deployment, so the local worker must register there too. Plain `lk agent dev` registers a random `dev-` deployment and the frontend will show "Agent did not join the room":

```console
lk agent dev --deployment production
```

Start the frontend in another terminal:

```console
cd frontend
pnpm dev
```

Then open [http://localhost:3000](http://localhost:3000) and start a conversation. The frontend requires Node 24 and pnpm 9.15 (installed locally under `~/.local/bin` on this machine). See [`frontend/README.md`](frontend/README.md) for frontend customization and production token-server guidance.

## Run the agent

The `lk agent console`, `lk agent dev`, and `lk agent debugger` commands run your agent on your own machine. To talk to it in your terminal:

```console
lk agent console
```

To connect it to LiveKit Cloud so a frontend, a phone call, or the [Agent Console](https://docs.livekit.io/testing/agent-console/) can reach it:

```console
lk agent dev --deployment production
```

Use `--deployment production` when another client dispatches to the production deployment (the default target when no deployment is specified), as the bundled frontend does. Omit it to isolate the worker under a random `dev-` deployment that only `lk agent console` or a token created with `--deployment` can reach.

To let a coding agent or a script test it one text turn at a time, use the [agent debugger](https://docs.livekit.io/testing/debugger/). Each turn prints the agent's reply along with the tool calls and handoffs behind it:

```console
lk agent debugger start
lk agent debugger say "Hi, what can you do?"
lk agent debugger stop
```

In production, run the agent directly:

```console
uv run src/agent.py start
```

## Frontends and telephony

Pair the agent with a prebuilt frontend starter, or add telephony:

| Platform | Link | Description |
|----------|----------|-------------|
| **Web** | [`livekit-examples/agent-starter-react`](https://github.com/livekit-examples/agent-starter-react) | Web voice AI assistant with React & Next.js |
| **iOS/macOS** | [`livekit-examples/agent-starter-swift`](https://github.com/livekit-examples/agent-starter-swift) | Native iOS, macOS, and visionOS voice AI assistant |
| **Flutter** | [`livekit-examples/agent-starter-flutter`](https://github.com/livekit-examples/agent-starter-flutter) | Cross-platform voice AI assistant app |
| **React Native** | [`livekit-examples/voice-assistant-react-native`](https://github.com/livekit-examples/voice-assistant-react-native) | Native mobile app with React Native & Expo |
| **Android** | [`livekit-examples/agent-starter-android`](https://github.com/livekit-examples/agent-starter-android) | Native Android app with Kotlin & Jetpack Compose |
| **Web Embed** | [`livekit-examples/agent-starter-embed`](https://github.com/livekit-examples/agent-starter-embed) | Voice AI widget for any website |
| **Telephony** | [Documentation](https://docs.livekit.io/telephony/) | Add inbound or outbound calling to your agent |

For more options, see the [frontend guide](https://docs.livekit.io/frontends/).

## Testing and debugging

The headless browser test suite runs against a local fixture server and needs no credentials:

```console
uv run pytest
```

Simulations run full multi-turn conversations between a simulated user and your agent on LiveKit Cloud, then judge each transcript. The scenarios live in [`scenarios.yaml`](scenarios.yaml). Run them locally with the CLI:

```console
lk agent simulate text --scenarios scenarios.yaml
```

The `Simulations` workflow in [`.github/workflows/simulations.yml`](.github/workflows/simulations.yml) runs the same file on every merge to `main`, and on demand from the Actions tab. It doesn't run on every pull request push because each run uses real inference. See the [simulations guide](https://docs.livekit.io/testing/simulations/) for how to write scenarios and read results.

To check a change turn by turn without a live session, use the [agent debugger](https://docs.livekit.io/testing/debugger/) shown in [Run the agent](#run-the-agent).

To debug a running agent, open it in the [Agent Console](https://docs.livekit.io/testing/agent-console/). It shows events, tool calls, and model timing as you talk to the agent. To stream logs from a deployed agent, run `lk agent logs`.

## Using coding agents

This project works with coding agents like [Claude Code](https://claude.com/product/claude-code), [Cursor](https://www.cursor.com/), and [Codex](https://openai.com/codex/).

**Agent skills.** Install LiveKit's [agent skills](https://docs.livekit.io/reference/developer-tools/agent-skills/), which teach your coding agent to build, debug, test, and deploy LiveKit agents:

```console
lk skills install
```

To get the latest skills, run `lk skills update`.

**`AGENTS.md`.** Teaches your coding agent LiveKit's best practices for workflows, handoffs, and testing, and has it check its changes with the [agent debugger](https://docs.livekit.io/testing/debugger/).

For more, see the [coding agents guide](https://docs.livekit.io/intro/coding-agents/).

## Using this template for your own project

After you create your own project from this template:

- **Commit `uv.lock`.** The template doesn't track it, but your project should, for reproducible builds. If you deploy to LiveKit Cloud, commit `livekit.toml` too.
- **Commit the agent skills** and `skills-lock.json`, if you installed them in the project.
- **Add repository secrets.** Add `LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET` as [repository secrets](https://docs.github.com/en/actions/how-tos/writing-workflows/choosing-what-your-workflow-does/using-secrets-in-github-actions) so the simulations can run in CI.

## Deploying to production

To deploy the agent to LiveKit Cloud, see the [deployment guide](https://docs.livekit.io/deploy/agents/).

### Set up evals when you deploy

[LiveKit Evals](https://docs.livekit.io/testing/evals/) score your agent's real sessions, so you can see how it does with real users. An eval only scores sessions that end after you turn it on, so set up your first evals as part of your first deploy, and you'll have results from the first call.

With the agent skills installed, ask your coding agent to "set up my first evals". It drafts evals from your agent's instructions and tools, and you approve them before they go live. Evals score session transcripts, so keep session recording on in your project. It's on by default for projects created in the dashboard.

Evals written before launch check what you told the agent to do. After a week or so of real sessions, ask your coding agent to review them against what callers actually did.

### After launch

Once your evals have results, your coding agent can explain failures ("why are my evals failing?") and fix them. When you're ready to automate that, the `improving-livekit-agents` skill runs the same work on a schedule and opens a pull request for each fix. Before you schedule it, protect your default branch and don't give the scheduled runs deploy credentials, so a person always approves and deploys each change.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
