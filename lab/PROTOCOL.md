# M1 runner API

`python -m lab.run --help` lists required provenance and child command flags.
`--pilot <folder>` runs the owner's `mission.py` from an external folder (D-038); see
`docs/pilot-interface.md`. Use `--pilot` or a command after `--`, not both.
The runner never starts SITL (see `lab.supervise` below). `--ardupilot-version`
and `--container` must describe the actual connected build/image, not an intended
version. Without a container (native WSL), use `--equipment-check` instead of
`--container`: the manifest then records `container: null` and host
`equipment-check`, and `plv` refuses the run as M1 evidence. The CLI
inspects Git commit/dirty state and hostname. Declare every mission input with
`--input-source`, including `runner` and `autopilot`. Version 1 of the accepted
run format is unchanged. Synthetic tests use explicitly synthetic provenance.

`run(root, metadata, command, endpoint=..., timeout=..., factory=..., guard=...)`
reserves `root/run_id` exclusively and returns `(Path, result_dict)`. Metadata
contains the accepted manifest fields except schema_version/started_unix_us,
which the writer supplies. Invalid metadata, duplicate directories, and storage
errors raise; no fallback provenance or replacement run is invented. After
reservation, ordinary connection, launch, protocol, mission and interruption
failures produce failed evidence. Disk exhaustion, SIGKILL, and power loss can
leave incomplete evidence; such a directory must remain for diagnosis and must
never be reused. JSON publication follows tlog fsync/close; the two JSON files
are individually atomic, not an atomic directory transaction.
`invocation.json` separately records child argv, endpoint, protocol and timeout;
it is diagnostic provenance outside the validator's strict schema.

Child stdin/stdout use UTF-8 JSON objects, one per line, flushed promptly. Stderr
is saved as `mission.stderr`. Stdout is exclusively protocol, at most 4096 bytes
per line. No shell is involved. The parent sends one initial object:

    {"protocol":"m1-child-v1","seed":42,"scenario":{"name":"synthetic-plumbing"},"mode":"offline"}

The child issues one request at a time and reads its response before issuing
another. No request IDs or concurrent requests are supported. Exact keys:

* `{"op":"receive","type":null,"timeout":1}`: type is null, HEARTBEAT,
  GLOBAL_POSITION_INT, SYS_STATUS, GPS_RAW_INT, EKF_STATUS_REPORT, COMMAND_ACK or
  STATUSTEXT; timeout is finite seconds in [0,5]. Reply is
  `{"type":"HEARTBEAT","packet":"<base64 wire packet>"}`, or `{"packet":null}`
  on timeout. Each selected incoming packet is recorded before delivery;
  packets skipped while waiting for a selected type are also recorded.
  HEARTBEAT and GLOBAL_POSITION_INT go to `flight.tlog` (run format v1).
  The other types go to the sidecar `aux.tlog` (same record layout, 8 MiB limit,
  malformed packets ignored). The validator does not read `aux.tlog`.
  The pilot interface (`lab/pilot_api.py`) always asks with type null and decodes the packets.
* `{"op":"send","packet":"<base64 bytes>"}`: writes 1..280 bytes to the
  connected transport. Reply `{"sent":N}`. There is no command selection,
  encoding, retry, mode transition, or mission policy in the runner. An ack
  here means bytes were handed to transport, not autopilot command acceptance.
* `{"op":"event","kind":"learner_note","source":"runner"}`: reply
  `{"recorded":true}`. Source must be declared; lifecycle kinds are reserved.
* `{"op":"outcome","success":true,"failure_reason":null}`: terminal request,
  no reply. Failure uses false and the accepted `{code,detail}` reason object.
  Then close stdout and exit zero. A nonzero exit, extra protocol content,
  missing outcome, or failure to exit before timeout overrides claimed success.
  When the child reported a failure and then exits nonzero, the run is a
  `mission_exception` whose detail names the exit status and the reported failure.

The child launcher (`lab/mission_child.py`) keeps this protocol on a private copy of
stdout and points `sys.stdout` to stderr, so a stray `print()` cannot break the protocol.
An exception in the pilot's `run()` becomes a `mission_exception` outcome. An exception after
the outcome makes the launcher exit nonzero, so the runner rejects the outcome.

Telemetry is pulled by receive requests, not a background thread. This is a
filtered receive trace, not proof of continuous coverage. There is no implicit
readiness or mission acceptance: the child owns those decisions. Reported
success still requires the schema's heartbeat and position packets. Before any
accepted telemetry, failure codes disallowed for empty tlogs become runner_error
with the original code/detail preserved in the detail. Malformed selected
packets and boot rollback are rejected before storage; previously valid records
remain. Other traffic and non-1/1 traffic are filtered without rewriting packets.

`Connection.receive(type, timeout)`, `wait_heartbeat(timeout)`, and
`heartbeat_fresh(max_age)` are mission-neutral, bounded helpers. A fake transport
needs `recv_match(blocking=False)` returning None or an object with
`get_msgbuf() -> bytes`, `write(bytes)`, and `close()`. These methods and the
factory **must return promptly**; injected Python code is not forcibly timed
out. The lazy pymavlink default supports only explicit 127.0.0.1 UDP endpoints
with a port from 1 to 65535; TCP retry behavior is deliberately excluded. No
dependency is installed. For `udpin` it binds the port exclusively
(`lab.endpoint.open_exclusive`): a run fails with `connection_failed` when any other
socket has the port, for example a second runner or MAVProxy, and no later socket
can share it.

