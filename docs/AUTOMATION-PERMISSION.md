# macOS Automation permission (write tools)

The write tools (`create-album`, `add-to-album`, `remove-from-album`,
`set-photo-metadata`, `set-keywords`, `set-photo-date`, `set-location`,
`import-photos`) and `get-selected-photos` drive **Photos.app via AppleScript**.
Every one of those calls is an **Apple Event** sent to Photos, and macOS gates
Apple Events behind the **Automation** permission (TCC service
`kTCCServiceAppleEvents`). This is a separate permission from
[Full Disk Access](./FULL-DISK-ACCESS.md): granting FDA never fixes an
Automation failure, and vice versa.

Reads (`query`, `get-photo`, `export` of on-disk originals, …) don't use Apple
Events and are unaffected.

## Symptoms

- A write fails with **"macOS denied Automation access to Photos (Apple Events
  error -1743 …)"** or **"macOS has not granted Automation access to Photos …"**
  or **"… no answer to the consent prompt within 60s …"**.
- `doctor` (with writes enabled) reports its **`automation`** check as `fail`
  (denied) or `warn` (not determined).
- Before 2.2.3: the first write hung until the 5-minute tool timeout
  (`Operation timed out after 300000ms. Library may be very large.`) and every
  later write failed instantly with a misleading **`Photo not found: <uuid>`**
  for a photo that `query` / `get-photo` find without trouble. (photoscript
  turns the blocked Apple Event into "invalid photo id"; since 2.2.3 the server
  checks the permission before reporting a photo missing.)
- **System Settings → Privacy & Security → Automation** has no entry with a
  Photos switch for the process that runs the server.

## Why: who macOS asks about

TCC attributes an Apple Event to the **responsible process**, not necessarily
the app whose window you clicked:

- **Server launched from a terminal** (Claude Code CLI, a terminal-launched
  host): the terminal app is responsible. macOS shows the usual one-time
  *"Terminal wants to control Photos"* prompt and everything works after you
  click **OK**.
- **Server launched by a host that disclaims its child processes** — notably the
  **Claude desktop app**, which starts MCP servers through a `disclaimer`
  helper: the server's own processes become responsible for themselves. The
  Apple Events then come from the server's **Python interpreter** (or Node),
  which is a background process with no UI. macOS cannot show it a consent
  prompt, so the event is refused (or waits until the Apple Event times out)
  and **no dialog ever appears**. Resetting the host app's grant with `tccutil`
  doesn't help, because the host isn't the identity being asked about.

Confirm the attribution on your machine instead of guessing — stream the TCC
log while you retry a write:

```bash
/usr/bin/log stream --style compact --predicate 'subsystem == "com.apple.TCC"' --info | grep -i appleevents
```

The `Resp:` / `responsible_path=` part names the identity that needs the grant
(for example `…/Python.framework/Versions/3.13/Resources/Python.app/…` or a
`node` binary). Use the full `/usr/bin/log` path: in zsh, bare `log` is a shell
builtin and fails with "too many arguments".

## What the server does about it (2.2.3+)

- **Pre-flight, without prompting.** Before each photoscript call the sidecar
  asks macOS whether it may send Apple Events to Photos
  (`AEDeterminePermissionToAutomateTarget` with *ask-if-needed* off — no prompt,
  no Photos launch). If the answer is **denied**, the write fails immediately
  with the real cause.
- **A bounded consent wait.** If macOS has recorded **no decision**, the sidecar
  asks for consent (that shows the prompt where the host can show one) and
  waits at most **60 s** (`APPLE_PHOTOS_MCP_AUTOMATION_CONSENT_TIMEOUT_MS`)
  instead of burning the tool's 5-minute budget. A host that can't show the
  prompt therefore fails in about a minute, with a message naming the problem.
- **Never "Photo not found" for a permission problem.** Before reporting a
  photo missing, the sidecar re-checks the permission; `-1743` (and `-1744` /
  `-1712` when the permission is confirmed missing) raised anywhere in a write
  is reported as an Automation error.
- **`doctor` has an `automation` check** (writes enabled only): `ok` = granted,
  `fail` = denied, `warn` = not determined / Photos not running (checking would
  launch it) / undeterminable. It is the same non-prompting probe, so running
  `doctor` is always safe.

## Fixes

### 1. There is an entry in the Automation list → switch it on

**System Settings → Privacy & Security → Automation** → find the entry for the
responsible identity (your terminal, `Python`, `node`, …) → enable **Photos**.
Retry the write, or re-run `doctor`.

### 2. Run writes from a host that can show the prompt

The most dependable workaround: do write work from a session whose server is
launched from a terminal (for example the Claude Code CLI). The prompt appears
for the terminal app; click **OK** once. Reads keep working from any host.

### 3. Trigger the prompt once for the server's own interpreter — only if the bundle can prompt

When the TCC log shows the **Python interpreter** as the responsible process
(the disclaimed-host case), the grant has to be recorded for that interpreter.
Running the interpreter from Terminal does **not** do it — Terminal becomes the
responsible process and gets the grant instead (useful only to prove that
photoscript, Photos and the library are fine). The idea is to launch the
interpreter's own app bundle through LaunchServices so it is responsible for
itself:

```bash
PY="/path/to/apple-photos-mcp/venv/bin/python3"   # doctor's python_interpreter check prints this path
APP="$("$PY" -c 'import sys; print(sys.base_prefix + "/Resources/Python.app")')"
open -W -a "$APP" --args "$(dirname "$PY")/../../src/utils/photos_reader.py" automation-status --request
```

⚠️ **This does not work with the python.org framework `Python.app`** (verified
on 3.13.2 per #147, and 3.14 here). Attribution is correct (`org.python.python` is responsible for
itself), but `tccd` refuses to prompt for any client whose `Info.plist` lacks
`NSAppleEventsUsageDescription`, and that bundle has none:

```
tccd: Refusing TCCAccessRequestIndirect for service kTCCServiceAppleEvents and client …/Python.app[0] without NSAppleEventsUsageDescription key
```

The command then prints `"status": "not-determined", "requestCode": -1743` and
**no dialog appears**. The plist can't be edited without breaking the bundle's
code signature. Check whether your interpreter's bundle can prompt at all:

```bash
/usr/libexec/PlistBuddy -c 'Print :NSAppleEventsUsageDescription' "$("$PY" -c 'import sys; print(sys.base_prefix)')/Resources/Python.app/Contents/Info.plist"
```

If that prints an error, the bundle cannot receive the grant — use fix 2. A
bundled wrapper app that carries the key is the real fix and is tracked
upstream; until then, run writes from a terminal-launched host.

### 4. Start over after a "Don't Allow"

A denied decision is sticky. Reset it for the responsible identity and retry:

```bash
tccutil reset AppleEvents org.python.python    # Python.app; use the bundle id the TCC log names
```

## Checking without side effects

```bash
"$PY" /path/to/apple-photos-mcp/src/utils/photos_reader.py automation-status
# {"status": "granted" | "denied" | "not-determined" | "photos-not-running" | "unknown", ...}
```

Run from Terminal this reports **Terminal's** permission (the responsible
process), not the server's — use the `doctor` tool to see what the server
itself gets.
