# CLAUDE.md

Guidance for working in this repository.

## What this project is

`logged_tcp_proxy` is a small command-line TCP proxy. It listens on a local
address, accepts incoming connections, opens a connection to a configured remote
("destination") address, and relays bytes in both directions while **printing
the payload to the console** in a chosen numeric format (lowercase/uppercase
hexadecimal, decimal, octal, or binary). It was originally written to debug
MODBUS/TCP traffic and is published as an open-source CLI on crates.io.

The payload logging is the whole point: the binary is a transparent
man-in-the-middle you put between a client (e.g. a MODBUS device or master) and a
server so you can watch the raw bytes of the conversation.

## Crate facts

- Package name / binary: `logged_tcp_proxy` (a **binary-only** crate — there is
  intentionally no `lib` target, so nothing is published as a library on
  docs.rs).
- Edition: `2024`. MSRV (`rust-version`): `1.85.1` (edition 2024 requires
  rustc ≥ 1.85).
- License: `MIT OR Apache-2.0`.
- Repository: https://github.com/qwerty541/logged-tcp-proxy

## Source layout

All source lives in `src/`:

- [`src/main.rs`](src/main.rs) — entry point. Parses CLI arguments and refuses a
  `--remote-addr` that is the proxy's own listening address (a clap usage error, exit
  `2`, before anything is bound; see `args::remote_is_own_listener`), configures
  `env_logger` (level, timestamp precision, no target/module path), starts listening
  for the shutdown signals (`shutdown::listen`, before anything is bound; a failure is
  logged and the process exits `1`), then builds a multi-threaded Tokio runtime by hand
  (`tokio::runtime::Builder::new_multi_thread`) whose worker-thread count comes from
  `--threads` (default 4, instead of a compile-time constant), and drives
  `conn::initialize_tcp_listener` on it via `block_on`, handing it the future of the
  first shutdown signal. A runtime that fails to build is logged and the process exits
  `1`. After the first shutdown signal the runtime must be **dropped normally** at the
  end of `main` (never `shutdown_background()`, never a `process::exit` on the success
  path): its drop cancels every connection still open, and dropping each connection's
  task is what logs its `(interrupted)` close summary — the drop also waits for that to
  finish. Only the black-box shutdown cases (real signals on POSIX, Ctrl-Break on
  Windows) would notice a change here: the in-crate runtime-drop test builds and drops a
  runtime of its own, so it pins the mechanism, not `main`. The one `process::exit`
  after startup is `shutdown::force_exit`, on a *second* signal, from the signal thread
  — deliberately not the clean path.
- [`src/shutdown.rs`](src/shutdown.rs) — the shutdown signals (a leaf module).
  `ShutdownSignal` names the signal that asked for the shutdown: `Interrupt` (Ctrl-C:
  SIGINT on Unix), `Terminate` (SIGTERM) and `Hangup` (SIGHUP) on Unix, `Break`
  (Ctrl-Break) and `ConsoleClose` on Windows — the platform-specific variants are
  `#[cfg]`-gated, so neither platform sees, or matches on, the other's. Its `Display`
  is the name the shutdown lines show (`SIGINT`, `SIGTERM`, `SIGHUP`; `Ctrl-C`,
  `Ctrl-Break`, `console window closed`), and `forced_exit_status` the status a forced
  exit leaves — what a shell shows for a program the signal ended, 128 + its number on
  Unix, `STATUS_CONTROL_C_EXIT` (`0xC000013A`) on Windows; an ordinary exit status
  (`process::exit`), not a death by the signal — or `None` for a **hang-up**
  (`Hangup`, `ConsoleClose`), which never forces an exit: it only reports that the
  terminal went away, and one hang-up can arrive as two (closing the terminal of a
  foreground proxy sends SIGHUP from the shell, which passes it on to its jobs, and
  ~0.3 ms later from the kernel, as the shell exits — counted as a second request, that
  forced an exit and lost most summaries).
  `listen()` spawns the `shutdown-signals` thread, which runs a current-thread runtime
  of its own (`enable_io`: the I/O driver delivers signals) for the rest of the process,
  and returns only once that thread listens — so from the `Listener bound` line on,
  every shutdown signal is handled. The future it returns resolves with the first
  signal (a `oneshot` across the two runtimes). The thread then keeps listening, and a
  second request to stop calls `force_exit`: a signal with a `forced_exit_status`,
  arriving `SAME_REQUEST` (500 ms) or longer after the first — anything sooner is part
  of the same request (a wrapper such as `npm run` passing on a Ctrl-C the terminal
  already sent the whole process group; a service manager sending SIGTERM and SIGHUP
  together). `force_exit` logs a `warn` line on a thread of its own, waits for it at
  most `FORCED_EXIT_LOG_WAIT` (100 ms — logging blocks on stuck output, one reason a
  shutdown hangs), then calls `process::exit`. `Signals::recv`'s `select!` is
  `biased`, so signals that arrive together are reported deliberate-first (SIGINT,
  SIGTERM, SIGHUP; Ctrl-C, Ctrl-Break, close) instead of at random. Why a thread
  and runtime of its own: once tokio has listened for a signal it captures that signal
  for the rest of the process, and the main thread cannot listen while `main` drops the
  proxy's runtime — the drop waits for every connection task and for blocking-pool work
  such as an in-flight `getaddrinfo` — or while it is stuck writing to a full output
  pipe. On Unix, SIGTERM and SIGHUP are listened for only when the proxy was not started
  with them ignored (`unless_ignored`): signal-hook-registry, under tokio, replaces an
  inherited `SIG_IGN` and never passes the signal on to it, so listening regardless
  would make `nohup` stop protecting the proxy. `is_ignored` is a read-only `sigaction`
  query — the crate's only `unsafe`, and the reason for the unix-only `libc`
  dependency. SIGINT is listened for even when ignored, as it always was: a background
  job of a shell script starts with SIGINT ignored, and such a script may stop the proxy
  with `kill -INT`. On Windows, tokio parks its handler thread on `CTRL_CLOSE_EVENT`, so
  Windows ends the process only after its ~5 s grace period, which is enough for the
  clean shutdown; the logoff and system-shutdown events reach only services, so they
  are not listened for.