The default live path and CLI use `WallPowerGuard` from `lab.power`.
On native Linux the guard reads `/sys/class/power_supply` at each checkpoint.
Only supplies with type `Mains` qualify. At least one supply must report
`online=1`. Missing, unreadable, malformed or oversized attributes cause
unknown status. Battery status does not prove wall power. Other supply types
do not qualify. The source reads at most 128 entries and 64 bytes per
attribute. Reads use local sysfs files. No external commands or system changes occur.

Under WSL (the kernel release names Microsoft) the Linux side shows no power
supply, and a laptop battery stays hidden. The guard reads the Windows host
instead: one read-only helper, started only from the absolute path
`/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe` (never from the
search path), calls `GetSystemPowerStatus`. The reader thread sends a numbered
request every 0.5 s (`q <n>`) and waits for the matching answer
(`power <n> <ACLineStatus> <BatteryFlag>`). `ACLineStatus` 1 is online (a desktop
with no battery, or a laptop on its adapter); 0 is offline (on battery); any
other value is unknown.

- Freshness uses the guard's own monotonic clock, not a time from the helper.
  The guard reads its clock again when it counts an answer: the answer counts only
  when it is accepted within 2 s of its request, and within 2 s of the request of
  the previous accepted answer. A delayed reader thread cannot make a late answer
  fresh. The next request goes out 0.5 s after the previous answer was accepted. A late answer,
  a missing answer, the newest answer older than 2 s, a wrong request number,
  an incomplete or oversized line (more than 64 bytes), a status byte above 255,
  garbage, or a helper that cannot start or has stopped is unknown.
- The first offline or unknown result is kept until `close()`. A later online
  answer never erases it.
- Admission (`before_connect`, `before_launch`) needs 3 consecutive AC-online
  answers that span 1 s or more on the guard clock (first to last accepted answer),
  and the newest answer requested after the admission check began. The wait for this is limited
  to the remaining run budget and to 10 s.
- The runner stops the helper after the run (`guard.close()`); the helper also
  ends when its input pipe closes. `close()` raises when it cannot confirm that
  the helper exited and the reader thread stopped. The runner then keeps the
  original failure and adds the cleanup failure to its detail.

There is no bypass variable. `python3 -m lab.power` prints the state and exits 0
only after the same admission check passes.

SITL is a separate process that the runner does not start. Start it under the
power supervisor: `python3 -m lab.supervise -- scripts/sitl-up`. The supervisor
uses the same guard and starts the command in a new process group that it owns.
After AC loss, unknown power or a lost reading, it stops that whole group (TERM,
grace, KILL) and reaps the leader. It never signals other processes. Ctrl-C,
SIGTERM and SIGHUP stop the group in the same way. The signal handler only
records the first request: it ends a power admission wait, and further signals
cannot interrupt the stop (TERM, grace, KILL, reap). Exit status: 3 when power
refuses the start, 4 when AC loss stopped the command, 5 when cleanup cannot be
confirmed, 128 + the signal number after a stop signal (also during the power
check), else the status of the command.

Offline or unknown status prevents connection and child launch. During a run,
either status stops the child process group. The runner writes the failure
reason. An AC failure remains in result detail before telemetry, even when
the accepted format requires `runner_error`. The format remains unchanged.
The guard keeps its first failure. AC recovery does not resume the run.
Start a new run after AC checks pass.

For an injected guard, supply `guard(phase, process)`; phases are
`before_connect`, `before_launch`, `poll`. Raise `RunFailure("ac_unavailable",
detail)` or `RunFailure("ac_lost", detail)` as appropriate. It is called every
receive iteration and approximately every 20 ms while awaiting child output.
The callback must itself be bounded. The run deadline is checked at the same
checkpoints, including during receives.
Each child starts a new POSIX session; `stop_child(process, grace=0.5)` sends
group TERM then KILL and reaps the leader, including after leader exit. Children
must not daemonize or escape their group. This is cleanup isolation, not a
security sandbox. SIGINT/SIGTERM finalize interrupted evidence from the main
thread; other-thread embedders provide cancellation through the guard callback.
The signal handler only records the first signal. The runner reads it at every
checkpoint and once more before it accepts an outcome, and it ends a power
admission wait. A factory or transport call is not cut short: the signal counts
when that call returns. The handlers stay installed until the child is stopped and
the evidence is written, so further signals cannot interrupt the cleanup.

## Review clarifications

`read_ac(root=...)` and `WindowsHostPower()` return `ACState.ONLINE`, `OFFLINE` or `UNKNOWN`.
`WallPowerGuard(source=...)` accepts a prompt, zero-argument source for tests.
Source exceptions and invalid return values cause unknown status.
The guard never signals, polls or reaps the child. The runner owns cleanup.
Create a new guard for each run; the runner calls its `close()` if it has one. Injected fake transports skip the default
guard, so tests do not depend on host power. Supply a guard to test AC loss.
The CLI always supplies a guard. It has no AC bypass flag.

Version/image strings are operator assertions, not
independent verification of a running autopilot or container.

The child is trusted as the author of its declared events and outcome. Source
labels and failure codes supplied by the child are declarations, not verified
provenance. Flight acceptance must inspect evidence separately. Incoming child
protocol is UTF-8 only. Selected malformed telemetry remains a fail-closed
connection error; BAD_DATA recovery is not implemented in M1.

Telemetry evidence is capped at 64 MiB. Child stderr is checked on each runner
checkpoint and aborts over 1 MiB; this is a polled limit and can overshoot during
a burst. It is not a disk quota or a sandbox for hostile child code.

Guard callbacks must not reap the child leader. Use `stop_child` for cleanup.
The runner observes exit with `waitid(WNOWAIT)` until it sends group signals.
