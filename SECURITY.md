# Security and recovery

## Trust assumptions

Use this with an installed, trusted Microsoft Store package and a relay you are authorized to use. A relay can read prompts and return model responses and tool proposals. Do not put confidential history on a route without the appropriate permission. The label identifies the chosen destination, not the model actually served remotely. A relay can misrepresent its upstream.

The app-server bridge reads application RPCs in memory. The official route uses native CLI authentication. The relay accepts local requests on a random IPv4 loopback port with a per-launch header and verifies thread ownership. It discards browser cookies and account identifiers, uses a separate upstream bearer key, and does not follow redirects. The relay menu filters native IDs. It is not a network-level model allowlist for internal tools or subagents. This adapter does not enforce an organizational egress policy.

The private profile lives in `%LOCALAPPDATA%\CodexRelaySwitcher`. Endpoint, model IDs, display name and key are stored together with current-user Windows DPAPI protection in `route.dpapi`. Key rotation retains one encrypted backup, `previous.dpapi`. A different endpoint cannot replace an existing profile via setup. Re-run setup with the same endpoint to rotate a key, then restart. A process running as the same Windows user can decrypt these records. The gateway needs the key in memory. DPAPI does not protect against malware in that user session.

Treat the entire data directory as sensitive. It can contain native transcripts, login material, thread identifiers, folder names and operational logs. Selector transport logs omit message bodies and authentication headers. Native diagnostic logs have their own retention policy. Never publish logs without review.

## Optional flags

Start only from a terminal in the source root when explicitly opting in. Plain `start.cmd` enables neither flag. Do not use these options to defeat a managed policy.

- `python -I -B -X utf8 src/launch.py --start --relay-review` permits supported automatic review requests for relay conversations to reach that gateway. Commands and related context can be disclosed. Its response can affect permission decisions. Keep this off unless the provider is trusted to review actions. A review that cannot complete may block the action. Existing Codex security settings remain applicable.
- `python -I -B -X utf8 src/launch.py --start --archive-recovery` permits a temporary native archive and restore of one failed relay chat only when you explicitly select OpenAI after a failure and the native session is stuck in systemError. An interrupted recovery can leave the chat archived. Keep the profile intact. The selector checks its recovery journal on subsequent use before restoring a matching conversation. Stop and inspect the archive if identity checks fail.

A failed stream may have already consumed quota. Check results before manually retrying. The adapter does not guarantee exactly-once delivery by an upstream or the native client.

## Reporting issues

Use private vulnerability reporting where available. Provide a minimal synthetic reproduction, client version and approximate time. Omit access tokens, identifiers, endpoints with credentials, real chat records and user configuration.
