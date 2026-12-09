# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## v0.5.0 (08.12.2026)

### Added

- The proxy now shuts down cleanly on SIGTERM, which `kill`, `docker stop`, `systemctl stop` and Kubernetes send to stop a program, and on SIGHUP, which it gets when its terminal is closed: it stops accepting connections, logs an `(interrupted)` close summary for every connection still open, and exits with status `0`, as it already did on Ctrl-C. Until now both signals ended it at once, without any summaries (a shell showed status 143 or 129), and in a container where the proxy is the main process, `docker stop` had no effect at all until Docker killed the proxy 10 seconds later (status 137). SIGTERM and SIGHUP stay ignored when the proxy is started with them ignored, so `nohup` still keeps it running after its terminal is closed. On Windows, Ctrl-Break and closing the console window now shut it down cleanly too.
- Pressing Ctrl-C again while the proxy is shutting down now makes it exit at once, and so does a second SIGTERM or, on Windows, a second Ctrl-Break. The exit status is the one a shell shows for a program that the signal ended: 128 + the signal's number (130 for Ctrl-C, 143 for SIGTERM), or `0xC000013A` on Windows. The connections still open at that point get no close summary. A hang-up (SIGHUP, or the console window closing) never counts as asking again, since closing a terminal can send it twice, and neither does a signal that arrives within half a second of the first one. Until now a second Ctrl-C was ignored on Unix, so a shutdown that hung, for example on a DNS lookup that never got an answer or on output that nobody was reading, had to be ended by killing the proxy.
- The proxy now refuses to start when `--remote-addr` is its own listening address, the same `IP:port` as `--bind-listener-addr`. Such a proxy used to send every connection straight back into itself, over and over, until `--max-connections` connections were open, and then stop accepting new ones. It now exits at once with a usage error (status `2`) that names both addresses. The same port on another host, such as `-b 0.0.0.0:502 -r 10.0.0.7:502`, is not affected. A hostname is not checked, since it is resolved only when a connection is opened, and neither is a proxy listening on `0.0.0.0` or `::`: whether a loopback address on its port leads back to it depends on the system.

### Changed

- The proxy relays data about twice as fast while it prints the payload (the default `--level debug`). The bytes exchanged with the server were formatted for logging and then thrown away, because the same bytes are already shown on the client's side; logged-stream 0.9.0 no longer formats data that is not going to be logged. In a local test, 32 MiB went through at about 8 MB/s instead of 4.3 MB/s.
- With `--level info` or higher, where the payload is not printed, the proxy now relays data over a hundred times faster: until now it still formatted the payload for logging at those levels, only to throw it away. In a local test it relayed about 590 MB/s instead of 4.2 MB/s. The output is unchanged.
- The shutdown line now names the signal that stopped the proxy, for example `Received shutdown signal (SIGTERM), stopping listener.` instead of `Received shutdown signal, stopping listener.`

### Fixed

- `scripts/peer.py` now prints `- FIN sent` before telling the other side it has finished sending, not after, so the other side's answer can no longer appear above that line. The wrong order could make the black-box test (`scripts/integration_test.py`) fail; it happened once, on a Windows runner. When its output is piped, as in CI, that test now also prints each result as soon as it is known instead of all at the end, and when two expected lines come out swapped, its failure message says so. Both scripts are repository tooling, not part of the published crate.
- The test suite could fail at random; it happened twice in CI, on Linux and on Windows. Tests that need a destination with nothing listening picked a free port and released it, and the operating system could hand that port straight to the proxy's own listener, which then connected to itself until its connection limit was reached. Those tests now keep the port reserved while they run and free it the moment they end, and a failing test now lists the captured log line by line, numbered, instead of as one long line. This affects the tests only, not the proxy.

### Dependencies

- Updated `logged-stream` from 0.8.0 to 0.9.0
- Updated `tokio` from 1.53.2 to 1.54.1
- Updated `log` from 0.4.34 to 0.4.35
- Updated `clap` from 4.6.7 to 4.6.10
- Updated `bytes` from 1.12.1 to 1.12.2
- Updated `env_logger` from 0.11.11 to 0.11.12

## v0.4.0 (22.10.2026)

### Added

