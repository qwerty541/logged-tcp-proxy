# logged-tcp-proxy <!-- omit in toc -->

[![Crates.io version][crates-version-badge]][crates-url]
[![Crates.io downloads][crates-downloads-badge]][crates-url]
[![Rust version][rust-version]][rust-url]
[![License][license-badge]][license-url]
[![Workflow Status][workflow-badge]][actions-url]
[![Lines count][sloc-badge]][scc-repo-url]
[![Cocomo][cocomo-badge]][scc-repo-url]

[crates-version-badge]: https://img.shields.io/crates/v/logged_tcp_proxy.svg
[crates-downloads-badge]: https://img.shields.io/crates/d/logged_tcp_proxy.svg
[crates-url]: https://crates.io/crates/logged_tcp_proxy
[license-badge]: https://img.shields.io/crates/l/logged_tcp_proxy.svg
[license-url]: https://github.com/qwerty541/logged-tcp-proxy/blob/master/LICENSE-MIT
[workflow-badge]: https://github.com/qwerty541/logged-tcp-proxy/workflows/check/badge.svg
[actions-url]: https://github.com/qwerty541/logged-tcp-proxy/actions
[rust-version]: https://img.shields.io/badge/rust-1.85.1%2B-lightgrey.svg?logo=rust
[rust-url]: https://blog.rust-lang.org/
[sloc-badge]: https://sloc.xyz/github/qwerty541/logged-tcp-proxy/?badge-bg-color=2081C2
[cocomo-badge]: https://sloc.xyz/github/qwerty541/logged-tcp-proxy/?badge-bg-color=2081C2&category=cocomo
[scc-repo-url]: https://github.com/boyter/scc

<details>
<summary>Table of contents</summary>

