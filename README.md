# forgebench plugin for Claude Code

Connects Claude Code to the **hosted forgebench MCP server** and adds what the
server cannot ship by itself:

| Part | Path | What it does |
|---|---|---|
| MCP server entry | `.mcp.json` | An HTTP server named `forgebench` at the fixed URL `https://api.forgebench.ai/mcp` (hard-coded, not configurable). Sign-in is OAuth in the browser; no API key is configured anywhere. |
| Onboarding skill | `skills/forgebench-onboarding/SKILL.md` | The scan, review, plan and apply flow, budgets and limits, and browser-only agent keys. Loaded when you ask Claude to onboard a repo, change a budget or get an agent key. |
| Integration skill | `skills/forgebench-integrate/SKILL.md` | Integrating forgebench into a developer's own app: the gateway base URL, env vars, request parameters, metadata, sessions, streaming, error handling, agent keys and tool gating, using the `forgebench_integrate recipe` tool and checking the result with `forgebench_integrate verify`. |
| Local scanner | `scripts/forgebench_scan.py` | Finds agents and MCP servers in a repository and uploads a minimal `forgebench.scan/v1` payload straight to forgebench with a single-use ticket. Prints only counts and a sha256. Needs Python 3.10+. |
| Telemetry command | `skills/telemetry/SKILL.md` (`/forgebench:telemetry on|off|status|finish <address>`, deterministic), `scripts/forgebench_otel.py` | Opt-in OpenTelemetry export of Claude Code usage and, optionally, per-turn traces to forgebench's Observability. Traces come from Claude Code's own trace export (prompt, model calls, tool calls and output; FB-911), or, with the separate opt-in Full-transcript traces setting (`transcript_traces`, default off), from the trace hook below instead: then Claude Code's own trace export is switched off, so a turn is never sent twice. `on` first looks for a key the forgebench CLI already holds for this exact host (`FORGEBENCH_API_KEY`, which in a command Claude runs counts only from your user or managed settings, else its `credentials.json` entry for the URL), checks it with the server and, when it can report your own sessions, copies it into the plugin's data folder (0600) with no browser; the session-start status line then ends `· key from forgebench CLI`. A key for another host, a rejected or unreachable one, or no key at all falls back to the browser sign-in (its own device label, so the CLI's key is never rotated), which prints the link. The copy is not refreshed when the CLI's key changes later: turn Telemetry off and on to copy it again. Off and `disable` remove only the plugin's copy and never edit, revoke or rotate the CLI's credentials. Either way the plugin then sets the server capture policy for this device and merges the env keys into Claude Code's user settings, keeping everything else. The Telemetry setting in `/config` mirrors it: on with nothing set up shows the sign-in at session start, off removes it. The sign-in card links the https sign-in page on the forgebench host (the local `127.0.0.1` listener is only the sign-in's redirect target and is not shown). Once set up, each session start shows one status line from local files only (no network call, no key or header), e.g. `forgebench · telemetry on → api.forgebench.ai · traces on · <workspace>`, or a one-line warning when traces are off, another exporter or managed settings own telemetry, or the reporting key is missing. Held uploads and an unreadable CA bundle each add a line. The reporting key is not written to `settings.json`: it stays in the plugin's data folder and reaches Claude Code through an `otelHeadersHelper` (`scripts/forgebench_otel_headers.py`, copied to `~/.forgebench-session-reviewer/`). When the plugin is uninstalled (Claude Code deletes its data folder), disabled in user settings, or its Telemetry setting is off, the helper sends no headers, so Claude Code exports nothing, and it removes forgebench's exporter from the settings; that session shows one `otelHeadersHelper failed` line, and later sessions start without it. A disable at project scope is not seen by the helper. With the setting off, the session-start hook removes the exporter the plugin set up with its helper, and also the static-header exporter plugin 0.3.1 wrote (an upgrade leaves that behind while the setting shows off); a static header carrying the CLI's own key (its `credentials.json` or `FORGEBENCH_API_KEY`), the one `forgebench setup --capture otel` writes, is left to the CLI, except that traces and prompt content an older plugin added to it are taken off (the CLI only writes usage). Turning telemetry off while a sign-in is still waiting stops that sign-in (best effort: only the process the plugin started), and a sign-in that completes anyway re-reads the settings and writes nothing once the setting is off. `traces off` stops traces (either way) while usage continues. Switching Full-transcript traces on takes effect at the next session start (off stops the trace hook at its next firing), which rewrites only the plugin's own trace keys of the exporter it recorded (`OTEL_TRACES_EXPORTER`, `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA`, `OTEL_LOG_TOOL_CONTENT` and the prompt and tool-detail flags): on, Claude Code's own trace export off and the hook sends; off, exactly the keys and values the FB-911 setup writes. The server keeps the setting as the capture policy's `transcript` flag (the person's consent for hook turns; it refuses hook spans without it), so with telemetry already on a switch also updates that flag, in a background job that never delays the session start (one at a time; it reads the setting again after each answer): on, the exporter goes to hook mode only once the server confirmed the flag, and until then Claude Code's own trace export carries on; off, the exporter leaves hook mode at once and the server is told after. What the server last confirmed is kept in `~/.forgebench-session-reviewer/otel-transcript.json` (for this control plane, device and reporting key; the key itself is not stored), so a session start whose setting matches it makes no network call, and with the setting never switched on no call is made at all. The flag can be cleared outside the plugin (a `forgebench setup --capture` without it, the console, a workspace rule), so a confirmed "on" is read from the server again after a day, and when the server refuses a whole batch of the hook's turns for want of that consent, or refuses the daily re-read, the recorded "on" no longer counts (it is kept as stale, so switching the setting off later still tells the server) and the exporter goes back to Claude Code's own trace export until the next session start asks again; a 408, 425 or 429 on the re-read counts like no answer and changes nothing. That background ask never changes this device's capture mode: it sets the flag again only while the server's mode is still `otel` or `both`, and when the mode was changed outside the plugin (`off`, `local`, or no rule) it leaves the server as it is, keeps Claude Code's own trace export and warns (`...: this device's capture mode on the server was changed outside the plugin (now off); run /forgebench:telemetry off, then on, to use them here`), asking again (a read, no change) at each session start; `traces on` and `enable` (`/forgebench:telemetry off`, then `on`), run by you, may change the mode. An older server (it answers 422 to the flag, or has no capture policy), a workspace policy that keeps it off, or an unreachable server leaves Claude Code's own trace export on (or puts it back) and adds a one-line warning at the next session start and in `status` (`Full-transcript traces are not on: this server doesn't support transcript traces yet`, or `...: your workspace's capture policy overrides this choice`). An older server or a workspace policy is asked again after a day, or at the next session start once the setting, the address or the key changes; anything else (no answer, a server error, a 408, 425 or 429) at the next session start. `traces on` and `traces off` do the same in the foreground, one at a time with the background job: `traces on` with the setting on is refused, and changes nothing, when the server does not confirm the flag; `enable` with the setting on is refused the same way by a server without capture policy. An exporter the forgebench CLI wrote is never rewritten. `plan` lists the full-transcript fields and issues a different confirmation code when the setting is on; `status` and the session-start line say `traces on (full transcript)`. `disable` removes only forgebench's keys, and tells the server this device sends no more OTel: `both` becomes `local` and `otel` becomes `off`, while a device already on `local` (session sync only) or `off` is left as it is. The session start never rewrites trace keys while managed settings configure telemetry. `disable` refuses when another exporter or managed settings already configure telemetry, and `status` reports the local configuration and the server's receipt separately. Writes the same keys, device id and ownership record as `forgebench setup --capture otel`, so either tool can change the other's setup. Python 3.10+, stdlib only; no forgebench CLI needed. |
| Trace hook | `scripts/forgebench_traces.py` (Stop and SessionEnd in `hooks/hooks.json`), `scripts/forgebench_langfuse_otlp.py`, `scripts/_vendor/langfuse_claude_code/` | Only with the Full-transcript traces setting on (a separate opt-in on top of Telemetry and traces; default off). Sends each Claude Code turn as one trace that looks in forgebench exactly as the official Langfuse Claude Code plugin shows it, because that plugin's transcript parser is vendored (MIT, pinned commit, see `UPSTREAM.md`) and only its Langfuse SDK layer is replaced by a stdlib span writer. Per turn: a `Conversational Turn` span with your prompt and the last reply; one `LLM Call` per model request with its model, the full input history up to it, the reply, thinking blocks and token usage (input, output, cache reads and writes); one `Tool: <name>` span per tool call with its input and output (each text cut at 20,000 characters); subagents, async agents, workflows and skills as nested spans and tags; errors and interruptions as levels; times from the transcript. Also sent: the Claude Code session id and this device's id. Never sent: images (a text marker such as `[image image/png ~12KB]` instead), a user id (the server takes it from the reporting key), Langfuse keys, and the working directory, project name, git branch, transcript paths and host metadata the upstream plugin adds. Size: at most 500 spans and 4 MiB (uncompressed) per request; a model call's input history over 64,000 characters loses its oldest messages (a leading system message and the newest message stay), the same rule the server applies; if what is left is still too long (one huge message), its longest strings are cut at a character boundary and end with `[... truncated N characters]`; the JSON stays valid either way. A span still too big for a request is left out and logged. Where: OTLP/JSON `POST <telemetry address>/v1/telemetry/otlp/v1/traces`, the same address Claude Code's own telemetry exporter uses (`forgebench_url`, or a workspace's own deployment: see "A workspace with its own deployment" below), with the plugin's reporting key and `x-forgebench-source: claude-code-hook`, verified with the OS trust store and `FORGEBENCH_CA_BUNDLE` like the plugin's other HTTPS calls. While that address is held (unknown, unconfirmed, not the exporter's, against the administrator's pin, or a settings file or the CLI profile can't be read) the hook sends nothing and keeps what it stored, which is sent once the hold ends. An option saved off still deletes it as below, except while whose exporter it is can't be told (a static exporter at the telemetry path while the CLI profile can't be read): then nothing is deleted, and the off is recorded for this edition only, so turns typed meanwhile are never sent. A repository's `.claude` settings can switch Full-transcript traces off, never on (`CLAUDE_PLUGIN_OPTION_TRANSCRIPT_TRACES` is dropped like the `sync` and `telemetry` variables); secrets are removed before storage and the workspace's PII policy applies. Consent: checked again at every firing. A value saved in `/config` (Claude Code keeps plugin options in the user settings file under `pluginConfigs["forgebench@<marketplace>"].options`; the trace hook reads its own copy's entry, `forgebench@<the marketplace it was installed from>`, taken from its install folder (`~/.claude/plugins/cache/<marketplace>/forgebench/<version>/`), so a copy installed from a marketplace with another name, or a second prod install, reads its own entry; outside such a folder (`--plugin-dir`, a version folder that is a symlink to a checkout, or an organisation-synced copy in `plugins/synced/`) it is `marketplace` in `.claude-plugin/defaults.json` (`forgebench` for prod, `forgebench-dev` for dev); when that entry does not save the option, a value saved off in any other `forgebench@*` entry that is not another known edition's (`forgebench`, `forgebench-dev`, `forgebench-staging`) counts as off; hooks also get them as `CLAUDE_PLUGIN_OPTION_*` with the value from when the session started) is re-read each time, so switching Telemetry or Full-transcript traces off stops the hook at the next turn, mid-session. Switching Full-transcript traces on for the first time starts sending from the next session (that session still exports traces itself); switched off and on again in a session that already ran in hook mode, it resumes at the next turn, and turns that started while it was off are still never sent. A value off only in a running session's environment (it started before the option was saved on) silences that session alone and deletes nothing; its Stops move that session's own watermark, so turns Claude Code exported itself are not sent again when the session is resumed with the hook on. A settings file that cannot be read right now (empty, mid-write, not JSON) skips the firing and changes nothing. With the prod and dev editions installed side by side, only the edition whose URL the exporter uses acts; this is decided first, so the other edition's options (saved off, or off in its environment) never delete or move anything. An edition's own option saved off while the exporter is the other's is recorded under that edition's name in `consent.json`, and applies once the exporter is its own: turns typed while it was off are never sent. The acting edition reads only its own entry: the other edition's saved values (a dev edition installed with its defaults saves traces off) never close, purge or move anything of the acting edition's. Silent while organisation-managed settings configure telemetry, while Claude Code exports traces itself (in the settings, or in a session started before the switch), and in a session whose environment does not log prompts to the same endpoint, so a turn is never sent twice. Only turns that started after consent are sent: switching traces to the hook (enable, `traces on`, session start), every firing that finds it off and a change of reporting key move a watermark (`consent.json`: timestamps, a closed flag and a key fingerprint), and older turns (a running or resumed session's backlog, turns from while it was off, turns Claude Code already exported) are skipped for good. A prompt typed while the hook is off for this configuration (an option saved off, managed settings, the exporter not in hook mode) is recorded at once (UserPromptSubmit; every hook that runs in the foreground tries the consent lock for at most half a second, and when it is busy writes the moment as the name of its own empty file in `consent-marks/`, merged by the next holder from the names alone (a hook removes at most 200 per firing; the rest are merged again with the same result), so the moment is never lost and the hook never waits; an entry there that only looks like such a file is set aside and ignored, and leftovers are deleted after 5 minutes; a moment found off before the gate was already found on again closes nothing a second time), so that turn is not sent even if the option is saved on before its Stop or the turn is interrupted. When it is on again, consent dates from the later of the last moment it was found off and the save that turned it on (the settings file's mtime, if later than that moment; otherwise the moment it is first seen on, so a file restored with an old time never releases earlier turns). That time is recorded at the next prompt or firing, whichever comes first, so later unrelated settings writes (`/model`, a permission rule) do not move it. With no record yet, the watermark is when the settings file was last saved. A watermark that is not a number counts as now; a watermark or closed moment ahead of the clock (it was set while the clock ran ahead) counts as now, judged by the clock read while the record is locked (a later value stored while a firing waited for the lock stays). One exception: when the clock steps back, a watermark set while it ran ahead is lowered to the corrected time, so a turn stamped between that time and the old watermark (one from before consent in a transcript not read since) can be sent; nothing else ever lowers it. Those older turns are also left out of later turns' model-call input history; `history_trimmed` metadata (on the turn's own model calls; a subagent's calls carry its own transcript's history) counts every message left out, for consent and for size. A subagent's or workflow agent's own transcript follows the same rule: its turns that started before consent (rows copied from an earlier conversation keep their original times) are left out of its spans and of its later turns' history, and a compaction summary in it is handled as below. A compaction summary (flagged `isCompactSummary` or `isVisibleInTranscriptOnly`, or starting with Claude Code's fixed summary opening, auto or `/compact`; or the row right after a `compact_boundary` that links to it with `parentUuid`) counts as starting when the earliest message before it in the file did. It counts as unknown, which is treated as before consent, when no message comes before it in the file (a resume or fork that starts at the compaction), when its boundary names a `logicalParentUuid` that is not in the file (a boundary without one is not checked for it), or when a timestamp is missing. A summary of content from before consent, from while it was off, or unknown is never sent, as a turn or in later history: when the summary itself was written after consent (auto-compaction in the middle of a turn, or `/compact` and the reply), that turn is sent with `[compaction summary not sent: it covers conversation from before consent]` as its prompt and the rest of the turn (the reply after the summary) as written; otherwise the whole turn is skipped. A `compact_boundary` followed by anything else marks nothing, so the next ordinary prompt is sent as usual. The promise covers the records the hook builds from the transcript: a model reply written after consent can still quote or paraphrase earlier content, and is sent as written. A turn without a start time is never sent. Off removes the data: the first firing (or `traces off` / `disable`) after it is saved off (or managed settings take over) deletes stored batches, the transcript parser's state, pending Windows payloads and deferred session ends. Each Claude configuration (`CLAUDE_CONFIG_DIR`, symlinks resolved, case folded on Windows) has its own folder, `claude-traces/<profile>/` (its `profile.json` names the settings file), so one configuration's opt-out never touches another's. On macOS, whose disks are usually case-insensitive, two spellings of one folder (`~/.Claude` and `~/.claude`) are two profiles with their own folders: an opt-out saved in that one settings file is seen by both, and each deletes its own stored data at its own next firing. When the settings file named in a folder's `profile.json` no longer exists (a deleted configuration, or a volume that is not mounted right now) and the folder was unused for 30 days, its batches, parser state and locks are deleted; its `consent.json` (watermark and closed flag) and `profile.json` stay, so a configuration that comes back keeps its consent record. A folder without a `profile.json` is never swept. The hook returns at once (double fork; a detached process on Windows) and continues each transcript where the last firing stopped; the parser's position is saved only after the batch is stashed, so a crash re-sends rather than loses. Delivery: batches wait in `~/.forgebench-session-reviewer/claude-traces/<profile>/outbox/<endpoint fingerprint>/<endpoint and key fingerprint>/` (bounded: 7 days, 500 batches, 64 MiB); batches stashed for this endpoint under another key are deleted, never sent with a different key; another endpoint's are kept (only aged out) and never sent here. Redirects are never followed; a batch counts as acknowledged only on a 2xx with an OTLP JSON response (`{}` or a valid `partialSuccess`). Network errors keep everything for a later firing. 5xx, 429, a redirect, 404, 405, 408 and 425 (a server without the route yet) back that batch off (`Retry-After` honoured; 429/503 pause the whole outbox) while later batches still go. Such an answer counts against that batch only when another batch was sent in the same firing; after 8 it is dropped and logged. When nothing gets through (an outage, a captive portal, a route not deployed yet), the firing stops after two tries and the batches stay, up to 7 days. 401 keeps the batches. Other 4xx drop the batch (logged once). Span ids are deterministic (no local path in them), so a resend never conflicts. A SessionEnd that finds the session busy is replayed by a later firing, so async agents still ship. A replay interrupted by a storage error keeps its marker for retry up to the same seven-day limit. Files are private (directories 0700, files 0600); lock files unused for 30 days are removed. If its state folder is not writable the firing is skipped (the vendored parser's fallback to `~/.claude/state`, the Langfuse plugin's folder, is never used). Its log is `claude-traces/<profile>/forgebench_traces.log`: counts, outcomes and HTTP status only (no keys, span names, paths, session ids or content); the vendored parser's own log is not written. Windows: the hook command is the same form as the plugin's other hooks (the script path run directly, so `.py` must be associated with Python); the detached worker, its file lock and the shared-state lock are tested with mocks only, not on a Windows machine. |
| Sync hooks | `hooks/hooks.json`, `scripts/forgebench_sync_launcher.py` | Three exec-form hooks (SessionStart, SessionEnd, and PostToolUse for the `Skill` matcher) run the launcher, which starts `forgebench sync --quiet --url <url>` fully detached (double fork) and returns at once, inside the fixed 1.5 s SessionEnd budget. With the `sync` option off it exits before reading anything. POSIX only (#1060); without `fork`/`setsid` the launcher exits without syncing, and the Windows detach is #1146. Needs the `forgebench` CLI (see the `forgebench_cli_path` option). |
| Options | `userConfig` in `.claude-plugin/plugin.json`, defaults in `.claude-plugin/defaults.json` | The install dialog asks three things: `sync` (Boolean, default on), `telemetry`, shown as "Export Claude Code sessions to Forgebench" (Boolean, default off: export is opt-in, and a shell `claude plugin install` without `--config telemetry=true` leaves it off), and `transcript_traces`, shown as "Full-transcript traces" (Boolean, default off: with Telemetry and traces on, sends each turn's full transcript through the trace hook instead of Claude Code's own traces). `forgebench_url` (default `https://api.forgebench.ai`), `forgebench_cli_path` (default `forgebench`) and `mcp_url` (unused) are no longer asked at install (`marketplace` in `defaults.json` is the edition's own marketplace name, written by release staging); the hooks and the telemetry command read `pluginConfigs["forgebench@…"].options` for their installation. Managed settings override saved user options. Accepted exported hook options can take precedence over saved URL options. Administrator address pins still apply, and a saved Full-transcript traces opt-out wins over an older hook value. If the installation cannot be identified unambiguously, uploads are held. Telemetry is switched with that setting (install dialog or `/config`) or with `/forgebench:telemetry on` / `off`; both stay in step. None is sensitive. |
| Manifests | `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json` | The plugin, and a one-plugin marketplace so this directory can be added as a marketplace. |

If a pre-upgrade telemetry helper has no installation identity and the same Claude
profile has multiple ForgeBench installations, the plugin upgrades the helper and
holds it. To recover, remove that helper's `otelHeadersHelper` setting and the
ForgeBench telemetry variables it configured under `env` in that profile's
`settings.json`. Keep unrelated settings and plugin options, restart Claude Code,
and enable Telemetry in the intended installation to record a fresh sign-in.
For a legacy static exporter, a profile with multiple installations needs distinct,
explicit control URLs before a hook can identify the owner and act on that exporter.

The server-side design, threat model and an end-to-end test runbook are in
[`docs/HOSTED-MCP.md`](../../docs/HOSTED-MCP.md).

## Install for local testing

You need a running control plane (the local stack serves it at
`http://localhost:8000`) and Claude Code. The plugin connects to production
(`https://api.forgebench.ai`) by default. Session sync can be pointed at the local stack
with `forgebench_url`; the bundled MCP server is fixed to `https://api.forgebench.ai/mcp`
and cannot be redirected. From the repository root:

```bash
claude plugin marketplace add ./packages/forgebench-plugin
claude plugin install forgebench@forgebench
```

Then point sync at the local stack in `~/.claude/settings.json` (see "Point the plugin at
another deployment"). Installing from `/plugin` asks only whether to sync sessions.

The same works inside a session with `/plugin marketplace add ./packages/forgebench-plugin`
and `/plugin install forgebench@forgebench`. A marketplace added from a local
directory loads the plugin in place, so edits to the skill take effect after
`/reload-plugins`.

Then sign in once:

1. Start `claude` and run `/mcp`.
2. Select the forgebench server (listed as coming from the plugin) and choose
   **Authenticate**.
3. In the browser: sign in (locally `demo@acme.test` / `ForgeDemo!2026`), pick a
   workspace if you belong to more than one, and approve access on the consent
   page. The browser hands control back to Claude Code; the token lives in your
   OS keychain.

Try it: *"onboard this repo to forgebench"*, *"set Researcher's monthly budget
to 40 dollars"*, *"give me a key for Researcher"*. The server's prompts
`onboard_repo`, `set_up_budgets` and `org_rollout_status` also appear in the
`/` menu, marked (MCP).

### Server only (no skill, no scanner)

```bash
claude mcp add --transport http forgebench https://api.forgebench.ai/mcp
```

Every tool works, but there is no onboarding skill and no local scanner (the
model can only fall back to `forgebench_onboarding` with action `submit_inline`). If you add both,
Claude Code treats the plugin's server and yours as one server as long as they
point at the same URL.

### Point the plugin at another deployment

The sync hooks read the `forgebench_url` option (no trailing slash). The MCP
server URL is **hard-coded** to `https://api.forgebench.ai/mcp` in `.mcp.json`:
the Claude desktop app does not apply `userConfig` defaults, so a
`${user_config.*}` reference there resolved to an empty URL and the connector
never connected. The `mcp_url` option is therefore ignored (it is kept only so
existing managed settings that set it stay valid). The dev edition gets its own
`/mcp` URL written into the staged `.mcp.json` at release time.

The URL is not an install question (since 0.3.2). To sync to a custom or on-premises
deployment, save it in your Claude Code settings (`~/.claude/settings.json`, or managed
settings, which win); the hooks and the telemetry command read it from there:

```json
{"pluginConfigs": {"forgebench@forgebench": {"options": {"forgebench_url": "https://forgebench.example.com"}}}}
```

This redirects sync only. A self-hosted deployment that needs the MCP server
must register it directly (for example `claude mcp add --transport http
forgebench https://forgebench.example.com/mcp`) or use its own plugin build with
that URL in `.mcp.json`. Then choose **forgebench → Authenticate** in `/mcp`.
Claude Code discovers OAuth from the deployment; it needs no API key, client
secret, or separate client registration. The deployment administrator must
configure the externally reachable HTTPS API origin (`NEXT_PUBLIC_API_URL`, or
Helm `config.publicApiUrl`), the identity provider, and a stable `STUDIO_KEK`
shared across replicas. Both `/.well-known/oauth-protected-resource/mcp` and
`/.well-known/oauth-authorization-server` should return metadata at that origin.

Organizations can deliver this plugin through managed settings from
`forgebench_rollout_kit` (see [`docs/HOSTED-MCP.md`](../../docs/HOSTED-MCP.md)).
The kit sets `pluginConfigs["forgebench@forgebench"].options.forgebench_url` to the
deployment's own URL; Claude Code reads plugin options from user settings,
`--settings` and managed settings, and managed settings win over a developer's own
value. **The plugin's MCP server no longer follows these settings:** `.mcp.json` is
fixed to the edition's own URL, so `options.mcp_url` does not collapse the plugin's
server into a managed one. An organization on a non-prod or self-hosted deployment
that installs the prod edition therefore gets MCP pointed at production
(`https://api.forgebench.ai/mcp`) while sync follows `forgebench_url` (or
`FORGEBENCH_MCP_URL`) to their own deployment. Such organizations must deliver their
MCP server directly through managed settings and should not rely on this plugin's.
Without a managed value, sync defaults to the edition's URL (production for the prod
edition).

The launcher reads `sync` from the `CLAUDE_PLUGIN_OPTION_SYNC` environment variable
Claude Code exports (the hooks pass only `sync --quiet`). `forgebench_url`,
`forgebench_cli_path` and `data_plane_url` are not install-dialog options: they are read
from `pluginConfigs` in the user and managed settings files. Claude Code also exports the
user's own saved options as `CLAUDE_PLUGIN_OPTION_*`, and `CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL`
and `CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH` are read, as before, whoever set them (a wrapper
or CI too). Each value loses surrounding
whitespace and one layer of quotes. If none is set (the desktop app does not apply
defaults), the staged manifest's default is used; if the manifest is missing or
corrupt, sync is skipped silently (a broken dev edition never syncs to production).

### What a repository's settings cannot change

Claude Code puts the `env` of a project's `.claude/settings.json` and
`settings.local.json` in the environment of hooks, the headers helper and commands. The
plugin drops these variables, before it reads them, whenever such a file names them,
whatever value it gives: `FORGEBENCH_URL`, `FORGEBENCH_MCP_URL`, `FORGEBENCH_API_KEY`,
`FORGEBENCH_STATE_DIR`, `FORGEBENCH_CA_BUNDLE`, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
`FORGEBENCH_PLUGIN_DATA`, `CLAUDE_PLUGIN_DATA`, `BROWSER`,
`CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL`, `CLAUDE_PLUGIN_OPTION_FORGEBENCH_CLI_PATH`, and a `sync` or
`telemetry` variable that would switch something on. A project file that can't be parsed names them
all. One your user or managed settings set to the same value still counts, and so does one
from your shell or CI that no project file names. A dropped variable takes your user or managed
settings' value when they set one. Without one, nothing is sent if it was `FORGEBENCH_STATE_DIR`,
or if it was `FORGEBENCH_MCP_URL` or `CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL` and only the production
default is left and no pinned control plane says otherwise: the plugin never falls back to production
for that reason. A saved `forgebench_url` option stands in for a dropped
`CLAUDE_PLUGIN_OPTION_FORGEBENCH_URL`, not for a dropped `FORGEBENCH_MCP_URL`; a dropped
`FORGEBENCH_MCP_URL` that named production itself holds nothing, unless `forgebench login` here
last signed in to another ForgeBench (or, with no saved default, another server's sign-in or an
exported `FORGEBENCH_API_KEY` with no sign-in is all there is): then the project may be redirecting
what a shell variable sent elsewhere, so nothing is sent and the session start says so;
`forgebench login` to the server you use settles it. While sync or telemetry is on, a dropped
variable that holds nothing (an address, `FORGEBENCH_API_KEY`, `FORGEBENCH_CA_BUNDLE`,
`SSL_CERT_FILE`, `SSL_CERT_DIR` or `BROWSER`) is named in a session start line, without its value. `FORGEBENCH_DATA_PLANE_URL` counts only when the
administrator's pin, the saved `data_plane_url` option or the address `forgebench login`
confirmed names the same one; otherwise nothing is sent and the session start says why.

The plugin's own requests to `localhost`, `127.0.0.1` or `::1` go through no proxy, whatever `HTTP_PROXY` names.

**Commands Claude runs** (`CLAUDECODE` set, no terminal; `/forgebench:telemetry` and the scanner)
also ignore `FORGEBENCH_URL`, `FORGEBENCH_MCP_URL`, `FORGEBENCH_STATE_DIR`, `FORGEBENCH_CA_BUNDLE`,
`SSL_CERT_FILE` and `SSL_CERT_DIR` when they are only in the environment, wherever they run from: a
repository's values stay in Claude's shell after `cd`. They count from your user or managed
settings; an address also from `--url`, your saved plugin option or your last `forgebench login`.
`CLAUDE_PLUGIN_DATA` and `FORGEBENCH_PLUGIN_DATA` count there only inside Claude Code's own
`plugins/data` folder; a command's `--data` wins over both.
`FORGEBENCH_API_KEY` is ignored there too: `/forgebench:telemetry on` with no saved sign-in opens the
browser sign-in, as for a user with no key. **To set telemetry up without a browser, put the key in the
`env` of `~/.claude/settings.json`** (or managed settings), or run `forgebench login`. A hook's
form follows the same rules once a sign-in has saved an address, and ignores a key only over one that
`forgebench login` saved. The session start names what a hook did
not use, without its value, and nothing is uploaded or set up at the server you last signed in to in place of
an exported `FORGEBENCH_MCP_URL` that was dropped. **If you use a private CA and only
export `FORGEBENCH_CA_BUNDLE`, add it to the `env` of `~/.claude/settings.json`.**

The launcher validates the URL: a trailing slash is removed, and it must be
`https://` with no user info or whitespace. Plain `http://` is accepted only for
`localhost`, `127.0.0.1` and `::1`; any other URL uploads nothing. If the option is
still the production default and the managed settings set `env.FORGEBENCH_MCP_URL`
(the rollout kit does), the launcher uploads to that deployment instead (validated
the same way), a fallback in case Claude Code does not honour the managed
`pluginConfigs` entry. `forgebench_cli_path` must be a bare command name (looked up
on `PATH` and `~/.local/bin`) or an absolute path; a relative path with a separator
is refused.

### A workspace with its own deployment (two addresses)

A workspace can keep its data on its own ForgeBench deployment (a data plane). Then:

| What | Where |
|---|---|
| MCP server, browser sign-in, workspace capture policy, telemetry status | control plane (`forgebench_url`, `.mcp.json`) |
| Session sync and telemetry (OTLP) | your deployment |

The plugin learns the deployment's address from, in order: the administrator's pin (`env.FORGEBENCH_DATA_PLANE_URL`
in Claude Code's managed settings, which the others must match), the `data_plane_url` option (in `pluginConfigs`,
like `forgebench_url`), and last the address `forgebench login` confirmed on this machine. It never takes one from
the server by itself, nor from `FORGEBENCH_DATA_PLANE_URL` alone. While the address is unknown, unconfirmed or
different from what ForgeBench lists for the workspace, nothing is sent: `/forgebench:telemetry status` says why, and
the headers helper withholds the reporting key. A managed or user settings file that cannot be parsed, or a CLI
`config.json` that cannot be read, counts as unknown. Whenever uploads are held, the session start line and
`/forgebench:telemetry status` say why, without repeating a user name, password or query from an address.

**The administrator's pin** is `env.FORGEBENCH_DATA_PLANE_URL`, with `env.FORGEBENCH_URL` beside it for the control
plane: then only that control plane is accepted, and it replaces the production default. Both must be in a managed
settings **file** (`managed-settings.json` or a file in `managed-settings.d/`). The plugin and the CLI do not read an
MDM profile, the Windows registry or settings managed in the claude.ai console.

**A private CA.** Name a PEM bundle in `FORGEBENCH_CA_BUNDLE`. Its certificates are added to the system's trust
store (and `SSL_CERT_FILE`, `SSL_CERT_DIR`); verification is never switched off. A bundle that can't be read adds
nothing, and the session start says so.

Session sync runs the `forgebench` CLI. A CLI that knows about deployments (`forgebench sync --help` lists
`--data-plane-url`) is given the control URL and applies the same rules itself. An older CLI sends everything to the
URL it is given, so it gets the deployment's address and never the control plane's. It keeps one key per URL and
normally has none for the deployment, so it then uploads nothing, without saying so: update the CLI. It is not
started at all while the address is unknown or `FORGEBENCH_API_KEY` is exported; the session start says which.
The session start does not run the CLI: what it says about the CLI is what the last sync hook recorded, so it can
follow one session later.

An exporter `forgebench setup --capture otel` wrote keeps its key in `settings.json`, so the plugin cannot withhold
it: `/forgebench:telemetry status` and the session start line say that it still sends, and name the command that
moves it. An exporter that no setup recorded is left as it is. When the plugin's own exporter has to move, the
session start does it in the background and the next prompt says how it went.

A machine with neither a CLI profile, a pin nor the option cannot know that its workspace moved to a deployment
after telemetry was set up; ForgeBench refuses that telemetry on the control plane.

Without a deployment nothing changes.

### Turn sync off

The `sync` option (default on) controls session sync. It is ON for `true`, `1`,
`yes`, `y`, `on`, `t` or `enabled` (case-insensitive, whitespace and one layer of
quotes ignored). Empty or unsubstituted means "not set" and takes the manifest
default (on). Anything else, whether an explicit `false`, `0`, `no`, `n`, `off`, `f`,
`disabled` or an unrecognised value, is off: sync uploads coding sessions, so
ambiguity stays off. Off, the hooks still fire but the launcher exits before it
reads the transcript, starts the CLI or uploads. The MCP server is unaffected; to
stop using it, disable the plugin or the `forgebench` connector.

```bash
echo '{"sync": "false"}' | claude plugin configure forgebench@forgebench --values-stdin
```

Check the saved `pluginConfigs` in `~/.claude/settings.json`, not just the exit code.

## Tool names and permissions

Plugin-provided tools are named `mcp__plugin_forgebench_forgebench__<tool>`
(for example `mcp__plugin_forgebench_forgebench__forgebench_whoami`); a server
added with `claude mcp add` uses `mcp__forgebench__<tool>`. Use those names in
permission rules. `forgebench_apply_plan` always asks for confirmation, even
with permissive settings: the server marks it as requiring user interaction.

## What the plugin never does

- It never asks for, stores or prints an API key. Agent keys are revealed once
  on a forgebench page in your browser.
- The scanner uploads only with the single-use ticket `forgebench_onboarding`
  (action `begin_scan`) returns (write-only, one scan, 30 minutes). It sends no environment or header
  values, no library inventory and no OS details.
- The scanner does not start or contact any MCP server unless you name that
  server for its dial option.
- Nothing is approved from chat: console confirmations and approval requests
  are decided by people in the forgebench console.

## Check, update, remove

```bash
claude plugin validate ./packages/forgebench-plugin       # manifest and skill checks
claude plugin uninstall forgebench@forgebench
claude plugin marketplace remove forgebench
```

## Release lifecycle

- `develop` is the trunk. Every change, including hotfixes, lands by PR with a
  merge commit. Squash and rebase merges break the ancestry forgebench checks.
- `main` is the production install channel for
  `claude plugin marketplace add seedlinglabs/forgebench-plugin`. After the admin
  cutover, only forgebench release automation fast-forwards it to the plugin
  commit pinned on forgebench `main`. Until that automation is live on forgebench
  `main`, the manual release path remains available.
- `staging` is retired as a promotion input. The branch stays in place.
- If `develop` has unreleasable work, cut `release/*` from the commit currently on
  `main`. Land the hotfix there by PR with a merge commit, ship it through a
  forgebench `main` pin bump, then merge the hotfix branch back into `develop`.
- Increase `.claude-plugin/plugin.json` `version` when shipped plugin files change.
  Users receive an update only when the version increases. forgebench enforces
  the bump when shipping.
- Rollbacks roll forward: revert on `develop` or `release/*`, then ship a pin bump.
  `main` never moves backwards.

forgebench is the single edition publisher: dev goes to
`seedlinglabs/forgebench-cli@plugin-dev`, stable to `seedlinglabs/forgebench-cli@main`.
This repository runs CI only, validating the source marketplace and the staged
stable and dev editions. Staging edition support in `scripts/stage_release.py`
remains available to forgebench.
