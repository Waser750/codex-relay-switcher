# Reproducing the checks

Run from a Windows terminal at the source root. Tests use only Python's standard library. Never use Python optimization mode. Keep the Microsoft Store installation under the control of its normal updater.

## Build and unit checks

```powershell
python -I -B -X utf8 tools/build.py
python -I -B -X utf8 tests/test_profile.py -v
python -I -B -X utf8 tools/package.py
```

The Windows CI workflow covers these checks without a login or an installed Codex client. It does not run the integration suite. Building creates an ignored executable in src. Packaging uses an explicit list, verifies UTF-8 and Python syntax, and checks the ZIP contents. It cannot certify absence of all private data. Review diffs before publishing.

## Local integration suite

Use the installed native executable. No need to start or close the desktop for these tests. Set LAB_CLI explicitly so the fixture never resolves another wrapper.

```powershell
$package = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
$env:LAB_CLI = Join-Path $package.InstallLocation 'app/resources/codex.exe'
python -I -B -X utf8 tests/test_menu.py
python -I -B -X utf8 tests/test_next.py
python -I -B -X utf8 tests/stress.py
```

Each test builds the C# host in a temporary directory, uses a disposable home with fake credentials and substitutes loopback HTTP endpoints **only in the temporary Python copy**. The release requires HTTPS. The tests exercise real CLI requests, events and native session files. There is no production relay, pairing with a phone, desktop UI control or production login. The fixtures assume the native catalog contains the model IDs in tests/lab.py and tests/test_next.py. Update these test fixtures deliberately for different generations.

| Check | Expected evidence |
| --- | --- |
| Profile | DPAPI round trip and rotation, recipient binding, invalid URL and header rejection, separate child environment and instance detection |
| Menu | OpenAI by default, filtered same-ID aliases, ten route changes, one rollout file and correct destination after restart |
| Next turn | Both directions, tool continuation, steering, effort-only edit, repeated edits, queue guard, failure re-selection, simulated remote mode and one legacy continuation |
| Stress | Six explicit compactions plus automatic compaction, three subagent levels, 12 tool results plus one error, 18 transient and three permanent failures, cancellation, eight overlapping chats for ten rounds |

## Release snapshot

Local checks on 2026-12-23 used 64-bit Windows, Python 3.14.2, the Store desktop package 26.1218.5643.0 and codex-cli 0.180.0-alpha.5. The tests do not establish compatibility with other releases.

## Windows desktop smoke test

On the same Store build, a second Windows session with a separate home exposed a startup failure in alpha.1. Chromium attempted to lock the usual user data directory before Electron read its override. Alpha.2 supplies the private directory to both layers. Keep the regular desktop closed during normal use.

The desktop check uses synthetic API credentials and a local HTTPS Responses server with a temporary certificate trusted only by the test process. Inspect the native model menu and check the received model ID and synthetic history on the server. Switch back to the same model on OpenAI, check the route record, then select a different relay model. Quit the test desktop, relaunch it, reopen the conversation, send another marker and verify the same conversation ID and one native history file. Keep production credentials out of this test.

The desktop check covers the UI and routing. Live OpenAI inference, real gateway compatibility, Windows sandbox provisioning, mobile pairing and optional review and recovery flags require separate tests. Before a stable release, also test real account login, desktop updates and rollback under a separate Windows user.