- Every proxied connection now ends with a one-line summary, for example `[#1] Closed connection from 127.0.0.1:50512 (client finished sending first): client -> server 6 B, server -> client 10 B in 0.012s`. It shows how many bytes went in each direction (from 1 KiB up with a readable size too, e.g. `1143 B (1.1 KiB)`), how long the connection was open, and why it closed: which side finished sending first, an error and the side it happened on (e.g. `client-side error: connection reset`), the idle timeout, a failed connection to the destination, or `interrupted` when the proxy was stopped with Ctrl-C. The summary is logged at the `info` level, so it stays visible with `--level info`, which hides the payload.
- Added a `--no-close-summary` (`-x`) flag that turns the close summary off.
- Added `scripts/peer.py`, a scriptable TCP client and server (standard-library Python) for manually testing the proxy from a clone of the repository. They log their traffic in the proxy's own format, and `python3 scripts/peer.py recipes` lists ready-made three-terminal scenarios. The interactive client repeats traffic with `/loop [COUNT] [STEP ...]` (Ctrl-C stops the loop, not the client) and sends random payloads with the `rand:16` step. This is repository tooling only, not part of the published crate.

### Changed

- At the `debug` level, a connection's end is now easier to read: each direction logs one line saying which way it closed and why, e.g. `[#1] - client -> server closed (client finished sending)`. These lines replace the two identical `- Writer shutdown request.` lines and two `x Deallocated.` lines that were printed for every connection before.

### Documentation

- The README's quickstart now points to the manual-testing guide in CONTRIBUTING, which shows how to run `scripts/peer.py` as the client and server around the proxy when working from a clone of the repository.
- CONTRIBUTING's `cargo run` examples now use the README's ports (listening on 20502, forwarding to 20582) instead of 9000/9100 and 8000/8080. The decimal-formatting example no longer passes `--level info`, which hid the payload it was meant to show.

### Dependencies

- Updated `log` from 0.4.33 to 0.4.34
- Updated `logged-stream` from 0.7.0 to 0.8.0
- Updated `clap` from 4.6.6 to 4.6.7
- Updated `tokio` from 1.53.1 to 1.53.2

## v0.3.0 (31.08.2026)

### Added

- Added a `--threads` (`-w`) option (default 4, range 1..=1024) that controls how many worker threads the async runtime uses. The count was previously fixed at 4 at compile time; raising it lets the proxy use more cores under heavy concurrent load.
- `--remote-addr` now accepts a `hostname:port` (resolved via DNS) in addition to a literal `IP:port`, so you can point the proxy at a named service without looking up its address first. The hostname is resolved lazily each time a connection is opened, so DNS changes and failover are picked up between connections, and — for a hostname target — the resolved destination address is logged on connect; a literal `IP:port` is still connected to directly with no lookup. An unresolvable name is handled like an unreachable address (logged, that client closed, the proxy keeps serving). `--bind-listener-addr` continues to require a literal address.
- Every console line belonging to a proxied connection is now tagged with a per-connection id (`[#1]`, `[#2]`, ...), assigned in accept order: the `Incoming connection` line, the relayed-payload lines, the stream shutdown/close/error records, the destination connect-failure and `Connected to destination` lines, and the idle-close line. This makes the interleaved output of concurrently proxied connections attributable to the right connection. Note this changes the shape of existing output — payload lines now read `[ts DEBUG] [#1] < ...` instead of `[ts DEBUG] < ...`; listener-level lines (bind, accept errors) carry no id. A new `--no-connection-ids` (`-n`) flag disables the tags and restores the untagged line shapes (except the idle-close line, which now always names the client — see Changed), e.g. when only a single connection is proxied and the tags add nothing.

### Changed

- The idle-close line now names the client whose connection was closed (`Closing idle connection from <client> after <N>s of inactivity`), so it identifies the connection even with `--no-connection-ids`.
- Updated the `--help` output template to include author information and repository link.

### Documentation

- Expanded the README with a purpose-first description, a features list, a runnable quickstart, and a guide to reading the console output (including what the `<` and `>` markers mean). Also documented that the relayed payload is logged at the `debug` level, so raising `--level` above `debug` hides it.
- Fixed grammar in the user-facing CLI help text and crate description: corrected "binded" to "bound" in the `--bind-listener-addr` help, dropped a stray trailing comma from the `--formatting` help, and reworded the summary line (the `about`/`--help` header, also shown as the crates.io description) for clarity. The README `--help` block and installation prose were updated to match.
- Reformatted the README Options section from a raw `--help` dump into a scannable table (option, description, default, possible values), which also surfaces the accepted numeric ranges that `--help` does not print (`--timeout` `1..=3153600000`, `--max-connections` `1..`, `--threads` `1..=1024`).

### Dependencies

- Updated `log` from 0.4.32 to 0.4.33
- Updated `bytes` from 1.11.1 to 1.12.1
- Updated `env_logger` from 0.11.10 to 0.11.11
- Updated `clap` from 4.6.1 to 4.6.6
- Updated `tokio` from 1.52.3 to 1.53.1
- Updated `logged-stream` from 0.6.0 to 0.7.0