- [`src/args.rs`](src/args.rs) — the `clap`-derived `Arguments` struct (all
  fields `pub`) plus three CLI value enums (`LoggingLevel`,
  `PayloadFormattingKind`, `TimestampPrecision`). Each enum derives clap's
  `ValueEnum` (`#[derive(ValueEnum)]`), and its `FromStr` and `Display` impls are
  generated by two local `macro_rules!` helpers — `argument_impl_from_str!` and
  `argument_impl_display!` — that delegate to the `ValueEnum` possible values, so
  the accepted strings live in exactly one place. Because the derived `ValueEnum`
  renames variants to kebab-case by default, the only multi-word variants,
  `PayloadFormattingKind::LowerHex` / `UpperHex`, carry
  `#[value(name = "lowerhex")]` / `#[value(name = "upperhex")]` overrides to keep
  their historical no-separator spellings (without them, clap would expect
  `lower-hex` / `upper-hex` and reject the `default_value = "lowerhex"`). The
  `value_enum_names_match_documented_cli_values` test in
  [`src/tests/cli_args.rs`](src/tests/cli_args.rs) pins every enum's value names so
  a casing change can't silently regress them. Each enum then converts into its downstream type:
  - `LoggingLevel` → converts into `log::LevelFilter`.
  - `PayloadFormattingKind` → selects a `logged_stream` formatter via
    `get_formatter_by_kind`.
  - `TimestampPrecision` → converts into `env_logger`'s timestamp precision.

  Separately, the `remote_addr` field is a `TargetAddr` enum (a free-form parsed
  type, **not** a `ValueEnum`): its `parse_remote_addr` value-parser accepts a
  literal `IP:port` (→ `TargetAddr::Socket`, connected to directly, never resolved)
  or a `hostname:port` (→ `TargetAddr::Named`, resolved via DNS at connect time),
  validating only the address *shape* at parse time so an obviously malformed value
  is rejected at startup. `--bind-listener-addr` stays a literal `net::SocketAddr`.

  `remote_is_own_listener(bind, remote)` (`pub(crate)`) is the one check that needs
  both addresses, so it cannot be a value parser: `main` runs it right after parsing.
  A proxy pointed at itself dials itself for every connection until
  `--max-connections` are in use, then stops accepting. The check is true only for a
  literal remote that is the listener's own address: the same IP on the same port, an
  IPv4-mapped IPv6 address counting as the IPv4 one, and for IPv6 the same scope id.
  That is certain on every OS — the proxy sets no `SO_REUSEPORT`, so once its bind
  succeeds no other server listens there — and nothing less certain is flagged, so a
  working setup is never refused. In particular nothing behind a wildcard listener
  (`0.0.0.0`/`::`) is: a loopback remote on its port does reach the proxy on Linux,
  where no other server can share that port, but on macOS a server bound to the
  loopback address itself can share it and takes those connections. Hostnames
  (resolved per connection), a remote of `0.0.0.0`/`::` and `-b IP:0` pass as well,
  as does the same port on another host (`-b 0.0.0.0:502 -r 10.0.0.7:502`, the usual
  MODBUS gateway). The case table is
  `remote_pointing_at_the_proxy_itself_is_detected` in
  [`src/tests/cli_args.rs`](src/tests/cli_args.rs).

  The `connection_ids` field is a positively-named `bool` behind the opt-out
  `-n` / `--no-connection-ids` flag (`ArgAction::SetFalse`, default `true`): it
  controls the per-connection `[#N]` id tags on console output. The short letter
  is written out as `short = 'n'` rather than derived, because a bare `short`
  takes its letter from the *field* name and would yield `-c` — a flag that reads
  as *enabling* the tags while doing the opposite. Spelling it `n` also leaves
  `-c` free, and pointing the right way, for an explicit `--connection-ids`
  positive counterpart should one ever be added.

  The `close_summary` field follows the same pattern behind `-x` /
  `--no-close-summary` (`ArgAction::SetFalse`, default `true`): it controls the
  per-connection close summary line. Its letter is spelled out too — a bare `short`
  would derive `-c` again, and `-n` is taken — and `x` was picked because it is the
  closing marker of peer.py's `x closed: sent N B, received M B` line, the peers'
  own counterpart of the summary.

  Every option's short flag is written out (`short = 'l'`, never a bare `short`).
  A bare `short` takes its letter from the *field* name, so renaming a field would
  silently move a public flag — the long name can be pinned separately, so even
  `--help` need not look different — or collide with another option. clap enforces
  uniqueness only through a debug assertion, so a collision panics under `cargo
  test` but a release build, which is what `cargo install` produces, ships two
  options sharing a letter. The `short_flags_are_pinned_and_unique` test in
  [`src/tests/cli_args.rs`](src/tests/cli_args.rs) pins the whole letter map, so
  none of this can drift unnoticed. (Field *order* is irrelevant — clap derives
  nothing from it.)

  Note the comment convention in this file: a `///` doc comment on a field becomes
  that option's `--help` text (clap renders it verbatim, minus a trailing period),
  while a `//` comment is a maintainer-only note that never reaches the CLI. Keep
  implementation rationale in `//` — promoting it to `///` leaks internals such as
  `ArgAction::SetFalse` into user-facing help. Where a field carries both, a bare
  `//` line separates them — see `threads`, `connection_ids` and `close_summary`,
  the three fields whose letter choice needed explaining — so the switch from help
  text to maintainer note is obvious at a glance instead of reading like a dropped
  slash.
- [`src/conn/`](src/conn) — the networking core, a directory module.
  [`conn/mod.rs`](src/conn/mod.rs) is its root: it declares the three submodules and
  holds the whole connection lifecycle in reading order — bind/serve, accept loop,
  dial, per-connection handler, byte pump. Three per-connection concerns live in
  submodules: [`conn/logging.rs`](src/conn/logging.rs) (`pub(crate) mod logging`),
  [`conn/stats.rs`](src/conn/stats.rs) (`pub(crate) mod stats`) and
  [`conn/idle.rs`](src/conn/idle.rs) (private `mod idle`). Two names are unavailable
  for a submodule of `conn`: `log` (it shadows the `log` crate inside `conn`, so
  every `log::info!` in `mod.rs` fails to resolve) and `conn` itself
  (`clippy::module_inception`, a hard error under `-D warnings`).
  - `initialize_tcp_listener(arguments, shutdown_signal)` (`pub`, returns
    `io::Result<()>`) — binds the `TcpListener` (returning `Err` on a bind failure
    instead of panicking), logs that it is ready, then serves until `shutdown_signal`
    (any `Future<Output = ShutdownSignal>`; in `main`, the one `shutdown::listen`
    returns) resolves, via `serve_until_shutdown`, and returns `Ok(())` for a clean
    exit.
  - `serve_until_shutdown(listener, arguments, shutdown_signal)` (`pub(crate)`) — a
    `tokio::select!` runs the accept loop until the shutdown signal, then logs
    `Received shutdown signal (<name>), stopping listener.`; dropping the accept-loop
    future closes the listener. Extracted from `initialize_tcp_listener` so tests can
    drive it with a pre-bound listener and a `oneshot` standing in for the signal.
  - `run_accept_loop(listener, arguments)` (`pub(crate)`) — the accept loop:
    for each accepted connection it mints the next per-run connection id (a plain
    local `u64` counter starting at 1 — the accept loop is a single task and the
    only writer, and each handler receives the value by copy, so no atomics are
    needed; ids are minted only for successful accepts), creates the connection's
    `ConnStats` record (from `conn::stats`; `ConnStats::accepted` mints its `ConnLog`
    and logs the tagged accept line), and spawns a task that lends the record to
    `incoming_connection_handle`, then drops it — logging the close summary — and
    then the permit. The record is created *before* `tokio::spawn`, never inside the
    handler: the runtime can drop a task before its first poll (a shutdown signal
    right after an accept), and an async fn's body does not run until polled, so a
    record the handler created would leave such a connection without a summary — keep any
    `.await` out of that stretch. It is *lent*, not moved: the handler's future, which
    owns both `LoggedStream`s, borrows it, so it is always dropped first — including
    when the runtime drops the task mid-`.await` — which is what makes the summary
    the connection's last line. Concurrency is bounded by a `tokio::sync::Semaphore`
    sized to `--max-connections`: a permit is acquired *before* `accept()` (so at
    capacity the loop stops pulling from the backlog — backpressure) and held by the
    connection task until it closes. An `accept()` error is logged and retried after
    an exponential backoff (`next_accept_backoff`, 10 ms → 1 s, reset on success), so
    a persistent failure such as file-descriptor exhaustion can't spin the loop.
    Extracted from `initialize_tcp_listener` so it can be driven by tests with a
    pre-bound (ephemeral-port) listener.
  - `incoming_connection_handle(arguments, client_stream, conn_stats)` (private) —
    sets up the per-connection bidirectional relay (see below), tagging all of the
    connection's log output via the `ConnLog` its `&ConnStats` lends it
    (`conn_stats.conn_log()`), handing each `relay` its direction's `RelayStats`
    handle, recording the endings it causes itself (`Teardown::ConnectFailed`,
    `Teardown::IdleTimeout`), and — when `--timeout` is set — creating the
    `conn::idle` clock and racing the relays against its watchdog.
  - `client_stream_kinds(max_level)` (`pub(crate)`) — the event kinds the client
    stream keeps: `Error` always, `Read` and `Write` (the payload) only when
    `max_level` reaches `PAYLOAD_LEVEL` (`debug`), the level the payload is logged
    at. The handler passes `log::max_level()` — the most verbose level `--level` or
    any `RUST_LOG` directive enables — never `--level` itself. See
    [Logging / de-duplication](#logging--de-duplication-detail-intentional) for why.
  - `connect_to_target(target)` (private) — opens the destination `TcpStream` for
    one client: a `TargetAddr::Socket` is dialed directly (no DNS), a
    `TargetAddr::Named` is resolved via DNS here (once per connection, tokio trying
    each resolved address in turn). A resolution failure is returned as an
    `io::Error` and handled by the caller exactly like any other connect failure.
  - `relay(reader, writer, stats, activity)` (private, generic) — copies bytes in
    one direction until end-of-stream or a read/write error, counting each chunk on
    its direction's `stats` handle (a `RelayStats` from `conn::stats`) as soon as it
    is read and recording it on the shared `activity` clock (an
    `Option<&ActivityClock>` from `conn::idle`, when one is given), then reports how
    it ended (`RelayEnd`: end-of-stream, read error or write error) — which logs the
    direction's closing line, see `conn/stats.rs` — and shuts down `writer` to
    forward the close to its peer. It stays in the module root, not in
    `conn/idle.rs` or `conn/stats.rs`: its subject is the byte pump and the clock and
    counters are arguments, so keeping it beside `incoming_connection_handle` keeps
    the whole data path in one file. The price is that `ActivityClock::record` and
    the `RelayStats` methods must be `pub(super)`.
- [`src/conn/logging.rs`](src/conn/logging.rs) — the per-connection `[#N] ` console
  tag. `ConnLog` (`pub(super)`) is everything one connection logs: it owns that
  connection's tag (an empty string with `--no-connection-ids`, which renders
  byte-for-byte like no prefix at all) and exposes `trace`/`debug`/`info`/`warn`/
  `error` for the lifecycle lines plus `prefix()` for the two `ConsoleLogger`s.
  Routing every per-connection line through it is what makes the tag structural
  rather than a convention each new call site must remember — and the private
  `prefix` field makes `ConnLog::new` (and with it the `--no-connection-ids` branch)
  the only way to obtain one, while the private `log` method is the single sink the
  five level methods route through. The tag's delimiters are the `CONN_TAG_OPEN` /
  `CONN_TAG_CLOSE` consts, which the tests' `strip_conn_tag` parser also uses, so the
  grammar is defined in exactly one place; they are why the module is declared
  `pub(crate) mod logging` rather than private with a `pub(crate) use` re-export — in
  a binary crate nothing is exported, so a `pub(crate) use` whose only consumer is
  `#[cfg(test)]` code is an `unused import` **error** under
  `cargo clippy -- -D warnings` on the bin target, even though `cargo test` passes.
  Each connection's `ConnLog` is minted by, and lives in, its `ConnStats` record.