- [Description](#description)
- [Features](#features)
- [Installation](#installation)
  - [From crates.io (Recommended)](#from-cratesio-recommended)
  - [From git repository](#from-git-repository)
- [Quickstart](#quickstart)
- [Options](#options)
- [Example](#example)
- [Stopping the proxy](#stopping-the-proxy)
- [License](#license)
- [Contribution](#contribution)
</details>

## Description

`logged_tcp_proxy` is a small command-line TCP proxy for debugging binary protocols.
You place it between a client and a server: it listens on a local address, relays
bytes in both directions unchanged, and prints the raw payload of the conversation to
your console so you can see exactly what is being sent. In other words, it is a
transparent man-in-the-middle — point your client at the proxy's listen address
(`--bind-listener-addr`) instead of the real server, and set the real server as
`--remote-addr`.

It was originally written to debug MODBUS/TCP traffic, but it parses nothing and works
for any TCP protocol. Payload output can be formatted as hexadecimal (lowercase or
uppercase), decimal, octal, or binary, with a configurable byte separator.

## Features

- Transparent bidirectional TCP relay (man-in-the-middle) — parses nothing, forwards
  bytes unchanged, and preserves half-close so data still in flight in the other
  direction is delivered before the connection closes.
- Point `--remote-addr` at a literal `IP:port` or a `hostname:port` — a hostname is
  resolved via DNS each time a connection is opened (so DNS changes and failover are
  picked up), while `--bind-listener-addr` stays a literal address.
- Logs the payload in lowercase hex, uppercase hex, decimal, octal, or binary, with a
  configurable byte separator (`--separator`).
- Tags every console line belonging to a connection with a per-connection id
  (`[#1]`, `[#2]`, ...), so the interleaved output of concurrent connections can be
  told apart (disable with `--no-connection-ids`).
- Ends every connection with a one-line summary: the bytes relayed in each direction,
  how long it was open, and how it ended — which side finished sending first, an
  error on either side's socket (naming the side), the idle timeout, a failed
  destination connect, or the proxy being stopped. It is logged at `info`, so it
  stays visible with `--level info` (disable with `--no-close-summary`).
- Optional whole-connection idle timeout (`--timeout`); waits indefinitely by default.
- Bounded concurrency with backpressure (`--max-connections`, default 512) — serves
  many clients at once and stops accepting new ones only when at capacity.
- Configurable async runtime worker threads (`--threads`, default 4).
- Configurable timestamp precision (`--precision`) and logging level (`--level`).
- Graceful shutdown on Ctrl-C, SIGTERM (`kill`, `docker stop`, `systemctl stop`) and
  SIGHUP, or on Windows Ctrl-Break and closing the console window: exits with status
  0, summarizing every connection still open. A second Ctrl-C exits at once (see
  [Stopping the proxy](#stopping-the-proxy)).

## Installation

### From crates.io (Recommended)

Run the following command and wait until the crate is compiled:

```sh
$ cargo install logged_tcp_proxy
```

Now you can run the compiled binary:

```sh
$ logged_tcp_proxy --bind-listener-addr 127.0.0.1:20502 --remote-addr 127.0.0.1:20582
```

### From git repository

Run the following command and wait until the crate is compiled:

```sh
$ cargo install --git https://github.com/qwerty541/logged-tcp-proxy.git --tag v0.5.0 logged_tcp_proxy
```

To install the latest development version instead, omit the `--tag v0.5.0` option; the crate is then built from the tip of the default branch.

Now you can run the compiled binary:

```sh
$ logged_tcp_proxy --bind-listener-addr 127.0.0.1:20502 --remote-addr 127.0.0.1:20582
```

## Quickstart

To see traffic flowing you need three processes: a destination server, the proxy, and
a client. The walkthrough below uses only Python's standard library and `curl`, so
nothing extra needs to be installed.

**1. Start a throwaway destination server** on port `20582` (this stands in for the
real server whose traffic you want to inspect):

```sh
python3 -m http.server 20582
```

**2. Run the proxy** in a second terminal, listening on `20502` and forwarding to the
server from step 1:

```sh
logged_tcp_proxy --bind-listener-addr 127.0.0.1:20502 --remote-addr 127.0.0.1:20582
```

**3. Send a request through the proxy** — to port `20502` (the proxy), not `20582`
(the server) — from a third terminal:

```sh
curl http://127.0.0.1:20502/
```

The request and response bytes now appear in the proxy's console, each line tagged
with the connection's id (`[#1]`) and marked `<` (bytes read from the client) or `>`
(bytes written back to it). When `curl` finishes, the connection's last line is its
close summary, `[#1] Closed connection from ... (<reason>): ...`: the bytes relayed in
each direction, how long the connection was open, and why it closed — here either
`client finished sending first` or `server finished sending first`, since `curl` and
the server close at about the same moment. Press Ctrl-C to stop the proxy; it shuts
down cleanly and exits with status `0`, logging an `(interrupted)` summary for any
connection still open (see [Stopping the proxy](#stopping-the-proxy) for the other
ways). See the [Example](#example) below for an annotated run and how to read the
output.

> [!TIP]
> Working from a clone of the repository? `scripts/peer.py` provides a scriptable client
> and server for this setup; see [Manual testing](https://github.com/qwerty541/logged-tcp-proxy/blob/master/CONTRIBUTING.md#manual-testing).

> [!NOTE] 
> `--remote-addr` accepts an `IP:port` or a `hostname:port` (a hostname is resolved
> via DNS each time a connection is opened) and must point at an address where
> something is already listening. If nothing is there — or the hostname does not
> resolve — the proxy logs a `Failed to connect to destination ...` line (tagged with
> that connection's `[#N]` id), closes that client, and keeps serving other
> connections — no payload is printed, and the client's close summary reads
> `(connect to destination failed)`. It must not point at the proxy itself: the
> proxy refuses to start when `--remote-addr` is its own listening address (the same
> `IP:port` as `--bind-listener-addr`), since every connection would loop straight
> back into it. A hostname is not checked, nor is a proxy listening on `0.0.0.0` or
> `::`, where it depends on the system: on Linux, `-b 0.0.0.0:502 -r 127.0.0.1:502`
> loops back into the proxy as well, while on macOS a server listening on
> `127.0.0.1:502` itself receives those connections.

## Options

Below are the supported command-line options. The general form is
`logged_tcp_proxy [OPTIONS] --bind-listener-addr <SOCKET_ADDR> --remote-addr <ADDRESS>`.

| Option | Description | Default | Possible values |
| --- | --- | --- | --- |
| `-l, --level` | Application logging level | `debug` | `trace`, `debug`, `info`, `warn`, `error`, `off` |
| `-b, --bind-listener-addr` | Address the TCP listener is bound to | _(required)_ | an `IP:port` address |
| `-r, --remote-addr` | Address of the remote (destination) server; a hostname is resolved via DNS each time a connection is opened | _(required)_ | an `IP:port` or `hostname:port` address |
| `-t, --timeout` | Whole-connection idle timeout: closes the connection once both directions have been idle this long. Omit to wait indefinitely | _(none)_ | `1..=3153600000` |
| `-m, --max-connections` | Maximum connections handled concurrently; once this many are active, further connections wait for a free slot (backpressure) | `512` | `1..` |
| `-w, --threads` | Worker threads used by the async runtime | `4` | `1..=1024` |
| `-f, --formatting` | Console payload output format | `lowerhex` | `decimal`, `lowerhex`, `upperhex`, `binary`, `octal` |
| `-s, --separator` | Byte separator in the console payload output | `:` | any string |
| `-p, --precision` | Timestamp precision | `seconds` | `seconds`, `milliseconds`, `microseconds`, `nanoseconds` |
| `-n, --no-connection-ids` | Disable the per-connection id tag (`[#N]`) on console output lines, e.g. when only a single connection is proxied and the tags add nothing | _(ids enabled)_ | _(flag, takes no value)_ |
| `-x, --no-close-summary` | Disable the summary line logged when each connection closes (how it ended, the bytes relayed in each direction and how long it was open) | _(summary enabled)_ | _(flag, takes no value)_ |

Run `logged_tcp_proxy --help` for the canonical usage output (it also lists `-h, --help` and `-V, --version`).

> [!NOTE] 
> The relayed payload is logged at the `debug` level. Keep `--level` at
> `debug` (the default) or `trace` to see it — setting `--level info` or higher hides
> the payload and leaves only the lifecycle (`INFO`) lines, including each
> connection's close summary. Formatting and printing the payload is by far the
> proxy's most expensive work, so with it hidden the proxy relays data many times
> faster: use `--level info` when the close summaries are all you need, such as under
> heavy traffic.

## Example

Below is an annotated run proxying a MODBUS/TCP exchange — the command that is run,
followed by the console output it produces.

```
$ logged_tcp_proxy --bind-listener-addr 127.0.0.1:20502 --remote-addr 127.0.0.1:20582
[2023-05-04T02:39:33Z INFO] Listener bound to 127.0.0.1:20502, waiting for incoming connections...
[2023-05-04T02:39:37Z INFO] [#1] Incoming connection from 127.0.0.1:50376
[2023-05-04T02:39:37Z DEBUG] [#1] < 00:00:00:00:00:19:6f:03:16:00:1f:00:20:00:11:00:22:00:33:00:44:00:55:00:66:00:01:00:00:00:00
[2023-05-04T02:39:37Z DEBUG] [#1] > 00:00:00:00:00:0b:6f:10:03:f1:00:02:04:00:00:00:00
[2023-05-04T02:39:37Z DEBUG] [#1] < 00:00:00:00:00:06:6f:10:03:f1:00:02
[2023-05-04T02:39:37Z DEBUG] [#1] > 00:01:00:00:00:06:6f:03:00:7a:00:01:00:02:00:00:00:06:6f:03:00:7b:00:02
[2023-05-04T02:39:37Z DEBUG] [#1] < 00:01:00:00:00:05:6f:03:02:02:ff:00:02:00:00:00:07:6f:03:04:00:00:00:01
[2023-05-04T02:39:37Z DEBUG] [#1] > 00:03:00:00:00:06:01:01:00:01:00:01:00:04:00:00:00:06:01:02:00:01:00:01:00:05:00:00:00:06:01:03:00:01:00:10:00:06:00:00:00:06:01:03:00:11:00:01:00:07:00:00:00:06:01:03:00:7b:00:01:00:08:00:00:00:06:01:03:0f:a0:00:01:00:09:00:00:00:06:01:03:13:88:00:03:00:0a:00:00:00:06:01:04:00:01:00:01
[2023-05-04T02:39:37Z DEBUG] [#1] < 00:03:00:00:00:04:01:01:01:01:00:04:00:00:00:04:01:02:01:01:00:05:00:00:00:23:01:03:20:00:7b:00:0c:ff:ff:ff:ff:ff:ff:ff:ff:ff:ff:ff:ff:01:36:40:49:0f:db:40:09:21:fb:54:44:2d:18:ff:ff:00:06:00:00:00:05:01:03:02:ff:ff:00:07:00:00:00:05:01:03:02:00:01:00:08:00:00:00:03:01:83:02:00:09:00:00:00:09:01:03:06:00:01:00:02:00:03:00:0a:00:00:00:05:01:04:02:00:7b
[2023-05-04T02:40:18Z DEBUG] [#1] > 00:0b:00:00:00:06:6f:03:03:e8:00:01
[2023-05-04T02:40:18Z DEBUG] [#1] < 00:0b:00:00:00:05:6f:03:02:00:00
[2023-05-04T02:40:18Z DEBUG] [#1] - client -> server closed (client finished sending)
[2023-05-04T02:40:18Z DEBUG] [#1] - server -> client closed (server finished sending)
[2023-05-04T02:40:18Z INFO] [#1] Closed connection from 127.0.0.1:50376 (client finished sending first): client -> server 196 B, server -> client 149 B in 41.208s
```

How to read this output:

- `INFO` lines are lifecycle events — the listener binding (`Listener bound to ...`,
  the proxy's "ready" signal), each accepted connection (`Incoming connection from ...`)
  and its close summary (`Closed connection from ...`, see below).
- `[#N]` is the per-connection id, assigned in accept order starting at 1: every line
  belonging to that connection — the `Incoming connection` line, its payload lines,
  its closing lines and its close summary — carries the same id. When several clients
  are connected at once, their lines interleave and the id is what tells them apart.
  Listener-level lines (the bind line, accept errors) carry no id. Disable the tags
  with `--no-connection-ids`.
- `DEBUG` lines are the relayed payload, shown here in the default lowercase-hex
  format with `:` separators (change with `--formatting` and `--separator`), and
  one `-` line for each direction as it closes, saying which way and why in the
  same words as the close summary:
  `- client -> server closed (client finished sending)`. A direction cut short by
  the idle timeout or by stopping the proxy has no such line.
- `<` marks bytes **read from the client**; `>` marks bytes **written back to the
  client** (these originate from the remote server).
- Both directions of the conversation are logged once, on the client's connection,
  so the same bytes are never printed twice.
- A connection's last line is its close summary, logged at `INFO`, so it stays
  visible with `--level info` (disable it with `--no-close-summary`):
  - `client -> server` counts the bytes read from the client — the total of the `<`
    lines — and `server -> client` the bytes read from the server — the total of the
    `>` lines, plus at most one 2 KiB chunk that was read but never delivered, when
    writing to the client failed or was cut short by the idle timeout or by stopping
    the proxy.
    A count of 1 KiB or more is followed by a readable size, e.g.
    `134217728 B (128.0 MiB)`, in binary units (1 KiB = 1024 B).
  - `in` is the time since the proxy accepted the connection.
  - The reason in parentheses says how the connection ended, as the proxy observed it:
    - `client finished sending first` / `server finished sending first`: that side
      closed its sending side first (in TCP terms, sent a FIN). The other side may
      still have sent data afterwards, which is relayed and counted.
    - `client-side error: ...` / `server-side error: ...`: an error on the proxy's
      socket to that side, such as `connection reset`. The `!` error line before it
      has the operating system's own message, but not which side it was.
    - `idle timeout`: `--timeout` closed the connection.
    - `connect to destination failed`: connecting to `--remote-addr` (or resolving its
      name) failed, so nothing was relayed.
    - `interrupted`: the proxy was stopped (Ctrl-C, SIGTERM, ..., see
      [Stopping the proxy](#stopping-the-proxy)) while the connection was open.

    An `after ...` suffix keeps how one direction had already ended, e.g.
    `idle timeout after client finished sending`, or
    `server-side error: connection reset after client finished sending` when the
    server reset the connection instead of answering a client that had finished
    sending.
  - With the summary on, every `Incoming connection` line is matched by one
    `Closed connection` line. The only exceptions are a proxy that is killed (e.g. with
    SIGKILL, or `taskkill /F` on Windows) and one that was asked to stop a second time
    and so exited at once: neither prints summaries for the connections still open.
- The leading `[...Z ...]` is the timestamp, at `--precision` granularity.

## Stopping the proxy

The proxy runs until it is stopped. Each of these signals shuts it down cleanly:

- Ctrl-C (SIGINT);
- SIGTERM, which `kill`, `docker stop`, `systemctl stop` and Kubernetes send;
- SIGHUP, which it gets when the terminal it runs in is closed;
- on Windows: Ctrl-C, Ctrl-Break and closing the console window (Windows then gives
  the proxy about 5 seconds to finish).

It stops accepting connections, logs the signal
(`Received shutdown signal (SIGTERM), stopping listener.`), ends every connection still
open with an `(interrupted)` close summary, and exits with status `0`.

SIGTERM and SIGHUP stay ignored when the proxy was started with them ignored. That is
how `nohup` works: `nohup logged_tcp_proxy ...` keeps running after its terminal is
closed. Ctrl-C (SIGINT) always stops the proxy.

Shutting down takes a moment at most, unless something holds it up, such as a DNS
lookup for a `hostname:port` remote that is still waiting for an answer, or output that
nobody is reading. Pressing Ctrl-C again (or sending SIGTERM, or Ctrl-Break, again) then
makes the proxy exit at once, with no close summary for the connections still open. Its
exit status is then the one a shell shows for a program that the signal ended: 128 +
the signal's number on Unix (130 for Ctrl-C, 143 for SIGTERM), and `0xC000013A` on
Windows. Two things do not count as asking again:

- a hang-up (SIGHUP, or the console window closing): it only says that the terminal
  went away, and closing a terminal can send it twice;
- signals that arrive within half a second of the first one, which are taken as part
  of the same request to stop. A service manager may send SIGTERM and SIGHUP together,
  and a wrapper such as `npm run` may pass on a Ctrl-C that the proxy already got from
  the terminal.

A killed proxy (SIGKILL, that is `kill -9`, or `taskkill /F` on Windows) ends at once,
without any of this.

## License

Licensed under either of

-   Apache License, Version 2.0, ([LICENSE-APACHE](LICENSE-APACHE) or https://www.apache.org/licenses/LICENSE-2.0)
-   MIT license ([LICENSE-MIT](LICENSE-MIT) or https://opensource.org/licenses/MIT)

at your option.

## Contribution

Unless you explicitly state otherwise, any contribution intentionally
submitted for inclusion in the work by you, as defined in the Apache-2.0
license, shall be dual licensed as above, without any additional terms or
conditions.
