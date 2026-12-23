# Codex Relay Switcher

[简体中文](README.zh-CN.md) · [Project comparison](docs/comparison.zh-CN.md) · [Testing](docs/testing.md) · [Security](SECURITY.md)

**Windows · source preview 0.1.0-alpha.2** — Select OpenAI or one trusted Responses relay for each conversation in the native Codex model menu. The same model ID can appear twice, with a different route label. In-flight changes apply to the next turn.

Independent community software. No affiliation with OpenAI. Bring your own installed desktop client, official sign-in and relay credential. The supplied tests use synthetic data. The Windows desktop smoke test uses a separate profile and a local HTTPS test relay. Live service sign-in, production gateways and physical phones remain unverified.

## What you get

| Situation | Behaviour |
| --- | --- |
| Start a new chat without an explicit route | OpenAI via the original Codex CLI |
| Choose a relay model | Only configured model IDs also listed by native Codex are shown |
| Edit model or effort while work is running | The current turn keeps its settings through tool continuations. The last accepted choice becomes the next default. |
| Switch routes | The selector reloads the same managed conversation ID, preserving native history. Already queued messages prevent a cross-route handoff. |
| A selected upstream fails | No automatic transfer to the other provider. No relay body replay after submission starts. A failed turn invalidates a pending route change until you reselect. |
| Run multiple conversations | Each conversation has its own destination. Routing control calls are serialized. Inference streams can overlap. |

## First run

Use a recent 64-bit Windows installation, the Microsoft Store Codex desktop package with its Windows app execution alias enabled, Windows PowerShell, the .NET Framework 4.x 64-bit C# compiler and Python 3.11+ on PATH as `python.exe`. No pip dependencies. The launcher and some error messages are in Chinese.

1. Extract the source ZIP to a user-writable directory. Run **build.cmd** to compile `src/PickerHost.cs` locally.
2. Run **check.cmd** to verify package discovery, alias and CLI. A missing profile is expected on first use.
3. Run **setup.cmd** from an interactive terminal. Enter an HTTPS API base URL such as `https://relay.example/v1`, a display name, comma-separated native model IDs supported by your gateway and a bearer key at the hidden prompt. The relay must accept POST to `/responses` under that base URL, streaming SSE, native tools and the request encoding used by Codex. Setup does not validate the remote endpoint.
4. Finish other work and fully exit Codex, including the tray. Run **start.cmd**. The launcher refuses to take over an existing desktop. Sign in if prompted. Check for both `OpenAI · …` and `Relay / your-name · …` before using a relay chat. Test with non-sensitive text first.

**Complete the desktop's Windows sandbox setup before sending.** In testing, the native CLI exited twice on the first send to a restored thread after setup was cancelled. The desktop's non-administrator setup option worked in our test profile. If setup was cancelled, finish it and restart the desktop. For messages marked as unconfirmed, check the chat and provider before retrying to avoid duplicate requests.

If a desktop update starts the bundled backend, finish any work, fully exit the app and launch again with **start.cmd**. The app's **Settings → General → Update app when idle** preference can affect restarts. No scheduled task or startup hook is installed.

## Data boundary

The launcher supplies a private `CODEX_HOME` under `%LOCALAPPDATA%\CodexRelaySwitcher\home` and checks the home reported during initialization. The launcher passes the same private desktop directory to Chromium at startup and to Electron during initialization. Desktop-wide settings, account state, cloud features and OS credentials may still be shared. This is not an OS sandbox. Only run one desktop instance. No existing chat database or auth file is imported.

**Selecting a different route may disclose conversation history, files, tool outputs, title generation and input suggestions to that provider.** Review [security and recovery](SECURITY.md) before first use. Relay auto-review forwarding is opt-in and relay realtime voice is disabled. Existing OpenAI chats created inside this private profile may need one native continuation on the first cross-provider send. Temporary chats cannot change routes.

This is a two-route adapter. It does not translate Anthropic, Gemini or Chat Completions protocols. No automatic quota failover. Some native features can require a valid OpenAI account or fail if the gateway lacks compatible models, compaction or tools.

## Remove or roll back

Fully exit the app. Launch the normal installed app to use its normal environment again. No shared override, shortcut or account file needs rewriting. Keep the private data directory and a working copy of this release if you need managed chat history. Removing the profile can permanently lose local conversations and credentials. This preview does not export managed chats to the ordinary provider.

[MIT license](LICENSE)