- [`src/conn/stats.rs`](src/conn/stats.rs) — the per-connection close summary.
  `ConnStats` (`pub(super)`) is one accepted connection's record:
  `ConnStats::accepted` mints its `ConnLog` and logs the accept line, and its `Drop`
  logs the close summary, so — unless `--no-close-summary` turned the summary off —
  every accept line is matched by exactly one summary by construction (a killed
  process — SIGKILL, or a forced exit on a second request to stop — runs no
  destructors and prints none). Never create one for
  anything but an accepted connection. In between it collects what the summary
  reports: per direction a byte counter (`AtomicU64`, `Relaxed` on the same
  single-task premise as `ActivityClock` — the two files point at each other, keep
  them in sync) and how that direction's relay ended (`ending`, a `OnceLock<Ending>`),
  which direction stopped first (`first_to_stop`, a `OnceLock<Direction>`), and an
  ending the handler caused itself (`teardown`, a `OnceLock<Teardown>`). Each relay
  holds a `Copy` `RelayStats` handle (`received`, `finished`); `finished` also logs
  the direction's closing line at `debug` through the connection's `ConnLog`,
  rendered by `DirectionClosed` (`- client -> server closed (client finished
  sending)`) — the line that replaced logged-stream's shutdown and drop records (see
  [Logging / de-duplication](#logging--de-duplication-detail-intentional)). The
  vocabulary is plain `pub(crate)` data — `Peer`, `Direction`, `RelayEnd`, `Ending`,
  `CloseReason`, `Summary`, `ByteCount`, `DirectionClosed` — which is why the module is
  `pub(crate) mod stats` (on the `logging` precedent): `tests::close_summary`
  renders both lines and checks the attribution rule without sockets.
  `Direction::ending` is that rule — end-of-stream and read errors are charged to the
  direction's sender, write errors to its receiver, so both operations on one socket
  name the same side. `ConnStats::close_reason` picks the reason: a recorded
  `Teardown` wins; else, if both directions finished, the first ending — unless that
  was a clean finish and the second direction then failed, in which case the error
  is reported with the finish as its `after`; else the task was dropped mid-relay,
  `Interrupted`. A reason that overrides an earlier ending keeps it as its `after`
  (`idle timeout after client finished sending`, `server-side error: connection reset
  after client finished sending`), so a side that failed, or one that finished
  first, is never hidden.
- [`src/conn/idle.rs`](src/conn/idle.rs) — the whole-connection idle timeout
  mechanism (private `mod idle`, nothing here is needed crate-wide): `ActivityClock`,
  a lock-free clock both relay directions bump on activity, plus `wait_until_idle`, a
  watchdog that resolves once both directions have been silent for `--timeout`. The
  clock is created and raced in `incoming_connection_handle`, one module up; the
  `Relaxed`-ordering rationale on the struct depends on that composition
  (`join!`/`select!`, never `tokio::spawn`), so both files carry a pointer at the
  other — keep them in sync.
- [`src/tests/`](src/tests) — in-crate integration tests, compiled only under
  `#[cfg(test)]`; a directory module like `conn`. [`tests/mod.rs`](src/tests/mod.rs)
  is just its root (a doc header plus the `mod` declarations); the tests themselves
  live in submodules grouped by the behavior they cover — `relay`, `teardown`, `errors`,
  `real_protocols`, `idle_timeout`, `accept_loop`, `hostname`, `cli_args`,
  `conn_ids`, `close_summary`, `formatting` and `shutdown` —
  alongside two scaffolding-only modules, `helpers` (the shared constants, echo
  servers, proxy spawners, the `dead_remote` stand-in for a destination that is down,
  and client assertions) and `log_capture` (the capturing `log` sink used to assert
  on what the proxy logged, and `dump`, which lists it numbered, one line each, in a
  failure message). Because `mod tests;` in `main.rs` is already gated, the
  submodules need no `#[cfg(test)]` of their own. See [Testing](#testing).
- [`scripts/integration_test.py`](scripts/integration_test.py) — a black-box
  integration test that drives the **compiled binary** end to end (lives outside
  `src/` and is not part of the published crate). See [Testing](#testing).
- [`scripts/peer.py`](scripts/peer.py) — the manual-testing peers: a scriptable
  TCP **server** (the destination) and **client** to run in separate terminals
  around the proxy, plus a `RECIPES` table of ready-made three-terminal scenarios
  (`peer.py recipes`). Standard library only, like the black-box test, which
  imports it to run the deterministic recipes; not part of the published crate.
  See [Manual testing](#manual-testing).

## How a proxied connection works

`incoming_connection_handle` does the following per accepted client:

1. Wraps the accepted client socket in a `logged_stream::LoggedStream` (the
   **client stream**) and `tokio::io::split`s it into read/write halves.
2. Connects a fresh `TcpStream` to `arguments.remote_addr` (the destination) via
   `connect_to_target`. When the remote is a `hostname:port`, the name is resolved
   via DNS at this point (once per connection); a literal `IP:port` is dialed
   directly with no lookup. If resolution or the connect fails it logs the error and
   **returns** (no panic); dropping the client halves closes the already-accepted
   client connection cleanly. On success — for a hostname target — it logs the
   resolved peer address, then wraps the stream in another `LoggedStream` (the
   **server stream**) and splits it. Both `LoggedStream`s' console loggers carry the
   connection's `[#N] ` prefix, and the per-connection lifecycle lines (accept,
   connect failure, `Connected to destination`, idle close, close summary) start
   with the same tag. (The code names the two streams after the peers they face,
   like the close summary does; "destination" survives only in user-facing text
   about the `--remote-addr` target, such as those log lines.)
3. Relays both directions concurrently with `tokio::join!` over two `relay`
   futures (one connection task, not two spawned per-direction tasks), running
   each direction to completion:
   - **server → client**: copies bytes from the server stream to the client stream.
   - **client → server**: copies bytes from the client stream to the server stream.
   Each `relay` ends at end-of-stream (a `0`-length read) or on a read/write error,
   logs one `- <direction> closed (<why>)` line at `debug` (e.g. `- client -> server
   closed (client finished sending)`), then shuts down its writer to forward the
   close to that peer (a half-close). Because both directions run to completion
   independently (rather than one being cancelled when the other ends), data still
   in flight in the other direction is delivered before the connection closes.
4. When `--timeout` is set, a single **whole-connection idle timeout** runs
   alongside the relays via `tokio::select!`: both directions bump a shared
   `ActivityClock` on every chunk, and `wait_until_idle` tears the connection down
   once **both** directions have been silent for the timeout. Activity in either
   direction resets it, so an actively-transferring one-directional connection is
   never interrupted. With no `--timeout`, there is no idle timeout at all. The
   idle-close line names the client it closed (`Closing idle connection from
   <client> ...`), so it is self-correlating even without the `[#N]` tag.
5. When the connection ends — on *every* path: both relays finished, the idle
   timeout, a failed connect, or the runtime dropping the task at a shutdown signal
   (even one never polled) — its `ConnStats` record is dropped after everything else
   and logs the **close summary** at `info` (unless `--no-close-summary`):
   `[#N] Closed connection from <client> (<reason>): client -> server <N> B, server ->
   client <M> B in <S>.<mmm>s`. It is always the connection's last line, after the
   closing lines of the directions that finished. The counts are the bytes read from each side
   (`client -> server` equals the total of the `<` lines exactly; `server -> client`
   the `>` lines, plus at most one 2 KiB chunk read but never delivered when a write
   to the client failed or was cut short). Each is always printed exactly, and from
   1 KiB up followed by a readable size — one decimal, rounded half up, in the
   largest binary unit reached (`1143 B (1.1 KiB)`, `134217728 B (128.0 MiB)`),
   rendered by `stats::ByteCount` in integer arithmetic; the exact number stays
   first so it can still be compared with frames and the peers' counts. The
   duration runs from the accept, at millisecond resolution whatever `--precision`
   says. The reasons are `client
   finished sending first` / `server finished sending first`, `client-side error:
   <io::ErrorKind>` / `server-side error: <io::ErrorKind>`, `idle timeout`, `connect to
   destination failed` and `interrupted`. The idle timeout and `interrupted` take an
   optional `after <first ending>`, and so does an error that follows a clean finish
   in the other direction (`server-side error: connection reset after client finished
   sending`) — an error is never hidden behind a clean finish. Because `relay()`
   forwards an RST to the other peer as an ordinary close and the `!` error records
   read the same for either side, the summary is the only line that names the side
   that failed. "First" is the order
   the proxy observed; ties within one poll are arbitrary (a tie at the relays' very
   first poll names the client, because `tokio::join!` polls its first branch first).

### Logging / de-duplication detail (intentional)

Both directions of the conversation are logged on the **client stream**, whose
`EventKindFilter` keeps `Read`, `Write` and `Error` events: a read appears with a
`<` marker, a write with a `>` marker, an error with `!`. The **server stream**'s
`EventKindFilter` keeps only `Error` — it deliberately does **not** re-log
payload, because those bytes are the same ones already shown on the client side.
This avoids printing every byte twice. It is also what keeps the server stream
cheap: since logged-stream 0.9.0 a read or write is formatted only once its event
is accepted (or a filter asks for its record), so the server stream's payload,
rejected by kind, is never formatted at all — that alone doubled the proxy's
throughput.

The client stream's filter is level-aware on the same principle. Its payload is
logged at `PAYLOAD_LEVEL` (`debug`), so when nothing can log at that level
`client_stream_kinds` keeps only `Error` there too, and at `--level info` or above
no payload is formatted at all. The output is the same — `log` would have discarded
those records — but formatting is by far the proxy's most expensive work, so this
makes it about 70 times faster at `info` (about 8 → 590 MB/s in a local test). The
decision reads `log::max_level()`, never `--level`: a `RUST_LOG` module directive
(`logged_stream=debug`) can raise the effective level above `--level`, and the
payload must then still print — the black-box level test pins that. `max_level()`
can only overestimate (a directive for another module keeps the payload formatted,
then discarded), which costs speed, never output. It is read once per connection,
as its streams are built; nothing changes the level after startup.

logged-stream's `Shutdown` and `Drop` events are filtered out on **both** streams.
They came in two identical pairs per connection (`- Writer shutdown request.`,
`x Deallocated.`) that did not say which socket they belonged to, and logged-stream
cannot know why a writer was shut down — only `relay` knows that. So `relay` logs
one line per direction instead, through the connection's `ConnLog` at `debug`
(`- client -> server closed (client finished sending)`, rendered by
`stats::DirectionClosed`), and the close summary, logged after both sockets are
released, marks the end. The console sink is `ConsoleLogger` at `PAYLOAD_LEVEL`
(`debug`).

### Per-connection id tags

Every console line belonging to a connection starts with a `[#N] ` tag — the
id minted at accept. **Both** connections' `ConsoleLogger`s are built with
`.with_prefix("[#N] ")` (note the trailing space: logged-stream renders the prefix
verbatim immediately before the record-kind character, with no separator of its
own), and the per-connection lines the proxy logs itself through `ConnLog` — the
accept line, the connect-failure error, both `Connected to destination` variants,
the idle-close line, the per-direction closing lines and the close summary — carry
the same tag, so every line of a connection is attributable. Only listener-level
lines (bind, accept errors) are untagged. `--no-connection-ids` disables the tags:
the prefix becomes the empty string, which `ConsoleLogger` renders byte-for-byte
like no prefix, so the untagged output shape is reproduced exactly. The payload
records log at `PAYLOAD_LEVEL` (`debug`) and `Error` records at the `error` level, which
logged-stream escalates them to (prefix intact); the closing lines log at `debug`,
and the other lifecycle lines above at `info` (the connect failure at `error`).

### Error handling and shutdown

Runtime failures are handled gracefully rather than by panicking:

- **Remote that is the proxy itself** (`-r` is `-b`'s own address) — refused before
  anything is bound: `main` reports a clap usage error naming both addresses and
  exits with status `2`. See `remote_is_own_listener` in the `src/args.rs` notes
  above.
- **Bind failure** (e.g. the listen address is in use) — logged, and
  `initialize_tcp_listener` returns `Err`; `main` then exits with status `1`.
- **Destination connect or DNS-resolution failure** — logged (tagged with the
  connection's `[#N]` id); that one connection
  is dropped cleanly (closing the client), the listener keeps serving other clients.
  (A `hostname:port` remote is resolved per connection, so an unresolvable name is
  handled exactly like an unreachable address.) Its close summary reads `(connect to
  destination failed)`, with nothing relayed.
- **Per-connection relay errors** — end that direction and tear the connection
  down (see the relay description above); they never abort the process. The close
  summary names the side whose socket failed (`client-side error: ...`).
- **Shutdown signals** (Ctrl-C/SIGINT, SIGTERM and SIGHUP; on Windows Ctrl-C,
  Ctrl-Break and closing the console window) — the first stops the accept loop;
  in-flight connections are closed as the runtime shuts down — each logging an
  `(interrupted)` close summary after the `Received shutdown signal (<name>), stopping
  listener.` line — and the process exits `0`. No ports or connections are left behind
  after exit. SIGTERM and SIGHUP stay ignored when the proxy was started with them
  ignored (`nohup`); SIGINT is always handled. A **second request to stop** — SIGINT or
  SIGTERM (Ctrl-C or Ctrl-Break on Windows) at least 500 ms after the first signal;
  never a hang-up — exits at once (`shutdown::force_exit`), after a best-effort
  `Received a second shutdown signal (<name>), exiting immediately.` warning, with
  128 + the signal's number (`0xC000013A` on Windows); connections still open then get
  no summary. SIGKILL cannot be handled and prints nothing; SIGQUIT keeps its default
  action.
- **Failing to listen for the shutdown signals** — logged; `main` exits `1` before
  anything is bound (practically unreachable: the signal thread, or its runtime, would
  have to fail to start). Before the signal thread existed, a failed Ctrl-C
  registration stopped the listener and exited `0`.

(The `ConsoleLogger::new_unchecked(PAYLOAD_LEVEL.as_str())` calls take the name of
a `log::Level` constant, which always parses back, so they cannot panic at runtime.)

## Dependencies

- `tokio` (with `default-features = false` and only `io-util`, `macros`, `net`,
  `rt-multi-thread`, `signal`, `sync`, `time`) — async runtime, TCP, `timeout`, I/O
  traits, `Semaphore` (the connection cap), the shutdown-signal listeners
  (`signal::unix` / `signal::windows`, in `shutdown.rs`, plus `sync::oneshot` to hand
  the first signal across runtimes), and DNS
  resolution of a `hostname:port` remote (via `net`'s `ToSocketAddrs`, whose blocking
  `getaddrinfo` is offloaded to the `rt-multi-thread` pool — no extra feature needed).
- `clap` (`std`, `derive`) — CLI parsing.
- `env_logger` + `log` — logging frontend/facade.
- `bytes` — `BytesMut` relay buffers.
- `logged-stream` (`0.9.0`) — the companion crate (same author) that provides
  `LoggedStream`, the `BufferFormatter` implementations
  (`DecimalFormatter`, `LowercaseHexadecimalFormatter`,
  `UppercaseHexadecimalFormatter`, `BinaryFormatter`, `OctalFormatter`),
  `ConsoleLogger` (including the per-line prefix set via `with_prefix`, used for
  the per-connection `[#N]` id tags), `EventKindFilter`, and `EventKind`. (0.9.0
  renamed `RecordKind`, `RecordKindFilter` and `RecordFilter` to `EventKind`,
  `EventKindFilter` and `EventFilter` — a filter judges *events*, and only an
  accepted event becomes a *record* for the logger — and made formatting lazy.)
- `libc` (Unix only, under `[target.'cfg(unix)'.dependencies]`) — the read-only
  `sigaction` query behind `shutdown::is_ignored`, and the signal numbers of the forced
  exit status. It was already in the dependency graph through tokio, so it adds no
  crate to the build.

Dev-dependencies (test-only; not compiled into the published binary and irrelevant
to its users):

- `tokio-modbus` (`default-features = false`, `["tcp", "tcp-server"]`) — a real
  MODBUS TCP server + client for the real-protocol relay test.
- `tiny_http` — a small real HTTP/1.1 server for the real-protocol relay test.

## CLI options

```
-l, --level <LEVEL>                          [default: debug]  trace|debug|info|warn|error|off
-b, --bind-listener-addr <SOCKET_ADDR>       address to listen on (IP:port)
-r, --remote-addr <REMOTE_ADDR>              destination address (IP:port or hostname:port)
-t, --timeout <SECONDS>                      optional whole-connection idle timeout (1..=3153600000); waits indefinitely if omitted
-m, --max-connections <N>                    max connections handled concurrently [default: 512] (1..)
-w, --threads <N>                            async runtime worker threads [default: 4] (1..=1024)
-f, --formatting <FORMATTING>                [default: lowerhex]  decimal|lowerhex|upperhex|binary|octal
-s, --separator <STRING>                     byte separator in output [default: ":"]
-p, --precision <PRECISION>                  [default: seconds]  seconds|milliseconds|microseconds|nanoseconds
-n, --no-connection-ids                      disable the per-connection [#N] id tag on console output lines
-x, --no-close-summary                       disable the per-connection close summary line
```

`--bind-listener-addr` is parsed as `std::net::SocketAddr`, so it must be a literal
`IP:port` (a listener binds a concrete local interface, not a name). `--remote-addr`
accepts either a literal `IP:port` or a `hostname:port`; a hostname is resolved via
DNS lazily, each time a connection is opened (see the `TargetAddr` enum in
[`src/args.rs`](src/args.rs)). A literal `--remote-addr` that is the proxy's own
listening address is refused at startup (exit `2`; see `remote_is_own_listener`).

## Build / test / lint

These are the same commands CI runs, so they reproduce locally identically:

```sh
cargo build --all-targets                 # build bin + tests
cargo test                                # run the in-crate integration tests
cargo clippy --all-targets --all-features -- -D warnings   # --all-targets also lints src/tests
cargo fmt --check                         # rustfmt.toml: imports_granularity="Item", use_field_init_shorthand=true
RUSTDOCFLAGS="-D warnings" cargo doc --no-deps --all-features   # intra-doc links
cargo msrv find                           # verify MSRV (requires cargo-msrv)
```

## Definition of done for code changes

Any change that alters behavior, the CLI, or the architecture must, **in the same
change**, also do the following — this is the default expectation and does not
need to be requested each time:

- **Tests** — add or update coverage so the new behavior is exercised and
  regressions are caught: the in-crate tests in [`src/tests/`](src/tests) (add the
  test to the submodule matching its behavior, and any new shared helper to
  `helpers`) and/or the black-box
  [`scripts/integration_test.py`](scripts/integration_test.py). A change to the
  proxy's console output also updates the `expect`/`absent` lines of the affected
  recipes in [`scripts/peer.py`](scripts/peer.py) (and their `look` text).
- **Docs** — update this `CLAUDE.md` and [`README.md`](README.md) wherever they
  describe what changed (behavior, CLI options, architecture). Also keep
  [`CONTRIBUTING.md`](CONTRIBUTING.md) in sync when a change touches what it
  documents — the source-tree layout, the build/test/lint/run commands, the MSRV
  or edition, or the contribution workflow.
- **Changelog** — add a user-facing entry under `## Unreleased` in
  [`CHANGELOG.md`](CHANGELOG.md) (Keep a Changelog format) for anything worth
  mentioning to users.
- **Checks** — run the full set above (`build --all-targets`, `test`, `clippy`,
  `fmt --check`, `doc`) and keep it green. When the change touches `scripts/` or the
  proxy's console output, also run `python3 scripts/integration_test.py`: it is
  the only check that runs the Python peers.

## Testing

There are two layers of tests, both runnable locally and in CI.

### In-crate tests (`cargo test`)

Integration tests live **inside the crate** in the [`src/tests/`](src/tests) module
tree under `#[cfg(test)]`, rather than in a top-level `tests/` directory. This is a
deliberate choice: a `tests/` directory can only exercise a crate's public
**library** API, which would require adding a `lib` target and publishing a
library surface on docs.rs. Keeping the tests in-crate lets them call internal
(`pub(crate)`) functions directly while the package stays binary-only.

The suite is grouped into submodules by behavior ([`relay`](src/tests/relay.rs),
[`teardown`](src/tests/teardown.rs), [`errors`](src/tests/errors.rs),
[`real_protocols`](src/tests/real_protocols.rs),
[`idle_timeout`](src/tests/idle_timeout.rs),
[`accept_loop`](src/tests/accept_loop.rs), [`hostname`](src/tests/hostname.rs),
[`cli_args`](src/tests/cli_args.rs),
[`conn_ids`](src/tests/conn_ids.rs) — the per-connection `[#N]` id tags on the
lifecycle lines and the `--no-connection-ids` opt-out; the payload lines log at
`debug`, which the shared capture deliberately filters out, so their tags are
pinned by the black-box script instead —
[`close_summary`](src/tests/close_summary.rs) — the close summary and the
per-direction closing lines: their rendering (every reason, the byte counts'
readable sizes, each closing line) and the attribution rule as plain data, then one
real connection per way a connection can end, the counts across many chunks, the
runtime-drop (`interrupted`) path on every OS, and the `--no-close-summary` opt-out;
the closing lines log at `debug`, below the capture, so on a real connection they
are pinned by the black-box script —
[`formatting`](src/tests/formatting.rs) — the only module with no I/O at all: it
pins what each `--formatting` mode renders, where `--separator` is placed, and that
the client stream keeps its payload at exactly the levels that print it, `debug` and
`trace` (`client_stream_kinds`) —
and [`shutdown`](src/tests/shutdown.rs) — the shutdown signals' names and
forced-exit statuses as plain data (per platform, spelled out as literals; `None` for
the hang-ups, which never force an exit), and `serve_until_shutdown` stopping on a
`oneshot` standing in for the signal; no real signal is sent in-crate (listening would
capture it for the whole test process), so the signals themselves, the
ignored-at-startup rule, the same-request window and the forced exit are pinned by the
black-box script),
plus two scaffolding-only modules:
[`helpers`](src/tests/helpers.rs) and [`log_capture`](src/tests/log_capture.rs).
Conventions that keep the tree tidy:

- Add a test to the submodule matching the behavior it covers; keep items only that
  submodule uses local to it (the MODBUS `Service`, the `RESPONSE`/`BODY` consts).
- Anything shared across submodules goes in `helpers` (or `log_capture`) and is
  exported `pub(super)`. Helpers used by only one file stay private — an unused
  `pub(super)` item is a `dead_code` error under `-D warnings`, which is the
  mechanism that flags an orphaned helper, so don't silence it with `allow`. This
  tree is only reached with `--all-targets` (the bin target is compiled without
  `cfg(test)`), so it is the CI clippy job's `--all-targets` that enforces the rule
  — plain `cargo clippy` passes an orphaned helper silently.
- Submodules take no `#[cfg(test)]`; the single gate on `mod tests;` in `main.rs`
  covers the whole tree. Never name a submodule `tests` (`clippy::module_inception`).
- Tests are reported with their module path (`tests::relay::relays_payload_through_remote`),
  so `cargo test tests::relay` runs one group.
- `cargo test` runs the whole tree in **one process** with tests in parallel, so any
  assertion on captured log output must key off that test's own unique ephemeral
  address rather than the contents of the shared buffer.
- A line that trails what the client can observe — the close summary is logged only
  after the proxy has passed the close on to both peers — is awaited with
  `log_capture::wait_for_line` (a bounded poll), never read once. Spell out the whole
  expected line up to its variable tail (the duration) in the awaited prefix: a
  closed client's port can be reused by a later test's client, and a loose prefix
  could then match that test's stale line. The one exception is an error's kind
  (`connection reset`): which `io::ErrorKind` an OS reports can differ between
  platforms, so a test that expects an error waits for the line up to the side of
  the error (`(server-side error: `) and then checks the rest of it.

They are fully self-contained and portable:

- Most tests spin up their own minimal **echo server** (and, where needed, a fake
  remote) written with plain Tokio — no external tools. Two tests additionally
  prove the proxy relays **real protocol traffic** (its actual use case): a real
  MODBUS TCP exchange via the `tokio-modbus` server + client, and a real HTTP/1.1
  exchange via a `tiny_http` server (these are the only dev-dependencies). The
  proxy itself never parses these protocols — it is a transparent byte relay — so
  these are realism/use-case tests rather than new code coverage.
- The echo server, the proxy listener, and any fake remote bind to `127.0.0.1:0`,
  letting the OS assign ephemeral ports — so parallel test/CI jobs never collide
  and there are no hardcoded ports. Always use the literal `127.0.0.1` (not
  `localhost`, which can resolve to IPv6 on Windows).
- A destination that must be down comes from `helpers::dead_remote()`, kept for the
  whole test (`let dead = dead_remote().await;`, then `dead.addr`). Never bind a port,
  read it and release it: the OS can hand a released port straight to the next bind,
  and when that was the proxy's own listener it dialed itself until all 512 connection
  slots were taken (it failed CI on Linux and Windows). Nor hold the port with a socket
  that is only bound: macOS silently drops a connection attempt to a port that is bound
  but not listening (XNU matches it as a closed socket and drops, with no reset), so
  the connect would hang instead of being refused. `dead_remote` parks a loopback
  connection from an explicitly bound socket (no `SO_REUSEADDR`) to a listener of its
  own: the port refuses connections on every OS, no other bind or connect is handed it,
  and the parked socket closes with a reset (`set_zero_linger`), so nothing is left in
  TIME_WAIT. `errors::dead_remote_refuses_connections` pins that a connect is refused,
  and promptly. Don't assert that binding the port fails: on macOS an explicit
  `SO_REUSEADDR` bind (tokio's listeners set it) may share a port held by a connected
  socket. Ephemeral binds, the only kind the tests make, never get it.
- All network I/O is wrapped in `tokio::time::timeout`, so tests fail fast
  instead of hanging and avoid `sleep`-based flakiness. Per-connection cleanup is
  automatic, so tests do not need to stop the proxy explicitly; the accept loop is
  cancelled when the test runtime is dropped.
- They run via `cargo test`, identically on the developer machine and in CI
  (ubuntu/macos/windows × stable/beta/nightly).

### Black-box binary test (`scripts/integration_test.py`)

[`scripts/integration_test.py`](scripts/integration_test.py) exercises the
**compiled binary** end to end — something the in-crate tests cannot do. It starts
an echo server, runs the proxy binary between a client and that echo server, and
covers several cases:

- **relay + logging** — bytes are relayed both ways **and** the proxy prints the
  payload to the console in the requested format. One case per `--formatting`
  value (`lowerhex`, `upperhex`, `decimal`, `octal`, `binary`), since printing the
  payload is the whole point of the tool. Each case relays **all 256 byte values**
  and compares the logged tokens (as text, so a lost zero-padding fails) with the
  expected rendering, joined across lines because one payload may span reads. That
  is what pins the `RENDERINGS` table on the binary, which the peers' own
  renderings are then checked against.
- **direction markers + no double logging** — against a remote whose reply differs
  from the request (an echo server cannot distinguish the directions), `<` marks
  the client's bytes and `>` the remote's, the markers are not swapped, and each
  payload is logged **exactly once** — pinning the deliberate `EventKindFilter`
  on the server stream that stops every byte being printed twice. Also pins
  that both payload directions carry the same `[#N]` connection-id tag.
- **per-connection ids** — with two clients held open concurrently, each
  connection's lines carry its own distinct `[#N]` tag (accept line, payload
  lines, and **exactly one** tagged closing line per direction), correlated
  through each client's own local port, while logged-stream's shutdown and drop
  records (`Writer shutdown request.`, `Deallocated.`) stay silent; and
  `--no-connection-ids` removes the tags entirely while the output otherwise stays
  intact. Ids are extracted by regex, never hardcoded: the script's
  listener-readiness probe is itself an accepted connection, so the data
  connection is never simply `#1`. The wait for the connections' ends is a bounded
  poll over a stdout-drain thread, not a fixed sleep (the summaries are logged only
  after the handlers observe both EOFs, and the final `terminate()` would interrupt a
  connection still open — on Windows it kills the proxy outright, discarding unwritten
  lines). Each
  connection also has **exactly one** close summary, with its own counts (the two
  payloads differ in length), and `--no-connection-ids` leaves the summary untagged.
  (The server stream's own `[#N]` prefix, now visible only on its `!` error
  records, is pinned by the `server-rst` peer recipe below.)
- **no close summary** — `--no-close-summary` removes the summary (checked once the
  connection's last closing line, which the summary would follow at once, is out)
  while the payload, accept and closing lines still print.
- **level filtering** — the payload appears at `--level debug` and is suppressed at
  `--level info`, while the `INFO` lifecycle lines — the close summary included —
  still print (so the absence cannot pass vacuously). It also appears at `--level
  trace`, and at `--level info` with `RUST_LOG=logged_stream=debug` — pinning that the
  level-aware client filter reads the level logging really enables
  (`log::max_level()`), not `--level`. `RUST_LOG` is set only for that run, so one
  exported by whoever runs the script cannot skew the case.
- **hostname remote** — relays through a `localhost:<port>` remote (DNS-resolved)
  and logs the tagged resolved-destination INFO line.
- **real HTTP** — a real request/response (stdlib `http.server` + `urllib`) is
  relayed through the proxy.
- **real MODBUS** — a real MODBUS TCP read-holding-registers exchange (frames
  hand-built with `struct`) is relayed, and the proxy is checked to have logged
  the request frame in hex.
- **unreachable remote** — with the remote down (a port held by `dead_port()`, the
  script's counterpart of `helpers::dead_remote`; `free_port()` is never used for a
  destination the proxy dials), the proxy logs the failure (tagged with the
  connection's id) and a `(connect to destination failed)` close summary, closes the
  client cleanly, keeps serving, and does not print a panic.
- **unresolvable remote** — a hostname that never resolves (`.invalid`) is
  handled like an unreachable address: the tagged failure and the close summary are
  logged, the client closed, the proxy keeps serving.
- **bind failure** — binding an in-use address exits non-zero without panicking.
- **self target** — `-r` equal to `-b` is refused as a clap usage error (exit `2`,
  `points at the proxy itself`) before the proxy serves anything. Which addresses
  count is pinned in-crate (`tests::cli_args`); this case pins that `main` acts on it.
- **threads** — the proxy serves with a non-default `--threads` count and
  rejects `0`.
- **manual-testing peers** — the byte renderings of [`scripts/peer.py`](scripts/peer.py)
  match the `RENDERINGS` that the relay + logging cases check against the binary,
  for all 256 byte values; `Conn.shut()` prints `- FIN sent` before it shuts the
  socket down (checked directly, on a socket pair, since a real run would show the
  wrong order only rarely); and every recipe still parses and prints. Each `ci`
  recipe runs end to end:
  - the peer server, the proxy and the peer client start on ephemeral ports, in
    that order;
  - the server and the proxy are each awaited through their ready line (no probe
    connection), then the client runs to completion;
  - the recipe's `expect`/`absent` lines are asserted per terminal, along with
    clean peer exits, the client being the proxy's `[#1]` and only connection, and
    the close summary being that connection's last line (the ordered `expect`
    needles alone would let a stray line after it pass);
  - `client-rst` and its mirror `server-rst` pin that an error on either socket is
    tagged and named by side in the closing line and the summary — and, since the
    server stream now logs nothing but its `!` errors, `server-rst`'s
    `[#1] ! Error during async read` needle is what pins that stream's prefix.

  See [Manual testing](#manual-testing).
- **shutdown signals** — SIGINT, SIGTERM and SIGHUP on POSIX, and Ctrl-Break on
  Windows, each shut the proxy down with exit code `0` (`check_clean_shutdown`). A
  client held open mid-conversation gets an `(interrupted)` close summary with its
  counts, after the one shutdown line, which names the signal, with no forced exit, and
  the ids of the `Incoming connection` and `Closed connection` lines match one to one
  (the readiness probe included). Two pairs sent back to back must also be one clean
  shutdown: SIGTERM+SIGHUP (systemd's `SendSIGHUP=yes`; a hang-up never forces) and
  SIGINT+SIGTERM (within the 500 ms same-request window); their line may name either
  signal. Here the clean exit races the pair's second signal and can come first,
  hiding a forced exit (locally, a build without the window still passed 2 runs in
  100), so the window itself is pinned by the **second signal** case below. Each
  POSIX case starts the proxy with the signals it sends at `SIG_DFL`
  (`signal_dispositions`), so a runner started under `nohup` cannot hand its ignored
  SIGHUP down to the proxy. Ctrl-Break is the one console event a test can send to a
  single process: the proxy is started with `CREATE_NEW_PROCESS_GROUP` (such a
  process never gets Ctrl-C at all), and `send_ctrl_break` skips the case if the event
  cannot be sent while the proxy runs (no console). Closing the console window, and
  closing the terminal of a foreground proxy (two SIGHUPs, needs a pty and an
  interactive shell), are tested by hand.
- **ignored signals** (POSIX) — a proxy started with SIGTERM and SIGHUP ignored (as
  `nohup` does for SIGHUP; the script ignores them only while it spawns the proxy,
  since a child inherits ignored signals across exec) keeps serving a new client after
  both, and SIGINT is then the only shutdown signal it reports. A proxy that listened
  regardless fails here with a reset or a forced exit.
- **second signal** — the proxy's output pipe is left unread until it is full, so the
  clean shutdown after the first request cannot finish (any log write blocks): the
  proxy can end only by a forced exit, which no clean exit can then hide. On POSIX the
  first request is SIGINT and SIGTERM sent back to back, and the SIGTERM, within
  500 ms of the SIGINT, must not end it (the same-request window, pinned
  deterministically here). A SIGHUP a second later must not either (a hang-up never
  forces an exit); a second SIGINT a second after that must end it at once, with
  status `130`. On Windows a second Ctrl-Break a second after the first must end it
  with `0xC000013A` (process group and skip as in the Ctrl-Break case). The window is
  checked on POSIX only: two events of one kind sent back to back may reach the proxy
  as one (as two SIGINTs may), and Ctrl-Break is the only event a test can send on
  Windows. The relay's stall is detected by the client making no progress for a second
  in either direction: it can stall before anything is echoed, since both directions
  are one task, which the first blocked log write stops. The proxy's output is read
  once, after it has exited.

It uses only the Python standard library (no `pip` packages), so it runs the same
on Linux/macOS/Windows. Run it manually with:

```sh
python3 scripts/integration_test.py
```

By default it builds the debug binary first; set `LOGGED_TCP_PROXY_BIN` to a
prebuilt binary to skip the build. In CI it runs as the dedicated `integration`
job.

Its stdout is line-buffered even when piped, so the CI log shows each result as it
happens (block-buffered, all of them appeared at exit with one timestamp, after
cargo's output, and a killed job would lose them). A failing case dumps the output
it captured — the proxy's, or each terminal's for a peer recipe — under a header
that repeats the failure, then ends with the `FAIL:` line. When two adjacent
`expect` needles of a recipe came out swapped, the failure says so: `the client did
not print '= EOF' after '- FIN sent' (only before it)`.

## Manual testing

[`scripts/peer.py`](scripts/peer.py) is the peer server (`127.0.0.1:20582`, the
proxy's `-r`) and client (`127.0.0.1:20502`, the proxy's `-b`) to run in separate
terminals around `cargo run -- -b 127.0.0.1:20502 -r 127.0.0.1:20582 -p
milliseconds`. [CONTRIBUTING.md](CONTRIBUTING.md#manual-testing) is the user guide.
Invariants to keep when editing it:

- **The proxy's output shape.**
  - `<`/`>` keep the proxy's meaning in every terminal (client → server / server →
    client), never "sent"/"received".
  - Payloads render exactly like the proxy's `-f`/`-s`. The black-box test checks
    every byte value against the renderings it pins on the binary.
  - After a clean close, the peers' closing line, `x closed: sent N B, received M B`,
    reconciles with the proxy's close summary (`client -> server` is the client's
    `sent` and the server's `received`); the `directions` and `server-close` recipes
    pin both sides, so a change to either count must keep them agreeing. (After a
    failure they can differ: with the destination down, the client's `sent 6 B`
    never reaches the proxy's `client -> server 0 B`.)
- **No probe connections.** The client retries only a *refused* connect, so the
  first client is the proxy's `[#1]`.
- **No accidental RSTs.** The default ending sends FIN and waits for the other
  side's FIN before closing; only `rst` resets. The reader thread polls with
  `select()` and is stopped before any close, because closing a socket under a
  blocked `recv()` can delay its FIN/RST.
- **Log before acting.** A peer prints the line for what it does — a payload line,
  `- FIN sent`, its closing `x` line — before the call that does it. Whatever that
  call causes, such as the other side's reply or its FIN coming back as this side's
  `= EOF` (printed by the reader thread), can then never come out above it, and the
  recipes' ordered `expect` needles rely on that. If the call then fails, the `!`
  line after it says so (`shutdown failed, so no FIN was sent: ...`), so a printed
  line is never left as a false claim. `- FIN sent` used to be printed after
  `shutdown()`, and once an `= EOF` overtook it on a Windows runner; the black-box
  test now checks `Conn.shut()`'s order directly.
- **Recipes are data.** `RECIPES` is what `peer.py recipes` prints. Set
  `ci: True` only for scenarios whose output is deterministic on every OS.

## Continuous integration

[`.github/workflows/check.yml`](.github/workflows/check.yml) runs on push to
`master`, on PRs, and via manual dispatch:

- **clippy** — `cargo clippy --all-targets --all-features -- -D warnings` on stable,
  beta, nightly. `--all-targets` is what puts the `#[cfg(test)]` module tree under
  the lint: without it clippy checks only the bin target, which is compiled without
  `cfg(test)`, so nothing in [`src/tests/`](src/tests) — the majority of the crate's
  lines — would be seen by the only job that denies warnings.
- **fmt** — `cargo fmt --check`.
- **docs** — `cargo doc --no-deps --all-features` with `RUSTDOCFLAGS: -D warnings` on
  ubuntu/stable. The crate is binary-only, so this publishes nothing; it exists to
  fail the build on broken intra-doc links, which no other job can catch (an
  unresolved link is a rustdoc warning, not a compile error). For a binary target
  cargo documents private items too, so every doc comment is checked — but rustdoc
  documents the crate *without* `cfg(test)`, so a doc link into `crate::tests::*` can
  never resolve: refer to test items in plain backticks, as `CONN_TAG_OPEN` (in
  [`conn/logging.rs`](src/conn/logging.rs)) does.
- **build_and_test** — `cargo build --all-targets` then `cargo test` on
  ubuntu/macos/windows × stable/beta/nightly.
- **integration** — builds the binary and runs the black-box
  [`scripts/integration_test.py`](scripts/integration_test.py), including the
  manual-testing peers' `ci` recipes, on ubuntu/macos/windows (on Windows the shutdown
  and second-signal cases send Ctrl-Break instead, and the POSIX-only ignored-signals
  case is skipped).
- **coverage** — `cargo llvm-cov` (source-based LLVM coverage, stable toolchain +
  the `llvm-tools` component) on ubuntu, printing a per-file summary to the job
  summary. It always passes `--ignore-filename-regex 'src/tests'`: the tests are
  in-crate, so they get instrumented alongside the real code and would otherwise
  dominate the result while being covered tautologically. It measures the in-crate
  tests only, so `main()` — reached only by the black-box script — counts as
  uncovered. Reported, never gated (no `--fail-under`).
- **msrv** — `cargo msrv find` to verify the minimal supported Rust version.

Every matrix (clippy, fmt, build_and_test, integration) sets `fail-fast: false`. With
GitHub's default, one failing job (a flaky test, say) cancelled the rest of its
matrix, so a re-run had to repeat all of them; now the others finish, their results
still count, and "Re-run failed jobs" repeats only the one that failed.

Other workflows are housekeeping: `labeler.yml` (PR labels) and
`prs-cache-clean.yml` (cache cleanup). Dependency updates are automated by
Dependabot (`.github/dependabot.yml`).

## Conventions

- Formatting is enforced by `rustfmt` with [`rustfmt.toml`](rustfmt.toml):
  one import per line (`imports_granularity = "Item"`) and field-init shorthand
  (`use_field_init_shorthand = true`). Run `cargo fmt` before committing.
- Non-Rust files are formatted with Prettier (`.prettierrc`).
- The crate's only `unsafe` is the read-only `sigaction` query in
  `shutdown::is_ignored` (Unix). Prefer a safe API; any new `unsafe` block stays as
  small and carries a `// SAFETY:` comment saying why it is sound.
- Code that differs per platform is `#[cfg(unix)]` / `#[cfg(windows)]`, and CI's
  clippy job lints Linux only. To lint the Windows side locally:
  `cargo clippy --all-targets --all-features --target x86_64-pc-windows-msvc -- -D warnings`
  (needs `rustup target add x86_64-pc-windows-msvc`; nothing is linked, so no Windows
  toolchain is involved).
- Keep the binary-only shape: prefer `pub(crate)` for internals that tests need,
  rather than introducing a public `lib` target. Inside a directory module, prefer
  `pub(super)` for internals only the parent needs (see `src/conn/`), so the
  widening stops at that subtree instead of reaching the whole crate.
- Module layout: a module with submodules is a directory rooted at `mod.rs`
  (`src/conn/mod.rs`, `src/tests/mod.rs`) — never a `foo.rs` beside a `foo/` — and
  leaf modules stay plain files (`args.rs`, `conn/idle.rs`). `mod` declarations
  therefore live only in root files: `main.rs` for the crate's top-level modules, a
  directory's `mod.rs` for its children. The opt-in
  `cargo clippy --all-targets -- -W clippy::self_named_module_files` (not enabled in
  CI) flags any `foo.rs` + `foo/` pair.
- The coverage job's `--ignore-filename-regex 'src/tests'` is an unanchored
  substring match on the path. It covers `src/tests/*` only — a per-module test file
  such as `src/conn/tests.rs` would **not** match and would silently be counted as
  source. Keep tests in `src/tests/`.