## v0.2.0 (23.06.2026)

### Added

- Added a `--max-connections` option (default 512) that bounds how many connections are proxied concurrently; once the limit is reached, further incoming connections wait until a slot frees instead of being spawned without limit.
- The proxy now shuts down gracefully on Ctrl-C (SIGINT): it stops accepting connections, closes in-flight connections, and exits cleanly with status `0`.
- Added an integration test suite — in-crate relay tests (`src/tests.rs`) and a black-box test of the compiled binary (`scripts/integration_test.py`) — covering data relay, teardown, concurrency, error handling, Ctrl-C shutdown, and real HTTP/MODBUS exchanges.

### Changed

- The `--timeout` option is now opt-in and acts as a whole-connection idle timeout. By default the proxy applies no idle timeout — it relays until a peer closes the connection or the proxy is interrupted with Ctrl-C. When set, `--timeout <seconds>` closes the connection only after both directions have been idle for that long (activity in either direction resets the timer), so an active transfer is never interrupted. The value must be between 1 and 3153600000 seconds (about 100 years); out-of-range values are rejected at startup instead of being able to overflow the internal clock.
- Migrated the codebase to the Rust 2024 edition.
- Bumped MSRV from 1.70.0 to 1.85.1.
- Removed `lib.rs` and used modules directly in the binary to make the crate binary-only. This is intentional to prevent the crate from being used as a library and to clarify that it is only meant to be used as a command-line tool.
- Switched to the opt-in `include` property in `Cargo.toml` instead of the inclusive `exclude` property to prevent irrelevant files from being packaged.

### Fixed

- Fixed a defect where closing or half-closing a proxied connection could make the proxy spin at 100% CPU on one core; end-of-stream is now handled cleanly and the connection is torn down.
- A close on one side of a proxied connection is now forwarded to the other side (graceful shutdown), and each direction keeps relaying until it ends, so a response that is still arriving when the client finishes sending is no longer dropped.
- The proxy no longer panics and abruptly drops a client when it cannot reach the destination: the connect failure is logged, that client connection is closed cleanly, and the listener keeps serving other clients.
- The proxy no longer panics on a listener bind failure (for example when the address is already in use); it logs the error and exits with a non-zero status.
- The accept loop now backs off before retrying after an `accept()` error (an exponential delay from 10 ms up to 1 s, reset on success) instead of retrying immediately, so a persistent failure such as file-descriptor exhaustion can no longer spin the loop at 100% CPU or flood the log.

### Documentation

- Created security protocol document with instructions for reporting security vulnerabilities.
- Created basic contributing document with instructions for contributing to the project.
- Table of contents currently hidden by default.
- Restructured changelog for better match with [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format.
- Updated license badge to be clickable and link to the license file in the repository.
- Updated Rust version badge to be clickable.
- Added total lines count badge to the README file.
- Added COCOMO badge to the README file.
- Added crates.io downloads badge to the README file.
- Updated copyright year in license file to 2023-2026.
- Updated the README and CONTRIBUTING documents with the new MSRV and other relevant information.
- Created CLAUDE.md with codebase guidance for AI-assisted development.

### Dependencies

- Updated `tokio` from 1.32.0 to 1.52.3
- Updated `clap` from 4.4.6 to 4.6.1
- Updated `env_logger` from 0.10.0 to 0.11.10
- Updated `rustix` from 0.38.8 to 0.38.27
- Updated `logged-stream` from 0.3.4 to 0.6.0
- Updated `log` from 0.4.20 to 0.4.32
- Updated `mio` from 0.8.9 to 0.8.11
- Updated `bytes` from 1.5.0 to 1.11.1
- Updated `anstream` from 0.6.7 to 0.6.21
- Updated `slab` from 0.4.10 to 0.4.11

## v0.1.2 (08.10.2023)

### Added

- Added ability to provide custom bytes separator via command line argument `--separator`.
- Added ability to provide custom timestamp precision of console payload output via command line argument `--precision`.

### Changed

- Removed redundant module path and target from console output.
- Bump minimal supported rust version (MSRV) to 1.70.0.

### Dependencies

- Updated `bytes` from 1.4.0 to 1.5.0
- Updated `clap` from 4.2.5 to 4.4.6
- Updated `log` from 0.4.17 to 0.4.20
- Updated `logged-stream` from 0.2.5 to 0.3.4
- Updated `tokio` from 1.27.0 to 1.32.0
- Updated several indirect dependencies.

## v0.1.1 (08.05.2023)

- README improvements

## v0.1.0 (06.05.2023)

Initial release
