# Composer MCP process lifecycle

`elspeth-composer` needs the `mcp` and the `webui` extra:

```bash
uv sync --frozen --extra mcp --extra webui
```

`elspeth-composer` retains its stdio protocol and `--scratch-dir` / `--data-dir`
arguments. In its fresh console interpreter, the command executes the dedicated
standard-library supervisor file, which
owns exactly one private runner. The runner inherits the original stdin,
stdout, stderr, working directory and ordinary environment. The supervisor
neither parses nor relays MCP messages and writes diagnostics only to stderr.

Startup requires binding an ephemeral IPv4 socket on `127.0.0.1`. A fresh nonce
authenticates the bounded private control connection; the runner consumes its
bootstrap environment before importing the application or providers. Loopback
denial fails startup. This private socket does not serve tools or HTTP. Same-user
processes able to inspect or manipulate another process's environment are
outside the nonce's isolation claim.

The runner has 30 seconds from launch to authenticate. The limit is provisional.
If it passes, the supervisor kills the runner, says so in one line on stderr and
exits with a failure status. A runner that exits earlier is reported at once.
When a stop is requested or the controller dies before the runner has
authenticated, the runner has at most two seconds from its launch.
On Windows the supervisor does not notice during a start that its controller has
died, so a runner that hangs then can stay for the full 30 seconds.

Before serving tools, the runner registers its real process recovery owner and
executor events. On EOF or catchable shutdown it arms independent supervision,
seals and joins its retained preflight coordinator, joins worker execution and
quarantine observers, and acknowledges completion only after settlement. The
supervisor retains process custody until actual exit. Unresolved work is forced
to exit after the fixed recovery grace; a forced exit is a failure. Embedded
`create_server` / `_build_stdio_server` construction uses the embedding host's
executor owner and does not launch or shut down a process lifecycle.
`main` owns the console process and must not be invoked inside an existing host.

The existing Linux parent-death guard now belongs to the supervisor. Controller
death sends SIGTERM to its stop-intent handler, which arms supervision and asks
the runner to settle cooperatively. Registration detects reparenting against its
recorded parent identity. This extra kernel protection does not run in embedded
hosts. On other platforms, controller loss relies on stdio EOF; the shared
portable supervisor still handles catchable shutdown and runner recovery.
A healthy runner force-exits if its authenticated supervisor channel is lost.
Simultaneously destroying the supervisor and an already unresponsive runner
cannot be made recoverable by this portable user-space mechanism.

The same production supervision path runs on Linux, Windows, macOS and BSD;
platform support has not been narrowed. Linux process/stdio and cleanup controls
have been exercised. Native Windows handle/console and macOS/BSD qualification
remain outstanding; Linux adapter tests do not establish native qualification.

## Tool call records

The standalone server appends a JSON record per tool call to
`<session_id>.events.jsonl` in the scratch directory. Calls made before
the first session is known stay in memory until the session resolves.
Deleting a session leaves its event history in place.
When a preview is in progress, its record stays with the session and
revision it inspected, even if you load a different session.

When the stored data of one session proves damaged, the server refuses
that session and keeps serving the others. The message names the session
and the files to inspect. The server then refuses to read, change, save,
load or delete that session, and a preview of it still waiting for
preflight does not run. Use `load_session` or `new_session` to go on.
`list_sessions` keeps working. It leaves out the working state while the
damaged session is the current one. Each refused call, from the one that
finds the damage, returns the code `session_damaged` and is recorded as
`failed`. The refusal lasts until the server restarts, or until an
embedded host creates a new server instance. Inspect the session file and
its event file first.

Unsaved work can hold damage too, for example after you load a damaged
session and delete it. The server refuses that work with the same code and
a null `session_id`, until you load a session or create one.

When the event file of one session refuses a record, the server writes the
record to `<session_id>.events.recovered.jsonl` and then refuses that
session in the same way. The event file may hold part of that record or
all of it, so inspect both files before you restart the server. If neither
file takes the record, the server refuses every further call. The last
operation may already have changed the session, so check the session file
before you repeat it.

Any other audit integrity failure stops tool dispatch on that server.
This includes damage the server cannot tie to one session. The client
receives a fixed diagnostic, and a preview still waiting for preflight
cannot run its tool. Inspect the session and audit records before
restarting the server. Embedded hosts must create a new server instance
to resume tool calls.

A session file that cannot be read as canonical JSON or as a saved
composition is refused by `load_session` with the reason, and
`list_sessions` leaves it out. The file is not changed.

Every record carries `display_result_variant`. When the server retains a
canonical result, the record also carries `result_variant`. A completed
call can contain a refusal. Read `status` to distinguish success from a
failed operation. A cancelled call or a plugin crash has no canonical
result and uses `substitution` for the display.

The record of a `set_pipeline` call carries its arguments a second time in
`authority_arguments_canonical`, with their hash. That form keeps the order in
which the call declared sources and merge branches; `arguments_canonical`
sorts them. A call refused for its arguments has neither.

To check a closed history in the matching ELSPETH environment, replace
`session.events.jsonl` with the path to the file.

```python
from pathlib import Path

from elspeth.composer_mcp.audit import verify_events_sidecar_integrity

verify_events_sidecar_integrity(Path("session.events.jsonl"))
```

The verifier checks the stored argument and result bytes against their
recorded hashes and checks result forms against the recorded status. It
refuses a successful `set_pipeline` record without ordered arguments. It
returns normally on success. If a record fails, keep the original
file and investigate the reported line. A file written before result forms or
ordered arguments were recorded fails this check and is refused; this version
has no reader for it. Check such a file with the version that wrote it. To
avoid mixing formats, start new sessions in a fresh scratch directory after
upgrading.
